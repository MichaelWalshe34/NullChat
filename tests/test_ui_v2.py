import base64
import ctypes
import json
from dataclasses import replace
from threading import Thread
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, QThread, Qt
from PySide6.QtGui import QGuiApplication, QMovie
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox, QStyle, QStyleOptionSpinBox, QWidget

from test_ui_config import MemoryKeyring, app, chat, window
from config.store import ConfigStore
from core.bus import ChatEventBus
from core.models import CachedAsset, ChatMessage, ConnectionStatus, EmoteToken, MessageSegment
from core.settings_schema import (
    BUILTIN_THEMES, DENSITY_PRESETS, AppSettings, AppearanceSettings, PresetValidationError,
    export_preset_json, import_preset_json, resolve_theme_colors,
)
from main import build_overlay
from ui import win32_tools
from ui.emote_pool import EmoteAssetPool
from ui.theme import build_stylesheet


def test_v2_migration_and_recursive_secret_key_stripping(tmp_path, monkeypatch):
    from keyring.backends import Windows

    vault = MemoryKeyring()
    monkeypatch.setattr(Windows, "WinVaultKeyring", lambda: vault)
    store = ConfigStore(tmp_path)
    store.path.write_text(json.dumps({
        "pinned": False, "opacity": .55, "twitch_channel": "test",
        "youtube_api_key": "private-only", "streamer": {"password": "no"},
    }), encoding="utf-8")
    settings = store.load_settings()
    assert settings.schema_version == 2 and not settings.streamer.always_on_top
    assert settings.appearance.window_opacity == .55
    assert settings.appearance.background_opacity == AppearanceSettings().background_opacity
    settings.appearance.custom_colors["text"] = "#ABCDEF"
    settings.filters.mention_aliases = ["streamer"]
    settings.saved_presets = {"Test": {"show_avatars": False, "token": "private-only"},
                             "Password": {"window_opacity": .4}}
    store.save_settings(settings)
    store.set_youtube_api_key("private-only")
    store.set_twitch_oauth_token("private-only")
    loaded = store.load_settings()
    assert loaded.saved_presets["Test"]["show_avatars"] is False
    assert loaded.twitch_channel == "test"
    assert loaded.appearance == settings.appearance and loaded.streamer == settings.streamer
    assert loaded.filters == settings.filters
    assert store.get_twitch_oauth_token() == store.get_youtube_api_key() == "private-only"
    assert set(vault.values) == {("NullChat", "twitch_oauth_token"), ("NullChat", "youtube_api_key")}
    assert not any(term in store.path.read_text().lower() for term in ("private-only", "password", "token", "api_key"))
    assert list(tmp_path.iterdir()) == [store.path]
    store.save_settings(loaded)
    assert store.load_settings() == loaded


def test_preset_round_trip():
    appearance = AppearanceSettings(theme_id="null_midnight", custom_colors={"text": "#ABCDEF"}, message_style="lines")
    assert import_preset_json(export_preset_json("Night Shift", appearance)) == ("Night Shift", appearance)


@pytest.mark.parametrize("bad", [
    "{", " " * 65537, '[]',
    {"preset_schema_version": 91}, {"youtube_api_key": "test"},
    {"appearance": {"token": "test"}}, {"appearance": {"custom_colors": {"surface": "red"}}},
    {"unexpected": True}, {"appearance": {"unexpected": True}},
])
def test_preset_rejects_bad_input(bad):
    if isinstance(bad, dict):
        bad = json.dumps({"preset_schema_version": 1, "appearance": {}, "name": "Test", **bad})
    with pytest.raises(PresetValidationError):
        import_preset_json(bad)


@pytest.mark.parametrize("theme", ("null_default", "null_midnight", "null_lilac_mist", "high_contrast"))
def test_theme_resolution_and_stylesheet(theme):
    a = AppearanceSettings(theme_id=theme, custom_colors={"accent_secondary": "#5D26FA"}, background_opacity=.5)
    colors = resolve_theme_colors(a)
    css = build_stylesheet(a)
    background = BUILTIN_THEMES[theme].colors.background
    assert colors.background == background and colors.accent_secondary == "#5D26FA"
    assert "#5D26FA" in css
    assert f"rgba({int(background[1:3],16)}, {int(background[3:5],16)}, {int(background[5:],16)}, 128)" in css
    assert 'font-family: "Segoe UI"' in css
    if theme == "high_contrast":
        assert "2px solid #FFFF00" in css and "#FFFFFF" in css
    assert build_stylesheet(replace(a, window_opacity=.25)) == css
    assert build_stylesheet(replace(a, background_opacity=0.0)) != css


