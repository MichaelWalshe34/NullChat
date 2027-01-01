import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from core.bus import ChatEventBus
from core.models import ConnectionStatus
from connectors.tiktok import TikTokConnector, _extract_viewer_count
from connectors.twitch import (
    TWITCH_GQL_URL,
    TWITCH_PUBLIC_CLIENT_ID,
    TWITCH_VIEWER_QUERY,
    TwitchConnector,
    parse_viewer_count,
)
from ui.overlay import OverlayWindow, format_viewer_count
from ui.settings import SECRET_FIELDS, TARGET_FIELDS, SettingsDrawer


@pytest.fixture(scope="session")
def app():
    instance = QApplication.instance() or QApplication(["nullchat-view-count-tests"])
    instance.setQuitOnLastWindowClosed(False)
    return instance


@pytest.fixture
def window(app):
    widget = OverlayWindow()
    widget.show()
    app.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    "count, expected",
    [
        (None, ""),
        (-1, ""),
        (True, ""),
        (0, "0"),
        (42, "42"),
        (999, "999"),
        (1_000, "1K"),
        (1_049, "1K"),
        (1_050, "1.1K"),
        (1_200, "1.2K"),
        (12_340, "12.3K"),
        (999_949, "999.9K"),
        (999_950, "1M"),
        (1_000_000, "1M"),
        (1_200_000, "1.2M"),
        (12_000_000, "12M"),
    ],
)
def test_format_viewer_count(count, expected):
    assert format_viewer_count(count) == expected


def test_parse_twitch_viewer_count():
    assert parse_viewer_count({"data": {"user": {"stream": {"viewersCount": 1234}}}}) == (True, 1234)
    assert parse_viewer_count({"data": {"user": {"stream": {"viewersCount": 0}}}}) == (True, 0)
    assert parse_viewer_count({"data": {"user": {"stream": {"viewersCount": "456"}}}}) == (True, 456)
    assert parse_viewer_count({"data": {"user": {"stream": {"viewersCount": -3}}}}) == (True, 0)
    assert parse_viewer_count({"data": {"user": {"stream": None}}}) == (True, None)
    assert parse_viewer_count({"data": {"user": None}}) == (True, None)
    assert parse_viewer_count({"errors": [{"message": "boom"}]}) == (False, None)
    assert parse_viewer_count({"data": {"user": {"stream": {"viewersCount": True}}}}) == (False, None)
    assert parse_viewer_count({"data": {"user": {"stream": {"viewersCount": "nope"}}}}) == (False, None)
    assert parse_viewer_count(None) == (False, None)


