from __future__ import annotations

import ipaddress
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

if TYPE_CHECKING:
    from core.bus import ChatEventBus

Platform = Literal["twitch", "youtube", "tiktok"]
ConnectionState = Literal["disconnected", "connecting", "connected", "error"]
EventType = Literal["message", "subscription", "raid", "system"]
EmoteProvider = Literal["twitch", "7tv", "bttv", "ffz"]
HighlightFlag = Literal["mention", "question", "moderator", "subscription", "raid"]

PLATFORMS: tuple[Platform, ...] = ("twitch", "youtube", "tiktok")
EMOTE_PROVIDERS: tuple[EmoteProvider, ...] = ("twitch", "7tv", "bttv", "ffz")
EVENT_TYPES: tuple[EventType, ...] = ("message", "subscription", "raid", "system")
HIGHLIGHT_FLAGS: tuple[HighlightFlag, ...] = (
    "mention",
    "question",
    "moderator",
    "subscription",
    "raid",
)

ALLOWED_EMOTE_HOSTS: frozenset[str] = frozenset(
    {
        "static-cdn.jtvnw.net",
        "cdn.7tv.app",
        "cdn.betterttv.net",
        "cdn.frankerfacez.com",
    }
)
ALLOWED_AVATAR_HOST_SUFFIXES: tuple[str, ...] = (
    "jtvnw.net",
    "ggpht.com",
    "googleusercontent.com",
    "tiktokcdn.com",
    "tiktokcdn-us.com",
    "tiktokcdn-eu.com",
    "tiktokv.com",
    "ibytedtos.com",
    "muscdn.com",
)
_MAX_URL_LENGTH = 2048
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def sanitize_hex_color(value: object, default: str = "") -> str:
    if isinstance(value, str) and _HEX_COLOR_RE.fullmatch(value.strip()):
        return value.strip().upper()
    return default


def _validate_https_url(url: object) -> tuple[str, str] | None:
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or len(cleaned) > _MAX_URL_LENGTH:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if not host or host == "localhost":
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    return cleaned, host


def validate_emote_url(url: object) -> str:
    """Return validated HTTPS emote CDN URL on an allowlisted host, else ''."""
    checked = _validate_https_url(url)
    if checked is None:
        return ""
    cleaned, host = checked
    if host not in ALLOWED_EMOTE_HOSTS:
        return ""
    return cleaned


def validate_avatar_url(url: object) -> str:
    """Return validated HTTPS avatar URL on a trusted CDN suffix, else ''."""
    checked = _validate_https_url(url)
    if checked is None:
        return ""
    cleaned, host = checked
    if any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_AVATAR_HOST_SUFFIXES):
        return cleaned
    return ""


@dataclass(slots=True)
class EmoteToken:
    emote_id: str
    code: str
    provider: EmoteProvider
    url: str
    animated: bool = False
    zero_width: bool = False
    width: int = 0
    height: int = 0


@dataclass(slots=True)
class MessageSegment:
    kind: Literal["text", "emote"]
    text: str = ""
    emote: EmoteToken | None = None


@dataclass(slots=True)
class ChatMessage:
    # Keep first 7 fields in exact v1 positional order for backward compatibility.
    message_id: str
    platform: Platform
    username: str
    text: str
    timestamp: float
    color: str = ""
    badges: list[str] = field(default_factory=list)
    event_type: EventType = "message"
    author_id: str = ""
    avatar_url: str = ""
    roles: list[str] = field(default_factory=list)
    highlights: list[str] = field(default_factory=list)
    segments: list[MessageSegment] = field(default_factory=list)
    system_text: str = ""
    channel: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ConnectionStatus:
    # Keep first 3 fields in exact v1 positional order for backward compatibility.
    platform: str
    state: ConnectionState
    detail: str = ""
    retry_in_seconds: float = 0.0
    rate_limited: bool = False
    attempt: int = 0
    updated_at: float = 0.0
    viewer_count: int | None = None
    stream_started_at: float | None = None


@dataclass(slots=True)
class PipelineConfig:
    enabled_platforms: dict[str, bool] = field(
        default_factory=lambda: {"twitch": True, "youtube": True, "tiktok": True}
    )
    emote_providers: dict[str, bool] = field(
        default_factory=lambda: {
            "twitch": True,
            "7tv": False,
            "bttv": False,
            "ffz": False,
        }
    )
    mention_aliases: list[str] = field(default_factory=list)
    spam_filter_enabled: bool = False
    duplicate_filter_enabled: bool = False
    duplicate_window_seconds: float = 15.0
    spam_max_repeated_chars: int = 12
    spam_max_messages_per_window: int = 5
    spam_window_seconds: float = 5.0
    blocked_terms: list[str] = field(default_factory=list)
    highlight_mentions: bool = True
    highlight_questions: bool = True
    highlight_moderators: bool = True
    highlight_subscriptions: bool = True
    highlight_raids: bool = True


@dataclass(slots=True)
class SearchQuery:
    text: str = ""
    platforms: set[str] | None = None
    event_types: set[str] | None = None
    highlights: set[str] | None = None
    limit: int = 200


@dataclass(slots=True)
class CachedAsset:
    key: str
    url: str
    content_type: str
    data: bytes
    animated: bool
    size_bytes: int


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


class EmoteCacheInterface(ABC):
    @abstractmethod
    def get(self, url: str) -> CachedAsset | None:
        """Return cached asset from memory/disk if available, else None."""

    @abstractmethod
    def request_fetch(
        self,
        url: str,
        *,
        animated: bool = False,
        on_ready: Callable[[str], None] | None = None,
    ) -> None:
        """Schedule an async fetch for a validated CDN URL without blocking the UI."""

    @abstractmethod
    def stats(self) -> dict[str, int]:
        """Return bounded cache usage counters (memory_items, memory_bytes, disk_bytes, hits, misses)."""

    @abstractmethod
    def clear(self) -> None:
        """Evict cached assets from memory and disk."""

    @abstractmethod
    def close(self) -> None:
        """Stop pending background fetches and release resources cleanly."""


class ChatPipelineInterface(ABC):
    @abstractmethod
    def update_config(self, config: PipelineConfig) -> None:
        """Apply updated platform, emote, spam/duplicate, and highlight settings."""

    @abstractmethod
    def set_emote_providers(self, providers: dict[str, bool]) -> None:
        """Toggle native/third-party emote providers independently."""

    @abstractmethod
    def process_message(self, message: ChatMessage) -> ChatMessage | None:
        """Enrich, filter, and index a message. Returns None if suppressed by filters."""

    @abstractmethod
    def search_recent(self, query: SearchQuery) -> list[ChatMessage]:
        """Search bounded recent chat history."""

    @property
    @abstractmethod
    def emote_cache(self) -> EmoteCacheInterface:
        """Return the bounded emote/avatar cache."""

    @abstractmethod
    def emote_provider_status(self) -> dict[str, str]:
        """Return provider health summary keyed by provider id."""

    @abstractmethod
    def close(self) -> None:
        """Release pipeline resources cleanly."""
