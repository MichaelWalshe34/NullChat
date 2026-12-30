import asyncio
import threading

from core.models import BaseConnector, ConnectionStatus
from connectors.backoff import backoff


class RetryError(Exception):
    def __init__(self, detail, delay=0):
        super().__init__(detail)
        self.delay = delay


class ManagedConnector(BaseConnector):
    def __init__(self, bus):
        super().__init__(bus)
        self._control = threading.RLock()
        self._thread = None
        self._loop = None
        self._task = None

    @property
    def status(self):
        return self._bus.get_status(self.platform)

    def _status(self, state, detail=''):
        self._bus.publish_status(ConnectionStatus(self.platform, state, detail))

    def start(self, channel_or_id, secret=None):
        with self._control:
            self.stop()
            ready = threading.Event()
            def run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._task = loop.create_task(self._run(channel_or_id, secret))
                ready.set()
                try:
                    loop.run_until_complete(self._task)
                except asyncio.CancelledError:
                    pass
                finally:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.close()
            self._thread = threading.Thread(target=run, name=f'nullchat-{self.platform}', daemon=True)
            self._thread.start()
            ready.wait()

    def stop(self):
        with self._control:
            thread, loop, task = self._thread, self._loop, self._task
            if thread and thread.is_alive():
                if loop and task and not loop.is_closed():
                    loop.call_soon_threadsafe(task.cancel)
                thread.join()
            self._thread = self._loop = self._task = None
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
            except Exception as exc:
                delay = max(backoff(attempt), getattr(exc, 'delay', 0))
                self._status('error', self._safe_error(exc))
                attempt += 1
                await asyncio.sleep(delay)

    def _safe_error(self, exc):
        return str(exc) if isinstance(exc, RetryError) else 'Connection failed; retrying.'