@pytest.mark.asyncio
async def test_twitch_gql_polling_updates_clears_swallows_errors_and_cancels(monkeypatch):
    import connectors.twitch as twitch

    requests = []
    responses = [
        SimpleNamespace(status_code=200, json=lambda: {"data": {"user": {"stream": {"viewersCount": 1234}}}}),
        SimpleNamespace(status_code=500, json=lambda: {}),
        RuntimeError("network down"),
        SimpleNamespace(status_code=200, json=lambda: {"data": {"user": {"stream": None}}}),
    ]
    poll_events = []
    cancelled = asyncio.Event()

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, headers, json):
            requests.append((url, headers, json))
            item = responses.pop(0) if responses else SimpleNamespace(
                status_code=200, json=lambda: {"data": {"user": {"stream": None}}}
            )
            if isinstance(item, Exception):
                raise item
            return item

    class FakeSocket:
        def __init__(self):
            self.incoming = iter([":server 001 guest :welcome", ":guest!u JOIN #eslcs"])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, data):
            pass

        async def recv(self):
            return next(self.incoming)

        def __aiter__(self):
            async def messages():
                for _ in range(4):
                    await asyncio.sleep(0.01)
                yield "@id=1;display-name=Foo :foo!u PRIVMSG #eslcs :hi"

            return messages()

    bus = ChatEventBus()
    connector = TwitchConnector(bus)
    connector._viewer_poll_interval = 0.005

    orig_set = connector._set_viewer_count

    def track_set(count, **kwargs):
        poll_events.append(count)
        orig_set(count, **kwargs)

    orig_poll = connector._poll_viewers

    async def tracked_poll(channel):
        try:
            await orig_poll(channel)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(connector, "_set_viewer_count", track_set)
    monkeypatch.setattr(connector, "_poll_viewers", tracked_poll)
    monkeypatch.setattr(twitch.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(twitch.websockets, "connect", lambda *a, **k: FakeSocket())

    await connector._connect("eslcs", None)

    assert cancelled.is_set()
    assert len(requests) >= 4
    url, headers, body = requests[0]
    assert url == TWITCH_GQL_URL
    assert headers == {"Client-ID": TWITCH_PUBLIC_CLIENT_ID}
    assert body == {"query": TWITCH_VIEWER_QUERY, "variables": {"login": "eslcs"}}
    assert poll_events[0] == 1234
    assert poll_events[-1] is None
    assert bus.get_recent_messages()[0].text == "hi"


@pytest.mark.asyncio
async def test_tiktok_room_user_seq_event_viewer_counts(monkeypatch):
    import connectors.tiktok as tiktok
    from TikTokLive.events import ConnectEvent

    class FakeRoomUserSeqEvent:
        pass

    monkeypatch.setattr(tiktok.tiktok_events, "RoomUserSeqEvent", FakeRoomUserSeqEvent)

    seen_counts = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.handlers = {}

        def on(self, event):
            def register(fn):
                self.handlers[event] = fn
                return fn

            return register

        async def start(self):
            async def events():
                await self.handlers[ConnectEvent](None)
                for payload in (
                    SimpleNamespace(m_total=512),
                    SimpleNamespace(m_total=0),
                    SimpleNamespace(viewer_count=980),
                    SimpleNamespace(total="1420"),
                    SimpleNamespace(m_total=-5),
                    SimpleNamespace(m_total=True),
                    SimpleNamespace(m_total="bad"),
                ):
                    await self.handlers[FakeRoomUserSeqEvent](payload)
                    seen_counts.append(bus.get_status("tiktok").viewer_count)

            return asyncio.create_task(events())

        async def disconnect(self, close_client=False):
            pass

    bus = ChatEventBus()
    await TikTokConnector(bus, client_factory=FakeClient)._connect("@creator", None)
    assert seen_counts == [512, 0, 980, 1420, 1420, 1420, 1420]


@pytest.mark.asyncio
async def test_tiktok_skips_missing_room_user_seq_event(monkeypatch):
    import connectors.tiktok as tiktok
    from TikTokLive.events import ConnectEvent

    monkeypatch.setattr(tiktok.tiktok_events, "RoomUserSeqEvent", None, raising=False)

    class FakeClient:
        def __init__(self, **kwargs):
            self.handlers = {}

        def on(self, event):
            def register(fn):
                self.handlers[event] = fn
                return fn

            return register

        async def start(self):
            async def events():
                await self.handlers[ConnectEvent](None)

            return asyncio.create_task(events())

        async def disconnect(self, close_client=False):
            pass

    bus = ChatEventBus()
    await TikTokConnector(bus, client_factory=FakeClient)._connect("@creator", None)
    assert bus.get_status("tiktok").state == "connected"
    assert bus.get_status("tiktok").viewer_count is None


def test_tiktok_extract_viewer_count_fallbacks():
    assert _extract_viewer_count(SimpleNamespace(m_total=10, viewer_count=20, total=30)) == 10
    assert _extract_viewer_count(SimpleNamespace(m_total=0, total=30)) == 0
    assert _extract_viewer_count(SimpleNamespace(m_total=None, viewer_count=20, total=30)) == 20
    assert _extract_viewer_count(SimpleNamespace(total=30)) == 30
    assert _extract_viewer_count(SimpleNamespace(m_total=-1, total=5)) == 5
    assert _extract_viewer_count(SimpleNamespace(m_total=-1)) is None
    assert _extract_viewer_count(SimpleNamespace(m_total=True)) is None


def test_overlay_header_pills_normal_and_compact_and_tooltips(window, app):
    window.settings.appearance.theme_id = "null_default"
    window.apply_appearance()
    window.resize(440, 660)
    app.processEvents()
    window.set_status(ConnectionStatus("twitch", "connected", viewer_count=1234))
    window.set_status(ConnectionStatus("youtube", "connected", viewer_count=842))
    window.set_status(ConnectionStatus("tiktok", "connected", viewer_count=None))

    assert window.status_dots["twitch"].text() == "●TW 1.2K"
    assert window.status_dots["twitch"].toolTip() == "Twitch: connected · 1,234 viewers"
    assert window.status_dots["twitch"].accessibleName() == "Twitch: connected · 1,234 viewers"
    assert window.status_dots["youtube"].text() == "●YT 842"
    assert window.status_dots["youtube"].toolTip() == "YouTube: connected · 842 viewers"
    assert window.status_dots["tiktok"].text() == "●TT"
    assert window.status_dots["tiktok"].toolTip() == "TikTok: connected"
    assert window.status_dots["tiktok"].accessibleName() == "TikTok: connected"

    # Compact width (< 380px)
    window.resize(340, 500)
    app.processEvents()
    assert window.status_dots["twitch"].text() == "●1.2K"
    assert window.status_dots["youtube"].text() == "●842"
    assert window.status_dots["tiktok"].text() == "●"

    # Disconnecting clears viewer count display even if caller passes a count
    window.set_status(ConnectionStatus("twitch", "disconnected", viewer_count=None))
    assert window.status_dots["twitch"].text() == "●"
    assert window.status_dots["twitch"].toolTip() == "Twitch: disconnected"

    window.resize(440, 660)
    app.processEvents()
    assert window.status_dots["twitch"].text() == "●TW"
    assert window.status_dots["youtube"].text() == "●YT 842"


def test_settings_youtube_field_no_secret_and_viewer_count(window, app):
    assert TARGET_FIELDS["youtube"] == ("youtube_video", "Channel, URL, or Video ID", "@handle, live URL, or video ID")
    assert "youtube" not in SECRET_FIELDS

    window.open_page(0)
    app.processEvents()
    drawer: SettingsDrawer = window.drawer
    assert "youtube" not in drawer.secrets
    assert drawer.targets["youtube"].placeholderText() == "@handle, live URL, or video ID"

    window.set_status(ConnectionStatus("youtube", "connected", detail="Live chat ready", viewer_count=2500))
    assert drawer.status_labels["youtube"].text() == "connected"
    assert drawer.details["youtube"].text() == "Live chat ready · 2,500 viewers"
    assert drawer.details["youtube"].textFormat() == Qt.TextFormat.PlainText
    assert drawer.details["youtube"].isVisible()

    window.set_status(ConnectionStatus("twitch", "connected", viewer_count=12))
    assert drawer.details["twitch"].text() == "12 viewers"
    assert drawer.details["twitch"].isVisible()

    window.set_status(ConnectionStatus("twitch", "disconnected"))
    assert drawer.details["twitch"].text() == ""
    assert not drawer.details["twitch"].isVisible()


@pytest.mark.asyncio
async def test_live_stream_metadata_and_offline():
    from connectors.twitch import parse_stream_start
    from unittest.mock import AsyncMock

    connector = TwitchConnector(ChatEventBus())
    connector._status("connected")
    client = AsyncMock()
    response = Mock(status_code=200)
    client.post.return_value = response
    stream = {"createdAt": "2025-01-01T01:00:00+01:00", "viewersCount": 0}
    response.json.return_value = {"data": {"user": {"stream": stream}}}
    await connector._fetch_viewer_count(client, "example")
    assert client.post.call_args.kwargs["json"]["variables"] == {"login": "example"}
    assert connector.status.stream_started_at == 1735689600
    assert connector.status.viewer_count == 0
    response.status_code = 503
    await connector._fetch_viewer_count(client, "example")
    assert connector.status.stream_started_at == 1735689600
    response.status_code = 200
    response.json.return_value = {"data": {"user": {"stream": None}}}
    await connector._fetch_viewer_count(client, "example")
    assert connector.status.stream_started_at is None
    for value in ("bad", None, "2025-01-01", "2999-01-01T00:00:00Z"):
        assert parse_stream_start({"createdAt": value}) is None


def test_clock_and_theme_switch(window, monkeypatch):
    monkeypatch.setattr("ui.overlay.time", lambda: 200000)
    window.resize(334, 440)
    window.settings.appearance.minimal_header = True
    window.apply_appearance()
    assert window.emblem.isVisible() and not window.emblem.pixmap().isNull()
    assert window.uptime.isHidden()
    window.set_status(ConnectionStatus("twitch", "connected", viewer_count=42, stream_started_at=110000))
    assert window.uptime.text() == "LIVE 25:00:00"
    assert window.status_dots["twitch"].text() == "●TW 42"
    assert window.clock.isActive()
    window.header.hide()
    window.settings.appearance.show_header_status = False
    window.settings.appearance.theme_id = "null_default"
    window.apply_appearance()
    assert window.emblem.isHidden() and window.uptime.isVisible()
    monkeypatch.setattr("ui.overlay.time", lambda: 200001)
    window._refresh_clock()
    assert window.uptime.text() == "LIVE 25:00:01"
    _, received = window._statuses["twitch"]
    monkeypatch.setattr("ui.overlay.monotonic", lambda: received + 91)
    window._refresh_clock()
    assert window.metrics.isHidden() and not window.clock.isActive()
    window.set_status(ConnectionStatus("twitch", "connected", stream_started_at=200000))
    assert window.uptime.text() == "LIVE 00:00:01"
    window.set_status(ConnectionStatus("twitch", "connecting"))
    assert window.uptime.isHidden() and not window.clock.isActive()