def test_live_preview_density_fields_and_reset(window, app):
    drawer = window.drawer
    drawer.appearance_changed.connect(window.apply_appearance)
    window.show()
    window.open_page(1)
    app.processEvents()
    original = drawer.preview.delegate.sizeHint(None, drawer.preview.model.index(0, 0)).height()
    controls = drawer.appearance_controls
    for name in DENSITY_PRESETS:
        controls["density"].setCurrentIndex(controls["density"].findData(name))
        for field, value in DENSITY_PRESETS[name].items():
            assert getattr(drawer.preview.delegate.appearance, field) == value
    assert drawer.preview.delegate.sizeHint(None, drawer.preview.model.index(0, 0)).height() > original
    controls["message_style"].setCurrentIndex(controls["message_style"].findData("lines"))
    assert drawer.preview.delegate.appearance.message_style == "lines"
    for field in ("show_avatars", "show_timestamps", "show_usernames", "show_platform_badges"):
        controls[field].setChecked(not controls[field].isChecked())
        assert getattr(window.delegate.appearance, field) is controls[field].isChecked()
    layout, _ = drawer.preview.delegate._row_layout(310, drawer.preview.model.index(0, 0))
    assert "Nova" not in layout.text() and "[TW]" not in layout.text()
    drawer.reset_field("font_size")
    assert controls["font_size"].value() == AppearanceSettings().font_size
    controls["window_opacity"].setValue(62)
    controls["background_opacity"].setValue(20)
    assert window.windowOpacity() == pytest.approx(.62, abs=1 / 255)
    assert drawer.preview.delegate.appearance.background_opacity == .2
    for button in drawer.findChildren(type(drawer.load_preset)):
        if button.text() == "Restore appearance defaults":
            button.click()
            break
    assert window.settings.appearance == AppearanceSettings()


def test_appearance_spinbox_arrow_buttons_step_values(window, app):
    window.open_page(1)
    page = window.drawer.tabs.currentWidget()
    for field in ("font_size", "line_height"):
        spin = window.drawer.appearance_controls[field]
        page.ensureWidgetVisible(spin)
        app.processEvents()
        option = QStyleOptionSpinBox()
        spin.initStyleOption(option)
        up, down = [spin.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, arrow, spin)
                    for arrow in (QStyle.SubControl.SC_SpinBoxUp, QStyle.SubControl.SC_SpinBoxDown)]
        assert spin.rect().contains(up) and spin.rect().contains(down) and not up.intersects(down)
        start = spin.value()
        QTest.mouseClick(spin, Qt.MouseButton.LeftButton, pos=up.center())
        assert spin.value() > start
        QTest.mouseClick(spin, Qt.MouseButton.LeftButton, pos=down.center())
        assert spin.value() == start


def test_full_restore_through_dialog(app, tmp_path, monkeypatch):
    store = ConfigStore(tmp_path, MemoryKeyring())
    store.set_twitch_oauth_token("private-test")
    settings = AppSettings(appearance=AppearanceSettings(theme_id="null_midnight"), saved_presets={"Demo": {}})
    settings.filters.highlight_raids = False
    store.save_settings(settings)
    overlay = build_overlay(app, store, connector_factory=lambda bus: {}, native_tools=False)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    try:
        overlay.show()
        app.processEvents()
        overlay.drawer._restore_defaults()
        assert overlay.settings.appearance == AppearanceSettings()
        assert overlay.settings.filters.highlight_raids
        assert not overlay.settings.saved_presets
        assert store.get_twitch_oauth_token() == "private-test"
    finally:
        overlay.close()


def test_native_safe_plain_layout_and_inline_emote(window):
    token = EmoteToken("1", "wave", "7tv", "https://cdn.7tv.app/emote/1", True)
    raw = "<img src=x onerror=alert(1)><b>hi</b>"
    payload = raw + " &lt;script&gt;alert(1)&lt;/script&gt; &amp; don&#x27;t"
    displayed = raw + " <script>alert(1)</script> & don't"
    row = ChatMessage("1", "twitch", "&lt;b&gt;user&lt;/b&gt;", payload, 0, badges=["<u>Mod</u>"],
                      segments=[MessageSegment("text", payload), MessageSegment("emote", emote=token)])
    window.pool.cache = Mock(get=Mock(return_value=None))
    window.settings.appearance.animations_enabled = False
    window.apply_appearance()
    window.append_messages([row])
    index = window.model.index(0, 0)
    layout, _ = window.delegate._row_layout(window.feed.viewport().width(), index)
    assert layout.text() == f"[TW]  <b>user</b>  <u>Mod</u>  {displayed}\u2003"
    assert window.model.data(index) == f"[TW]  <b>user</b>  {displayed}"
    assert all(span.start + span.length <= layout.text().index(raw) or span.start >= layout.text().index(raw) + len(displayed)
               for span in layout.formats())
    assert row.text == payload and row.segments[0].text == payload
    assert window.feed.viewport().grab().size().width() > 0
    window.pool.cache.request_fetch.assert_called_once()


