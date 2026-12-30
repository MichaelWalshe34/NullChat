import asyncio
import hashlib
import json
import os
import threading
from collections import OrderedDict
from pathlib import Path

import httpx
from core.models import CachedAsset, EmoteCacheInterface, validate_avatar_url, validate_emote_url


class BoundedMediaCache(EmoteCacheInterface):
    def __init__(self, cache_dir=None, max_memory_items=256, max_memory_bytes=16*1024*1024, max_disk_bytes=64*1024*1024, max_asset_bytes=2*1024*1024, http_client=None):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData' / 'Local')) / 'NullChat' / 'cache' / 'media'
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_memory_items, self.max_memory_bytes = max(0, max_memory_items), max(0, max_memory_bytes)
        self.max_disk_bytes, self.max_asset_bytes = max(0, max_disk_bytes), max(0, max_asset_bytes)
        self._memory, self._lock = OrderedDict(), threading.RLock()
        self._hits = self._misses = self._evictions = 0
        self._client, self._owned = http_client, http_client is None
        self._loop = self._thread = None
        self._pending, self._closed = {}, False
        self._evict_disk()

    def _path(self, url):
        return self.cache_dir / (hashlib.sha256(url.encode()).hexdigest() + '.asset')

    def _remember(self, asset):
        self._memory.pop(asset.url, None)
        self._memory[asset.url] = asset
        while len(self._memory) > self.max_memory_items or sum(x.size_bytes for x in self._memory.values()) > self.max_memory_bytes:
            self._memory.popitem(last=False)
            self._evictions += 1

    def _evict_disk(self):
        files = sorted(self.cache_dir.glob('*.asset'), key=lambda p: p.stat().st_mtime_ns)
        total = sum(p.stat().st_size for p in files)
        for path in files:
            if total <= self.max_disk_bytes: break
            total -= path.stat().st_size
            path.unlink(missing_ok=True)
            self._evictions += 1

    def get(self, url):
        url = validate_emote_url(url) or validate_avatar_url(url)
        if not url: return None
        with self._lock:
            asset = self._memory.get(url)
            if asset:
                self._memory.move_to_end(url)
                try: os.utime(self._path(url), None)
                except OSError: pass
                self._hits += 1
                return asset
            path = self._path(url)
            try:
                with path.open('rb') as f:
                    header = json.loads(f.readline(8192))
                    data = f.read(self.max_asset_bytes + 1)
                if header['url'] != url or len(data) > self.max_asset_bytes or header['type'] not in ('image/png', 'image/gif', 'image/webp', 'image/jpeg'):
                    raise ValueError('Invalid cache entry')
                asset = CachedAsset(path.stem, url, header['type'], data, bool(header['animated']), len(data))
                os.utime(path, None)
                self._remember(asset)
                self._hits += 1
                return asset
            except (OSError, ValueError, KeyError, TypeError):
                self._misses += 1
                return None

    async def fetch_url(self, url, animated=False):
        url = validate_emote_url(url) or validate_avatar_url(url)
        if not url or self._closed: return None
        if self._client is None: self._client = httpx.AsyncClient(timeout=10, follow_redirects=False)
        try:
            async with self._client.stream('GET', url, follow_redirects=False) as response:
                response.raise_for_status()
                content_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                if content_type not in ('image/png', 'image/gif', 'image/webp', 'image/jpeg'): return None
                length = response.headers.get('content-length')
                if length and int(length) > self.max_asset_bytes: return None
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > self.max_asset_bytes: return None
            path = self._path(url)
            asset = CachedAsset(path.stem, url, content_type, bytes(data), animated or content_type == 'image/gif', len(data))
            with self._lock:
                if self._closed: return None
                self._remember(asset)
                temp = path.with_suffix('.tmp')
                try:
                    with temp.open('wb') as f:
                        f.write((json.dumps({'url': url, 'type': content_type, 'animated': asset.animated}) + '\n').encode())
                        f.write(data)
                    os.replace(temp, path)
                    self._evict_disk()
                finally:
                    temp.unlink(missing_ok=True)
            return asset
        except (httpx.HTTPError, OSError, ValueError):
            return None

    def request_fetch(self, url, *, animated=False, on_ready=None):
        url = validate_emote_url(url) or validate_avatar_url(url)
        if not url or self._closed: return
        if self.get(url):
            if on_ready:
                try: on_ready(url)
                except Exception: pass
            return
        with self._lock:
            if url in self._pending:
                if on_ready: self._pending[url].append(on_ready)
                return
            self._pending[url] = [on_ready] if on_ready else []
            if self._loop is None:
                ready = threading.Event()
                def run():
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    self._loop = loop
                    ready.set()
                    loop.run_forever()
                    pending = asyncio.all_tasks(loop)
                    for task in pending: task.cancel()
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    if self._owned and self._client: loop.run_until_complete(self._client.aclose())
                    loop.close()
                self._thread = threading.Thread(target=run, daemon=True, name='nullchat-media')
                self._thread.start()
                ready.wait()
            async def fetch():
                try:
                    asset = await self.fetch_url(url, animated)
                    with self._lock: callbacks = self._pending.pop(url, [])
                    if asset:
                        for callback in callbacks:
                            try: callback(url)
                            except Exception: pass
                finally:
                    with self._lock: self._pending.pop(url, None)
            asyncio.run_coroutine_threadsafe(fetch(), self._loop)

    def stats(self):
        with self._lock:
            return {'memory_items': len(self._memory), 'memory_bytes': sum(x.size_bytes for x in self._memory.values()), 'disk_bytes': sum(p.stat().st_size for p in self.cache_dir.glob('*.asset')), 'hits': self._hits, 'misses': self._misses, 'evictions': self._evictions}

    def clear(self):
        with self._lock:
            self._memory.clear()
            for path in self.cache_dir.glob('*.asset'): path.unlink(missing_ok=True)

    def close(self):
        with self._lock:
            self._closed = True
            loop, thread = self._loop, self._thread
        if loop and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
            if thread is not threading.current_thread():
                thread.join(5)
                with self._lock:
                    self._loop = self._thread = None
        elif self._owned and self._client:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(self._client.aclose())
            else:
                loop.create_task(self._client.aclose())
