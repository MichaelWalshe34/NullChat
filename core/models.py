from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from core.bus import ChatEventBus

Platform = Literal["twitch", "youtube", "tiktok"]
ConnectionState = Literal["disconnected", "connecting", "connected", "error"]
PLATFORMS: tuple[Platform, ...] = ("twitch", "youtube", "tiktok")


@dataclass(slots=True)
class ChatMessage:
    message_id: str
    platform: Platform
    username: str
    text: str
    timestamp: float
    color: str = ""
    badges: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ConnectionStatus:
    platform: str
    state: ConnectionState
    detail: str = ""


class BaseConnector(ABC):
    platform: Platform

    def __init__(self, bus: ChatEventBus) -> None:
        self._bus = bus

    @property
    @abstractmethod
    def status(self) -> ConnectionStatus:
        """Return the latest connection status (thread-safe)."""

    @abstractmethod
    def start(self, channel_or_id: str, secret: str | None = None) -> None:
        """Start or restart the connector using runtime-supplied inputs only."""

    @abstractmethod
    def stop(self) -> None:
        """Stop the connector cleanly, cancelling tasks and closing sockets/sessions."""