def test_plain_system_text_and_emote_fallback_decode_entities_once(window):
    token = EmoteToken("1", "&lt;wave&gt; &amp;amp;", "7tv", "", False)
    window.append_messages([
        ChatMessage("1", "twitch", "Mint &amp; Lilac", "", 0, system_text="&lt;i&gt;Ready&lt;/i&gt;"),
        ChatMessage("2", "twitch", "Nova", token.code, 0, segments=[MessageSegment("emote", emote=token)]),
    ])
    for i, displayed in enumerate(("[TW]  Mint & Lilac  <i>Ready</i>", "[TW]  Nova  <wave> &amp;")):
        index = window.model.index(i, 0)
        layout, _ = window.delegate._row_layout(window.feed.viewport().width(), index)
        assert layout.text() == window.model.data(index, Qt.ItemDataRole.AccessibleTextRole) == displayed


# Two frames; no network or installed third-party player required.
GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH/C05FVFNDQVBFMi4wAwEAAAAh+QQACgAAACwAAAAAAQABAAACAkQBADs=")
GIF = GIF[:-1] + base64.b64decode("IfkEAAoAAAAsAAAAAAEAAQAAAgJMAQA7")


def test_emote_pool_limits_animation_and_stops_all(app):
    class Cache:
        def get(self, url):
            return CachedAsset(url, url, "image/gif", GIF, True, len(GIF))

    cache = Cache()
    pool = EmoteAssetPool(cache)
    for i in range(75):
        url = f"https://cdn.7tv.app/emote/{i}"
        image = pool.pixmap(url, animated=True)
        assert image is not None and not image.isNull()
    assert len(pool._movies) == pool.MAX_MOVIES == 64
    pool.pause_all()
    assert all(movie.state() != QMovie.MovieState.Running for movie, _, _ in pool._movies.values())
    pool.resume_all()
    assert any(movie.state() == QMovie.MovieState.Running for movie, _, _ in pool._movies.values())
    pool.set_animations_enabled(False)
    assert not pool._movies
    for i in range(300):
        assert pool.pixmap(f"https://cdn.7tv.app/emote/{i}", animated=True) is not None
    assert len(pool._pixmaps) == pool.MAX_PIXMAPS == 256
    pool.shutdown()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not pool.findChildren(QMovie) and not pool._pixmaps and not pool._tick.isActive()
    assert pool.pixmap("https://cdn.7tv.app/emote/0") is None


def test_asset_completion_posts_to_qt_thread_and_validates_urls(app):
    cache = Mock()
    cache.get.return_value = None
    pool = EmoteAssetPool(cache)
    seen = []
    pool.asset_updated.connect(lambda: seen.append(QThread.currentThread()))
    pool.pixmap("http://cdn.7tv.app/emote/x")
    pool.pixmap("https://cdn.7tv.app.evil.test/emote/x")
    pool.pixmap("https://cdn.7tv.app/emote/x", avatar=True)
    cache.get.assert_not_called()
    url = "https://cdn.7tv.app/emote/x"
    pool.pixmap(url)
    pool.pixmap(url)
    cache.request_fetch.assert_called_once()
    ready = cache.request_fetch.call_args.kwargs["on_ready"]
    worker = Thread(target=ready, args=(url,))
    worker.start()
    worker.join()
    assert not seen
    QTest.qWait(100)
    assert seen == [app.thread()]
    pool.shutdown()


def test_jump_to_newest_and_platform_search(window, app):
    window.append_messages(chat(0, 120))
    app.processEvents()
    bar = window.feed.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    window.append_messages(chat(120, 123))
    assert window.jump_button.isVisible()
    assert window.jump_button.text() == "Jump to newest (3)"
    window.jump_button.click()
    assert bar.value() == bar.maximum()
    assert window.jump_button.isHidden()
    window.sidebar_button.click()
    window.search.setText("Message 122")
    QTest.qWait(180)
    assert window.model.rowCount() == 1
    window.platform_pills["twitch"].click()
    assert window.model.rowCount() == 0


