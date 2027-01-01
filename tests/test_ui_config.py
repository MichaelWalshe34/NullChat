import ast
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from keyring.errors import PasswordDeleteError
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

# main.py is an executable entry point, not an installed package.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.store import ConfigStore, CredentialError, Preferences
from core.bus import ChatEventBus
from core.models import ChatMessage, ConnectionStatus
from main import build_overlay
from ui.overlay import ChatDelegate, OverlayWindow


class MemoryKeyring:
    def __init__(self):
        self.values = {}

    def get_password(self, service, name):
        return self.values.get((service, name))

    def set_password(self, service, name, value):
        self.values[service, name] = value

    def delete_password(self, service, name):
        if self.values.pop((service, name), None) is None:
            raise PasswordDeleteError("Not found")


@pytest.fixture(scope="session")
def app():
    app = QApplication.instance() or QApplication(["nullchat-tests"])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def window(app):
    widget = OverlayWindow()
    widget.show()
    app.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    app.processEvents()


def chat(start, end):
    return [
        ChatMessage(str(i), "twitch", "Example", f"Message {i}", 0, "#C8A2FF")
        for i in range(start, end)
    ]


def test_preferences_round_trip_and_clamping(tmp_path):
    store = ConfigStore(tmp_path)
    prefs = Preferences("twitch_name", "video_id", "@tiktok", 35, 40, 455, 680, False, 0.71)
    store.save(prefs)
    assert store.load() == prefs
    prefs.opacity = 2
    store.save(prefs)
    assert store.load().opacity == json.loads(store.path.read_text())["appearance"]["window_opacity"] == 1.0
    store.path.write_text('{"opacity": -10, "pinned": false, "window_width": true}')
    assert store.load() == Preferences(window_width=440, window_height=660, pinned=False, opacity=0.25)


def test_failed_atomic_replace_leaves_config_intact(tmp_path, monkeypatch):
    store = ConfigStore(tmp_path)
    store.save(Preferences(twitch_channel="saved"))

    def locked(*_):
        raise PermissionError("locked")

    monkeypatch.setattr(Path, "replace", locked)
    with pytest.raises(PermissionError):
        store.save(Preferences(twitch_channel="unsaved"))
    assert store.load().twitch_channel == "saved"
    assert list(tmp_path.iterdir()) == [store.path]


def test_secrets_are_keyring_only_and_can_be_deleted(tmp_path):
    backend = MemoryKeyring()
    store = ConfigStore(tmp_path, backend)
    store.set_youtube_api_key("test-private-yt")
    store.set_twitch_oauth_token("test-private-tw")
    store.save(Preferences(youtube_video="public-id"))
    assert store.get_youtube_api_key() == "test-private-yt"
    assert store.get_twitch_oauth_token() == "test-private-tw"
    assert backend.values == {
        ("NullChat", "youtube_api_key"): "test-private-yt",
        ("NullChat", "twitch_oauth_token"): "test-private-tw",
    }
    contents = store.path.read_text(encoding="utf-8")
    assert "test-private" not in contents and "api_key" not in contents and "oauth_token" not in contents
    store.set_youtube_api_key("")
    store.delete_twitch_oauth_token()
    store.delete_youtube_api_key()  # The backend reports an already absent key.
    assert store.get_youtube_api_key() == store.get_twitch_oauth_token() == ""
    assert not backend.values


def test_failing_keyring_never_falls_back_to_files_or_shows_backend_text(tmp_path, capsys):
    backend = Mock()
    backend.set_password.side_effect = OSError("private backend details")
    backend.get_password.side_effect = OSError("private backend details")
    store = ConfigStore(tmp_path, backend)
    with pytest.raises(CredentialError, match=r"Could not update Windows Credential Manager\.") as error:
        store.set_youtube_api_key("private string")
    assert error.value.__suppress_context__
    with pytest.raises(CredentialError, match=r"Could not read Windows Credential Manager\."):
        store.get_youtube_api_key()
    assert not list(tmp_path.iterdir())
    assert capsys.readouterr() == ("", "")


def test_feed_cap_preserves_latest_500(window):
    window.append_messages(chat(0, 400))
    window.append_messages(chat(400, 550))
    assert window.feed.model().rowCount() == 500
    assert window.model.data(window.model.index(0, 0)).endswith("Message 50")
    assert window.model.data(window.model.index(499, 0)).endswith("Message 549")
    window.append_messages(chat(550, 950))
    assert window.feed.model().rowCount() == 500
    assert window.model.data(window.model.index(0, 0)).endswith("Message 450")


