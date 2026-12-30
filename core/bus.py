"""Phase 1 interface stub for ChatEventBus.

Worker 1 (connectors) replaces this implementation with full thread-safe bounded
drop-oldest queues, a 500-message ring buffer, and a (platform, message_id)
deduplication window. Worker 2 (ui-packaging) must program only against this
public API and must not edit this file.
"""

from __future__ import annotations

from collections import deque
from threading import Lock

from core.models import PLATFORMS, ChatMessage, ConnectionStatus


class ChatEventBus:
    """Thread-safe event bus decoupling async connectors from Qt widgets."""

    def __init__(
        self,
        max_queue_size: int = 1000,
        max_buffer_size: int = 500,
        dedup_window_size: int = 2000,
        max_status_queue_size: int = 200,
    ) -> None:
        self._max_queue_size = max_queue_size
        self._max_buffer_size = max_buffer_size
        self._dedup_window_size = dedup_window_size
        self._max_status_queue_size = max_status_queue_size
        self._lock = Lock()
        self._message_queue: deque[ChatMessage] = deque()
        self._status_queue: deque[ConnectionStatus] = deque()
        self._ring_buffer: deque[ChatMessage] = deque(maxlen=max_buffer_size)
        self._statuses: dict[str, ConnectionStatus] = {
            platform: ConnectionStatus(platform=platform, state="disconnected", detail="")
            for platform in PLATFORMS
        }

    def publish_message(self, message: ChatMessage) -> bool:
        with self._lock:
            self._message_queue.append(message)
            self._ring_buffer.append(message)
            return True

    def publish_status(self, status: ConnectionStatus) -> None:
        with self._lock:
            self._statuses[status.platform] = status
            self._status_queue.append(status)

    def drain_messages(self, max_items: int | None = None) -> list[ChatMessage]:
        with self._lock:
            if max_items is None:
                items = list(self._message_queue)
                self._message_queue.clear()
                return items
            count = min(max_items, len(self._message_queue))
            return [self._message_queue.popleft() for _ in range(max(0, count))]

    def drain_statuses(self, max_items: int | None = None) -> list[ConnectionStatus]:
        with self._lock:
            if max_items is None:
                items = list(self._status_queue)
                self._status_queue.clear()
                return items
            count = min(max_items, len(self._status_queue))
            return [self._status_queue.popleft() for _ in range(max(0, count))]

    def get_recent_messages(self, limit: int | None = None) -> list[ChatMessage]:
        with self._lock:
            items = list(self._ring_buffer)
            if limit is None or limit >= len(items):
                return items
            if limit <= 0:
                return []
            return items[-limit:]

    def get_status(self, platform: str) -> ConnectionStatus:
        with self._lock:
            return self._statuses.get(
                platform,
                ConnectionStatus(platform=platform, state="disconnected", detail=""),
            )

    def get_all_statuses(self) -> dict[str, ConnectionStatus]:
        with self._lock:
            return dict(self._statuses)

    def clear(self) -> None:
        with self._lock:
            self._message_queue.clear()
            self._status_queue.clear()
            self._ring_buffer.clear()
            for platform in PLATFORMS:
                self._statuses[platform] = ConnectionStatus(
                    platform=platform,
                    state="disconnected",
                    detail="",
                )