def test_retry_badges_count_down_without_html(window, monkeypatch):
    window.set_status(ConnectionStatus("youtube", "connecting", "<b>test</b>", retry_in_seconds=3.2, rate_limited=True))
    dot = window.status_dots["youtube"]
    assert "Rate limited" in dot.toolTip() and "Retrying in 4s" in dot.toolTip()
    assert window.drawer.details["youtube"].text().startswith("<b>test</b>")
    assert window.drawer.details["youtube"].textFormat() == Qt.TextFormat.PlainText
    status, start = window._statuses["youtube"]
    monkeypatch.setattr("ui.overlay.monotonic", lambda: start + 4)
    window._update_statuses()
    assert "Retrying" not in dot.toolTip()
    assert not window._countdown.isActive()


@pytest.mark.parametrize("text, expected", [
    ("Ctrl+Shift+U", (0x4006, 0x55)), ("Ctrl+Shift+H", (0x4006, 0x48)),
    ("Alt+Win+F12", (0x4009, 0x7B)), ("Shift+PageUp", (0x4004, 33)),
    ("U", None), ("Ctrl++U", None), ("Ctrl+Wut", None), ("", None),
])
def test_parse_hotkey(text, expected):
    assert win32_tools.parse_hotkey(text) == expected


def test_native_wrappers_preserve_options(monkeypatch):
    user = Mock()
    style = win32_tools.WS_EX_LAYERED | 0x80
    user.get_style.return_value = style
    user.set_style.return_value = style
    monkeypatch.setattr(win32_tools, "_user32", lambda: user)
    ok, _ = win32_tools.set_click_through(5, True)
    assert ok
    flagged = style | win32_tools.WS_EX_TRANSPARENT
    user.set_style.assert_called_once_with(5, win32_tools.GWL_EXSTYLE, flagged)
    assert user.SetWindowPos.call_args.args[-1] & win32_tools.SWP_FRAMECHANGED
    user.get_style.return_value = flagged
    assert win32_tools.set_click_through(5, False)[0]
    assert user.set_style.call_args.args[-1] == style
    assert win32_tools.set_always_on_top(5, True)[0]
    user.SetWindowPos.assert_called_with(5, -1, 0, 0, 0, 0, 19)
    assert win32_tools.set_capture_excluded(5, True)[0]
    user.SetWindowDisplayAffinity.assert_called_with(5, 0x11)
    user.SetWindowDisplayAffinity.return_value = False
    assert not win32_tools.set_capture_excluded(5, False)[0]
    monkeypatch.setattr(win32_tools, "_user32", lambda: None)
    assert not win32_tools.set_click_through(5, True)[0]


def test_global_hotkey_remaps_without_losing_previous_registration(app, monkeypatch):
    user = Mock()
    mock_app = Mock()
    monkeypatch.setattr(win32_tools, "_user32", lambda: user)
    manager = win32_tools.GlobalHotkeyManager(mock_app, 123)
    received = []
    manager.hotkey_triggered.connect(received.append)
    assert manager.register("unlock", "Ctrl+Shift+U")[0]
    user.RegisterHotKey.return_value = False
    assert not manager.register("unlock", "Ctrl+Shift+I")[0]
    user.UnregisterHotKey.assert_not_called()
    info = win32_tools.wintypes.MSG()
    info.hWnd, info.message, info.wParam = 123, win32_tools.WM_HOTKEY, 1
    assert manager.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(info)) == (True, 0)
    assert received == ["unlock"]
    user.RegisterHotKey.return_value = True
    assert manager.register("unlock", "Ctrl+Shift+I")[0]
    user.UnregisterHotKey.assert_called_once_with(123, 1)
    manager.unregister_all()
    user.UnregisterHotKey.assert_called_with(123, 2)
    mock_app.removeNativeEventFilter.assert_called_once_with(manager)


