import asyncio
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeout

from core.models import BaseConnector, ConnectionStatus
from connectors.backoff import backoff


class RetryError(Exception):
    def __init__(self, detail, delay=0):
        super().__init__(detail)
        self.delay = delay


class StopConnection(Exception):
    pass


class AsyncRuntime:
    def __init__(self):
        self._lock = threading.RLock()
        self._thread = None
        self._loop = None
        self._tasks = {}

    def _start_loop(self):
        if self._thread and self._thread.is_alive():
            if self._loop is None or not self._loop.is_running():
                raise RuntimeError('Connector runtime is still shutting down.')
            return
        ready = threading.Event()

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            loop.call_soon(ready.set)
            try:
                loop.run_forever()
            finally:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.close()

        self._thread = threading.Thread(target=run, name='nullchat-async', daemon=True)
        self._thread.start()
        if not ready.wait(5):
            raise RuntimeError('Connector runtime did not start.')

    async def _cancel(self, connector):
        task = self._tasks.pop(connector, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def start(self, connector, channel, secret):
        with self._lock:
            self._start_loop()
            async def replace():
                await self._cancel(connector)
                self._tasks[connector] = asyncio.create_task(connector._run(channel, secret))
            future = asyncio.run_coroutine_threadsafe(replace(), self._loop)
            try:
                future.result(timeout=5)
            except FutureTimeout:
                future.cancel()
                raise RuntimeError('Connector restart timed out.') from None

    def stop(self, connector):
        with self._lock:
            if not self._thread or not self._thread.is_alive():
                return
            future = asyncio.run_coroutine_threadsafe(self._cancel(connector), self._loop)
            try:
                future.result(timeout=5)
            except FutureTimeout:
                future.cancel()
                raise RuntimeError('Connector shutdown timed out.') from None
            if not self._tasks:
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join(timeout=5)
                if self._thread.is_alive():
                    raise RuntimeError('Connector runtime shutdown timed out.')
                self._thread = self._loop = None


_runtime = AsyncRuntime()


class ManagedConnector(BaseConnector):
    _tick_interval = 1.0
    def __init__(self, bus):
        super().__init__(bus)
        self._control = threading.RLock()
        self._pipeline = None
        self._viewer_count: int | None = None

    def _publish(self, message):
        if self._pipeline is not None:
            message = self._pipeline.process_message(message)
        if message is not None:
            self._bus.publish_message(message)

    @property
    def status(self):
        return self._bus.get_status(self.platform)

    def _status(self, state, detail=''):
        if state != 'connected':
            self._viewer_count = None
        self._bus.publish_status(
            ConnectionStatus(
                self.platform,
                state,
                detail,
                updated_at=time.time(),
                viewer_count=self._viewer_count,
            )
        )

    def _set_viewer_count(self, count: int | None, *, stream_started_at: float | None = None) -> None:
        self._viewer_count = None if count is None else max(0, int(count))
        current = self.status
        if current.state == 'connected':
            self._bus.publish_status(
                ConnectionStatus(
                    self.platform,
                    current.state,
                    current.detail,
                    retry_in_seconds=current.retry_in_seconds,
                    rate_limited=current.rate_limited,
                    attempt=current.attempt,
                    updated_at=time.time(),
                    viewer_count=self._viewer_count,
                    stream_started_at=stream_started_at,
                )
            )

    def start(self, channel_or_id, secret=None):
        with self._control:
            _runtime.start(self, channel_or_id, secret)

    def stop(self):
        with self._control:
            _runtime.stop(self)
            self._status('disconnected')

    async def _run(self, channel, secret):
        attempt = 0
        while True:
            try:
                self._status('connecting')
                await self._connect(channel, secret)
                attempt = 0
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except StopConnection:
                return
            except Exception as exc:
                self._viewer_count = None
                delay = max(backoff(attempt), getattr(exc, 'delay', 0))
                attempt += 1
                deadline = time.monotonic() + delay
                while True:
                    remaining = max(0.0, deadline - time.monotonic())
                    self._bus.publish_status(ConnectionStatus(self.platform, 'error', self._safe_error(exc), remaining, getattr(exc, 'delay', 0) > 0, attempt, time.time(), viewer_count=None))
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(max(0.001, self._tick_interval), remaining))

    def _safe_error(self, exc):
        return str(exc) if isinstance(exc, RetryError) else 'Connection failed; retrying.'
