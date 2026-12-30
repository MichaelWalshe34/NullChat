from collections import deque
from threading import Lock

from core.models import PLATFORMS, ChatMessage, ConnectionStatus


class ChatEventBus:
    def __init__(self, max_queue_size: int = 1000, max_buffer_size: int = 500, dedup_window_size: int = 2000, max_status_queue_size: int = 200) -> None:
        self._lock = Lock()
        self._message_queue = deque(maxlen=max_queue_size)
        self._status_queue = deque(maxlen=max_status_queue_size)
        self._ring_buffer = deque(maxlen=max_buffer_size)
        self._dedup = deque()
        self._dedup_set = set()
        self._dedup_size = dedup_window_size
        self._statuses = {p: ConnectionStatus(p, 'disconnected') for p in PLATFORMS}

    def publish_message(self, message: ChatMessage) -> bool:
        with self._lock:
            key = (message.platform, message.message_id)
            if message.message_id and key in self._dedup_set:
                return False
            if message.message_id and self._dedup_size > 0:
                if len(self._dedup) >= self._dedup_size:
                    self._dedup_set.remove(self._dedup.popleft())
                self._dedup.append(key)
                self._dedup_set.add(key)
            self._message_queue.append(message)
            self._ring_buffer.append(message)
            return True

    def publish_status(self, status: ConnectionStatus) -> None:
        with self._lock:
            self._statuses[status.platform] = status
            self._status_queue.append(status)

    def drain_messages(self, max_items: int | None = None) -> list[ChatMessage]:
        with self._lock:
            return [self._message_queue.popleft() for _ in range(len(self._message_queue) if max_items is None else min(max(0, max_items), len(self._message_queue)))]

    def drain_statuses(self, max_items: int | None = None) -> list[ConnectionStatus]:
        with self._lock:
            return [self._status_queue.popleft() for _ in range(len(self._status_queue) if max_items is None else min(max(0, max_items), len(self._status_queue)))]

    def get_recent_messages(self, limit: int | None = None) -> list[ChatMessage]:
        with self._lock:
            items = list(self._ring_buffer)
            return items if limit is None else items[-limit:] if limit > 0 else []

    def get_status(self, platform: str) -> ConnectionStatus:
        with self._lock:
            return self._statuses.get(platform, ConnectionStatus(platform, 'disconnected'))

    def get_all_statuses(self) -> dict[str, ConnectionStatus]:
        with self._lock:
            return dict(self._statuses)

    def clear(self) -> None:
        with self._lock:
            self._message_queue.clear()
            self._status_queue.clear()
            self._ring_buffer.clear()
            self._dedup.clear()
            self._dedup_set.clear()
            self._statuses = {p: ConnectionStatus(p, 'disconnected') for p in PLATFORMS}