def test_native_hotkeys_unlock_and_toggle_overlay_visibility(app, tmp_path):
    if not win32_tools.native_window_supported():
        pytest.skip("requires the real Windows Qt backend")
    user = ctypes.WinDLL("user32", use_last_error=True)
    wt = win32_tools.wintypes
    post = user.PostMessageW
    post.argtypes = wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM
    post.restype = wt.BOOL
    style = user.GetWindowLongW
    style.argtypes = wt.HWND, ctypes.c_int
    style.restype = wt.LONG
    store = ConfigStore(tmp_path, MemoryKeyring())
    settings = AppSettings()
    settings.streamer.click_through_hotkey = "Ctrl+Alt+Shift+F9"
    settings.streamer.toggle_visibility_hotkey = "Ctrl+Alt+Shift+F10"
    settings.streamer.click_through = True
    store.save_settings(settings)
    overlay = build_overlay(app, store, connector_factory=lambda bus: {}, native_tools=True)
    try:
        overlay.show()
        app.processEvents()
        hwnd = int(overlay.winId())
        assert not overlay.settings.streamer.click_through
        assert not style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT
        overlay.lock_button.click()
        assert overlay.settings.streamer.click_through is True
        assert style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT

        def hotkey(slot, key):
            assert post(hwnd, win32_tools.WM_HOTKEY, slot, (key << 16) | 7)
            QTest.qWait(100)

        hotkey(1, 0x78)  # F9
        assert overlay.settings.streamer.click_through is False
        assert not style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT
        assert overlay.isVisible()
        hotkey(2, 0x79)  # F10
        assert not overlay.isVisible()
        hotkey(2, 0x79)
        assert overlay.isVisible()
        if hasattr(overlay, "tray"):
            overlay.lock_button.click()
            assert style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT
            overlay.tray.contextMenu().actions()[0].trigger()
            assert not overlay.settings.streamer.click_through
            assert not style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT
        overlay.lock_button.click()
        assert overlay.settings.streamer.click_through
        overlay.showMinimized()
        app.processEvents()
        assert not overlay.settings.streamer.click_through
        assert not style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT
        overlay.showNormal()
        other = QWidget()
        other.show()
        other.activateWindow()
        QTest.qWait(100)
        assert other.isActiveWindow()
        overlay.lock_button.click()
        assert overlay.settings.streamer.click_through
        overlay.activateWindow()
        QTest.qWait(100)
        assert overlay.isActiveWindow()
        assert not overlay.settings.streamer.click_through
        assert not style(hwnd, win32_tools.GWL_EXSTYLE) & win32_tools.WS_EX_TRANSPARENT
        other.close()
    finally:
        overlay.close()


def test_activating_locked_overlay_requests_unlock(window, monkeypatch):
    requested = []
    window.click_through_requested.connect(requested.append)
    window.settings.streamer.click_through = True
    monkeypatch.setattr(window, "isActiveWindow", lambda: True)
    window.changeEvent(QEvent(QEvent.Type.ActivationChange))
    assert requested == [False]


def test_multi_monitor_clamping(window, monkeypatch):
    primary = Mock()
    primary.name.return_value = "main"
    primary.availableGeometry.return_value = QRect(-1200, 50, 1100, 780)
    secondary = Mock()
    secondary.name.return_value = "other"
    secondary.availableGeometry.return_value = QRect(400, 120, 680, 540)
    monkeypatch.setattr(QGuiApplication, "primaryScreen", lambda: primary)
    monkeypatch.setattr(QGuiApplication, "screens", lambda: [primary, secondary])
    settings = AppSettings(screen_name="other", window_x=-9000, window_y=9999, dpi_scale=1.75)
    win32_tools.restore_window_to_screen(window, settings)
    assert secondary.availableGeometry().contains(window.geometry())
    assert window.height() == 540
    assert window.pos() == QPoint(400, 120)
    settings.screen_name = "unplugged"
    win32_tools.restore_window_to_screen(window, settings)
    assert primary.availableGeometry().contains(window.geometry())
    assert window.pos() == QPoint(-1200, 170)


def test_build_overlay_injects_pipeline_and_wires_filter_and_shutdown(app, tmp_path):
    pipeline = Mock(emote_cache=None)
    pipeline.emote_provider_status.return_value = {"7tv": "Ready"}
    pipeline_factory = Mock(return_value=pipeline)
    factory = Mock(return_value={})
    bus = ChatEventBus()
    overlay = build_overlay(app, ConfigStore(tmp_path, MemoryKeyring()), bus, factory,
                            pipeline_factory=pipeline_factory, native_tools=False)
    try:
        overlay.show()
        app.processEvents()
        factory.assert_called_once_with(bus, pipeline=pipeline)
        assert pipeline_factory.call_args.kwargs["bus"] is None
        control = overlay.drawer.filter_controls["emote_providers", "7tv"]
        control.setChecked(True)
        assert pipeline.update_config.call_args.args[0].emote_providers["7tv"]
        assert overlay.drawer.provider_labels["7tv"].text() == "Ready"
        overlay.search.setText("wave")
        pipeline.search_recent.return_value = chat(1, 2)
        for _ in range(100):
            if pipeline.search_recent.called:
                break
            QTest.qWait(20)
        assert pipeline.search_recent.call_args.args[0].text == "wave"
        assert overlay.model.rowCount() == 1
    finally:
        overlay.close()
    pipeline.close.assert_called_once()