def test_usernames_and_messages_remain_literal_in_the_delegate(window):
    payload = "<img src=x onerror=alert(1)><b>hi</b> &lt;ok&gt;"
    username = "<b>🙂</b>"
    window.append_messages([ChatMessage("1", "youtube", username, payload, 0, "#fff; invalid")])
    index = window.model.index(0, 0)
    delegate = window.feed.itemDelegate()
    assert isinstance(delegate, ChatDelegate)
    layout, _ = delegate._row_layout(window.feed.viewport().width(), index)
    assert layout.text() == window.model.data(index) == f"[YT]  {username}  <img src=x onerror=alert(1)><b>hi</b> <ok>"
    user_span = layout.formats()[1]
    assert user_span.length == len(username) + 1  # Qt counts the emoji as two UTF-16 units.
    assert user_span.format.foreground().color().isValid()


def test_autoscroll_pauses_and_resumes(window, app):
    window.append_messages(chat(0, 100))
    app.processEvents()
    bar = window.feed.verticalScrollBar()
    assert bar.value() == bar.maximum() > 0
    bar.setValue(bar.maximum() // 2)
    previous = bar.value()
    window.append_messages(chat(100, 101))
    app.processEvents()
    assert bar.value() == previous < bar.maximum()
    bar.setValue(bar.maximum() - 4)
    window.append_messages(chat(101, 102))
    app.processEvents()
    assert bar.value() == bar.maximum()


def test_pruning_while_scrolled_preserves_the_visible_anchor(window):
    window.append_messages(chat(0, 500))
    bar = window.feed.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    point = QPoint(1, 0)
    before = window.feed.indexAt(point)
    text = before.data()
    top = window.feed.visualRect(before).top()
    window.append_messages(chat(500, 520))
    after = window.feed.indexAt(point)
    assert after.data() == text
    assert window.feed.visualRect(after).top() == top


def test_pin_toggle_preserves_scroll_position_and_bottom_stick(window, app):
    window.append_messages(chat(0, 120))
    app.processEvents()
    bar = window.feed.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    value = bar.value()
    window.pin_button.click()
    app.processEvents()
    assert not window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert bar.value() == value < bar.maximum()
    bar.setValue(bar.maximum())
    window.pin_button.click()
    app.processEvents()
    assert window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
    assert bar.value() == bar.maximum()
    window.append_messages(chat(120, 121))
    assert bar.value() == bar.maximum()


def test_opacity_clamps_and_applies_via_slider(window):
    window.set_opacity(-1)
    assert window.opacity_slider.value() == 25
    assert window.windowOpacity() == pytest.approx(0.25, abs=1 / 255)
    window.set_opacity(2)
    assert window.opacity_slider.value() == 100
    assert window.windowOpacity() == 1.0
    window.opacity_slider.setValue(45)
    assert window.windowOpacity() == pytest.approx(0.45, abs=1 / 255)


def test_settings_signals_masking_and_status(window):
    window.settings_button.click()
    drawer = window.drawer
    assert drawer.isVisible()
    assert drawer.secrets["twitch"].echoMode() == QLineEdit.EchoMode.Password
    assert "youtube" not in drawer.secrets
    callbacks = Mock()
    drawer.connect_requested.connect(callbacks.connect)
    drawer.disconnect_requested.connect(callbacks.disconnect)
    drawer.retry_requested.connect(callbacks.retry)
    drawer.buttons["youtube"]["Connect"].click()
    detail = "<b>Bad video</b>"
    window.set_status(ConnectionStatus("youtube", "error", detail))
    assert drawer.status_labels["youtube"].text() == "error"
    assert drawer.details["youtube"].text() == detail
    assert drawer.details["youtube"].textFormat() == Qt.TextFormat.PlainText
    assert window.status_dots["youtube"].accessibleName() == "YouTube: error"
    drawer.buttons["youtube"]["Disconnect"].click()
    drawer.buttons["youtube"]["Retry"].click()
    callbacks.connect.assert_called_once_with("youtube")
    callbacks.disconnect.assert_called_once_with("youtube")
    callbacks.retry.assert_called_once_with("youtube")
    window.settings_button.click()
    assert not drawer.isVisible()


def test_resize_hit_testing_all_edges_and_manual_minimum(window, monkeypatch):
    mock_handle = Mock()
    mock_handle.startSystemResize.return_value = False
    monkeypatch.setattr(window, "windowHandle", lambda: mock_handle)
    mid_x, mid_y = window.width() // 2, window.height() // 2
    right, bottom = window.width() - 1, window.height() - 1
    edges = Qt.Edge
    cursors = Qt.CursorShape
    for x, y, zone, shape in (
        (1, mid_y, edges.LeftEdge, cursors.SizeHorCursor),
        (right, mid_y, edges.RightEdge, cursors.SizeHorCursor),
        (mid_x, 1, edges.TopEdge, cursors.SizeVerCursor),
        (mid_x, bottom, edges.BottomEdge, cursors.SizeVerCursor),
        (1, 1, edges.TopEdge | edges.LeftEdge, cursors.SizeFDiagCursor),
        (right, 1, edges.TopEdge | edges.RightEdge, cursors.SizeBDiagCursor),
        (1, bottom, edges.BottomEdge | edges.LeftEdge, cursors.SizeBDiagCursor),
        (right, bottom, edges.BottomEdge | edges.RightEdge, cursors.SizeFDiagCursor),
    ):
        point = QPoint(x, y)
        screen_point = QPointF(window.mapToGlobal(point))
        move = QMouseEvent(QEvent.Type.MouseMove, QPointF(point), screen_point,
                           Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        window.mouseMoveEvent(move)
        assert window.cursor().shape() == shape
        press = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(point), screen_point,
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        window.mousePressEvent(press)
        mock_handle.startSystemResize.assert_called_with(zone)
        if zone == edges.BottomEdge | edges.RightEdge:
            shift = QPointF(-500, -500)
            drag = QMouseEvent(QEvent.Type.MouseMove, QPointF(point) + shift, screen_point + shift,
                               Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
            window.mouseMoveEvent(drag)
            assert window.size() == window.minimumSize()
        window.mouseReleaseEvent(press)


def test_unmerged_connector_package_explains_unavailable_state(app, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "connectors", None)
    window = build_overlay(app, ConfigStore(tmp_path, MemoryKeyring()))
    try:
        assert "missing from this development build" in window.empty.text()
        assert window.drawer.status_labels["twitch"].text() == "error"
        assert not window.drawer.buttons["twitch"]["Connect"].isEnabled()
    finally:
        window.close()
        window.deleteLater()


@pytest.mark.parametrize("shutdown_failure", [False, True])
def test_injected_lifecycle_polls_bus_and_saves_on_close(app, tmp_path, shutdown_failure):
    bus = ChatEventBus()
    connectors = {"twitch": Mock()}
    stop = Mock(side_effect=RuntimeError("Shutdown failed") if shutdown_failure else None)
    store = ConfigStore(tmp_path, MemoryKeyring())
    store.set_twitch_oauth_token("test-private-tw")
    store.save(Preferences(twitch_channel="autostart", pinned=False))
    window = build_overlay(app, store, bus, lambda supplied: connectors if supplied is bus else {}, stop)
    try:
        window.show()
        app.processEvents()
        connectors["twitch"].start.assert_called_once_with("autostart", "test-private-tw")
        bus.publish_message(chat(1, 2)[0])
        bus.publish_status(ConnectionStatus("twitch", "connected", "Channel connected"))
        for _ in range(100):
            if window.model.rowCount():
                break
            QTest.qWait(20)
        assert window.model.rowCount() == 1
        assert window.drawer.status_labels["twitch"].text() == "connected"
        bus.publish_status(ConnectionStatus("twitch", "error", "Error exposing test-private-tw"))
        for _ in range(100):
            if window.drawer.status_labels["twitch"].text() == "error":
                break
            QTest.qWait(20)
        assert window.drawer.status_labels["twitch"].text() == "error"
        assert "test-private-tw" not in window.drawer.details["twitch"].text()
        window.drawer.targets["twitch"].setText("new-channel")
        window.drawer.secrets["twitch"].setText("new-private")
        window.drawer.save_requested.emit()
        assert store.load().twitch_channel == "new-channel"
        assert store.get_twitch_oauth_token() == "new-private"
        window.set_opacity(0.52)
        window.close()
        stop.assert_called_once_with(connectors)
        assert connectors["twitch"].stop.call_count == int(shutdown_failure)
        assert store.load().opacity == 0.52
        assert "new-private" not in store.path.read_text()
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("filename", ["build.spec", "main.py"])
def test_python_source_parses(filename):
    path = ROOT / filename
    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
