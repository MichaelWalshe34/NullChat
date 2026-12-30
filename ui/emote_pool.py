from __future__ import annotations

from collections import OrderedDict
from time import monotonic
from weakref import ref

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImageReader, QMovie, QPixmap

from core.models import EmoteCacheInterface, validate_avatar_url, validate_emote_url


class EmoteAssetPool(QObject):
    asset_updated = Signal()
    _fetched = Signal(str, int)
    MAX_PIXMAPS = 256
    MAX_MOVIES = 64
    MAX_PENDING = 256
    MAX_SOURCE_PIXELS = 4_000_000
    MAX_SIDE = 96
    MOVIE_IDLE = 1.0

    def __init__(self, cache: EmoteCacheInterface | None = None, parent=None, *, animations_enabled=True):
        super().__init__(parent)
        self.cache = cache
        self.animations_enabled = animations_enabled
        self._pixmaps = OrderedDict()
        self._movies = OrderedDict()
        self._pending = OrderedDict()
        self._finished = OrderedDict()
        self._generation = 0
        self._paused = False
        self._closed = False
        self._dirty = False
        self._tick = QTimer(self)
        self._tick.setSingleShot(True)
        self._tick.setInterval(40)
        self._tick.timeout.connect(self._publish)
        self._fetched.connect(self._fetch_complete, Qt.ConnectionType.QueuedConnection)

    def _changed(self, *_):
        self._dirty = True
        if not self._closed and not self._paused and not self._tick.isActive():
            self._tick.start()

    def _publish(self):
        self._dirty = False
        self.asset_updated.emit()
        now = monotonic()
        while self._movies and now - next(iter(self._movies.values()))[2] > self.MOVIE_IDLE:
            self._evict_movie()

    def _fetch_complete(self, url, generation):
        if self._closed or generation != self._generation:
            return
        self._pending.pop(url, None)
        self._finished[url] = None
        if len(self._finished) > self.MAX_PIXMAPS:
            self._finished.popitem(last=False)
        self._changed()

    def _request(self, url, animated):
        now = monotonic()
        # Some cache implementations only call back on success; expire failed fetch slots.
        while self._pending and now - next(iter(self._pending.values())) >= 30:
            self._pending.popitem(last=False)
        if url in self._pending or url in self._finished or len(self._pending) >= self.MAX_PENDING:
            return
        self._pending[url] = now
        weak, generation = ref(self), self._generation

        def ready(_):
            pool = weak()
            if pool is not None:
                try:
                    pool._fetched.emit(url, generation)
                except RuntimeError:
                    pass  # Parent may already have destroyed the C++ object.

        try:
            self.cache.request_fetch(url, animated=animated, on_ready=ready)
        except Exception:
            self._fetch_complete(url, generation)

    def pixmap(self, url: str, *, animated=False, avatar=False) -> QPixmap | None:
        url = (validate_avatar_url if avatar else validate_emote_url)(url)
        if not url or self.cache is None or self._closed:
            return None
        animate = bool(animated and self.animations_enabled and not avatar)
        now = monotonic()
        if animate and url in self._movies:
            movie, buffer, _ = self._movies.pop(url)
            self._movies[url] = movie, buffer, now
            frame = movie.currentPixmap()
            return None if frame.isNull() else frame
        can_animate = bool(animate and (len(self._movies) < self.MAX_MOVIES
                           or now - next(iter(self._movies.values()))[2] > self.MOVIE_IDLE))
        key = url, animate
        if key in self._pixmaps:
            frame, overflow = self._pixmaps[key]
            if not (overflow and can_animate):
                self._pixmaps.move_to_end(key)
                return frame
            self._pixmaps.pop(key)
        asset = self.cache.get(url)
        if asset is None:
            self._request(url, animated and not avatar)
            return None

        buffer = QBuffer(self)
        buffer.setData(QByteArray(asset.data))
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer)
        size = reader.size()
        if not size.isValid() or size.width() * size.height() > self.MAX_SOURCE_PIXELS:
            self._dispose(buffer)
            return self._remember(key, None)
        small = size.scaled(QSize(self.MAX_SIDE, self.MAX_SIDE), Qt.AspectRatioMode.KeepAspectRatio)
        if max(size.width(), size.height()) > self.MAX_SIDE:
            reader.setScaledSize(small)
        else:
            small = size
        is_movie = animate and reader.supportsAnimation() and reader.imageCount() != 1
        if is_movie and can_animate:
            if len(self._movies) >= self.MAX_MOVIES:
                self._evict_movie()
            fmt = reader.format()
            del reader
            buffer.seek(0)
            movie = QMovie(buffer, fmt, self)
            movie.setScaledSize(small)
            if movie.isValid() and movie.jumpToFrame(0):
                self._movies[url] = movie, buffer, now
                movie.frameChanged.connect(self._changed)
                if not self._paused:
                    movie.start()
                return movie.currentPixmap()
            self._dispose(movie)
            buffer.seek(0)
            reader = QImageReader(buffer)
            reader.setScaledSize(small)
        image = reader.read()
        del reader
        self._dispose(buffer)
        return self._remember(key, None if image.isNull() else QPixmap.fromImage(image), is_movie and not can_animate)

    def _remember(self, key, pixmap, overflow=False):
        self._pixmaps[key] = pixmap, overflow
        if len(self._pixmaps) > self.MAX_PIXMAPS:
            self._pixmaps.popitem(last=False)
        return pixmap

    @staticmethod
    def _dispose(obj):
        obj.deleteLater()

    def set_animations_enabled(self, enabled: bool):
        if enabled != self.animations_enabled:
            self.animations_enabled = enabled
            self._clear_movies()

    def pause_all(self):
        self._paused = True
        self._tick.stop()
        for movie, _, _ in self._movies.values():
            movie.setPaused(True)

    def resume_all(self):
        if self._closed:
            return
        self._paused = False
        now = monotonic()
        for url, (movie, buffer, _) in self._movies.items():
            self._movies[url] = movie, buffer, now
            if movie.state() == QMovie.MovieState.Paused:
                movie.setPaused(False)
            else:
                movie.start()
        if self._dirty:
            self._changed()

    def _evict_movie(self):
        _, (movie, buffer, _) = self._movies.popitem(last=False)
        movie.stop()
        movie.frameChanged.disconnect(self._changed)
        self._dispose(movie)
        self._dispose(buffer)

    def _clear_movies(self):
        while self._movies:
            self._evict_movie()
        for key in list(self._pixmaps):
            if key[1]:
                del self._pixmaps[key]

    def clear(self):
        self._tick.stop()
        self._clear_movies()
        self._pixmaps.clear()
        self._pending.clear()
        self._finished.clear()
        self._generation += 1
        self._dirty = False

    def shutdown(self):
        self._closed = True
        self.clear()
        self.cache = None
