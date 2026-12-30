from __future__ import annotations

import sys
from dataclasses import replace
from inspect import Parameter, signature
from time import monotonic

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon

from config.store import ConfigStore, CredentialError
from core.bus import ChatEventBus
from core.models import ConnectionStatus
from core.settings_schema import AppSettings, StreamerSettings, validate_hotkey
from ui.overlay import OverlayWindow
from ui.settings import SECRET_FIELDS, TARGET_FIELDS
from ui.win32_tools import GlobalHotkeyManager, native_window_supported, restore_window_to_screen, set_capture_excluded, set_click_through


def build_overlay(
    app: QApplication,
    store: ConfigStore | None = None,
    bus: ChatEventBus | None = None,
    connector_factory=None,
    connector_shutdown=None,
    *,
    pipeline_factory=None,
    native_tools=True,
) -> OverlayWindow:
    store = store if store is not None else ConfigStore()
    bus = bus if bus is not None else ChatEventBus()
    settings = store.load_settings()
    saved_secrets = {}
    credential_error = ""
    for platform, (field, _) in SECRET_FIELDS.items():
        try:
            saved_secrets[platform] = getattr(store, f"get_{field}")()
        except CredentialError as error:
            credential_error = str(error)

    if connector_factory is None:
        try:
            import connectors as package
        except ModuleNotFoundError as error:
            if error.name != "connectors":
                raise
        else:
            connector_factory = package.create_connectors
            connector_shutdown = connector_shutdown or package.shutdown_connectors
            pipeline_factory = pipeline_factory or getattr(package, "create_pipeline", None)
    pipeline = pipeline_factory(bus=None, config=settings.filters.to_pipeline_config()) if pipeline_factory else None
    native = native_tools and native_window_supported()
    window = OverlayWindow(settings, saved_secrets, pipeline=pipeline, native_tools=native)
    drawer = window.drawer
    drawer.set_feedback(credential_error)

    connectors = {}
    if connector_factory is not None:
        params = signature(connector_factory).parameters
        accepts_pipeline = "pipeline" in params or any(p.kind is Parameter.VAR_KEYWORD for p in params.values())
        connectors = connector_factory(bus, pipeline=pipeline) if accepts_pipeline else connector_factory(bus)

    unavailable = "Connector package is missing from this development build."
    if connector_factory is None:
        window.empty.setText(unavailable)
    drawer.available = set(connectors)
    for platform in TARGET_FIELDS:
        window.set_status(
            bus.get_status(platform) if platform in connectors else ConnectionStatus(
                platform, "error", unavailable if connector_factory is None else "Connector unavailable.",
            )
        )
    active_secrets = {}
    hotkeys = GlobalHotkeyManager(app, int(window.winId()) if native else 0)
    if native:
        window.use_native_handle(hotkeys.hwnd)

    def start(platform: str) -> None:
        connector = connectors.get(platform)
        if connector is None:
            return
        if not settings.filters.enabled_platforms.get(platform, True):
            window.set_status(ConnectionStatus(platform, "error", "Enable this platform under Emotes & Filters first."))
            return
        target = drawer.targets[platform].text().strip()
        if not target:
            window.set_status(ConnectionStatus(platform, "error", "Enter a channel, video ID, or username."))
            return
        secret = drawer.secrets[platform].text().strip() if platform in drawer.secrets else ""
        active_secrets[platform] = secret
        window.set_status(ConnectionStatus(platform, "connecting"))
        try:
            connector.start(target, secret or None)
        except Exception:
            window.set_status(ConnectionStatus(platform, "error", "Could not start the connection."))

    def disconnect(platform: str) -> None:
        connector = connectors.get(platform)
        if connector is not None:
            try:
                connector.stop()
            except Exception:
                window.set_status(ConnectionStatus(platform, "error", "Could not stop the connection."))

    def save_config() -> None:
        for platform, (field, _, _) in TARGET_FIELDS.items():
            setattr(settings, field, drawer.targets[platform].text().strip())
        window.save_geometry(settings)
        store.save_settings(settings)

    def save() -> None:
        try:
            save_config()
        except OSError:
            drawer.set_feedback("Could not save preferences. No credential changes were made.")
            return
        failure = False
        for platform, (field, _) in SECRET_FIELDS.items():
            value = drawer.secrets[platform].text().strip()
            if value != saved_secrets.get(platform, ""):
                try:
                    getattr(store, f"set_{field}")(value)
                except CredentialError:
                    failure = True
                else:
                    saved_secrets[platform] = value
        drawer.set_feedback(
            "Preferences saved. Some changes could not be saved to Windows Credential Manager."
            if failure else "Settings saved."
        )

    def streamer(field: str, enabled: bool) -> None:
        if field == "always_on_top":
            window.set_pinned(enabled)
            return
        handle = hotkeys.hwnd
        if field == "click_through":
            if enabled and not hotkeys.is_registered("click_through_unlock"):
                ok, detail = False, "Click-through not enabled: register an unlock shortcut first."
            else:
                ok, detail = set_click_through(handle, enabled)
            if ok:
                settings.streamer.click_through = enabled
            window.set_lock_indicator(settings.streamer.click_through)
        else:
            ok, detail = set_capture_excluded(handle, enabled)
            if ok:
                settings.streamer.capture_excluded = enabled
        drawer.stream_status[field].setText(detail)
        drawer.sync_streamer(hotkeys=False)

    def register_shortcuts(unlock: str, visibility: str) -> None:
        for action, field, raw in (("click_through_unlock", "click_through_hotkey", unlock),
                                   ("toggle_visibility", "toggle_visibility_hotkey", visibility)):
            ok, detail = hotkeys.register(action, raw)
            if ok:
                normalized = validate_hotkey(raw, "")
                setattr(settings.streamer, field, normalized)
                drawer.stream_controls[field].setText(normalized)
            drawer.stream_status[field].setText(detail)
        window.set_lock_indicator(settings.streamer.click_through)

    def on_hotkey(action: str) -> None:
        if action == "click_through_unlock":
            streamer("click_through", False)
        elif action == "toggle_visibility":
            if window.isVisible() and not window.isMinimized():
                window.hide()
            else:
                window.showNormal()
                window.raise_()

    # The tray remains clickable even when the overlay ignores mouse input.
    if native and QSystemTrayIcon.isSystemTrayAvailable():
        tray = QSystemTrayIcon(window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon), window)
        menu = QMenu(window)
        unlock = menu.addAction("Unlock click-through and show NullChat")
        def recover() -> None:
            streamer("click_through", False)
            window.showNormal()
            window.raise_()
        unlock.triggered.connect(recover)
        tray.setContextMenu(menu)
        tray.setToolTip("NullChat — right-click to unlock")
        tray.show()
        window.tray = tray

    startup_applied = False

    def native_restore() -> None:
        if native and startup_applied:
            window.set_pinned(settings.streamer.always_on_top)
            if settings.streamer.capture_excluded:
                streamer("capture_excluded", True)
            if settings.streamer.click_through:
                streamer("click_through", True)

    def apply_filters() -> None:
        if pipeline is not None:
            config = settings.filters.to_pipeline_config()
            pipeline.update_config(config)
            pipeline.set_emote_providers(config.emote_providers)
            drawer.set_provider_status(pipeline.emote_provider_status())
        else:
            drawer.set_provider_status({})

    def restore() -> None:
        for platform in connectors:
            disconnect(platform)
        defaults = StreamerSettings()
        register_shortcuts(defaults.click_through_hotkey, defaults.toggle_visibility_hotkey)
        streamer("always_on_top", defaults.always_on_top)
        streamer("click_through", False)
        streamer("capture_excluded", False)
        restore_window_to_screen(window, AppSettings())
        apply_filters()

    drawer.connect_requested.connect(start)
    drawer.retry_requested.connect(start)
    drawer.disconnect_requested.connect(disconnect)
    drawer.save_requested.connect(save)
    drawer.appearance_changed.connect(window.apply_appearance)
    drawer.filters_changed.connect(apply_filters)
    drawer.streamer_requested.connect(streamer)
    drawer.hotkeys_requested.connect(register_shortcuts)
    drawer.restore_requested.connect(restore)
    window.pin_changed.connect(lambda: drawer.sync_streamer(hotkeys=False))
    window.click_through_requested.connect(lambda enabled: streamer("click_through", enabled))
    hotkeys.hotkey_triggered.connect(on_hotkey)
    window.shown.connect(native_restore)

    health_due = 0.0

    def pump() -> None:
        nonlocal health_due
        window.append_messages([m for m in bus.drain_messages() if settings.filters.enabled_platforms.get(m.platform, True)])
        latest = {status.platform: status for status in bus.drain_statuses()}
        secrets = set(active_secrets.values()) | set(saved_secrets.values()) | {box.text().strip() for box in drawer.secrets.values()}
        for status in latest.values():
            if status.platform in connectors:
                if any(secret and secret in status.detail for secret in secrets):
                    status = replace(status, detail="The connector returned a status containing private data.")
                window.set_status(status)
        now = monotonic()
        if pipeline is not None and drawer.isVisible() and drawer.tabs.currentIndex() == 2 and now >= health_due:
            health_due = now + 1
            drawer.set_provider_status(pipeline.emote_provider_status())

    timer = QTimer(window)
    timer.setTimerType(Qt.TimerType.CoarseTimer)
    timer.timeout.connect(pump)
    timer.start(50)
    closed = False

    def start_configured() -> None:
        nonlocal startup_applied
        if closed:
            return
        register_shortcuts(settings.streamer.click_through_hotkey, settings.streamer.toggle_visibility_hotkey)
        requested_capture = settings.streamer.capture_excluded
        settings.streamer.click_through = settings.streamer.capture_excluded = False
        window.set_lock_indicator(False)
        drawer.sync_streamer(hotkeys=False)
        if requested_capture:
            streamer("capture_excluded", True)
        startup_applied = True
        if native:
            window.set_pinned(settings.streamer.always_on_top)
        apply_filters()
        for platform, input_box in drawer.targets.items():
            if input_box.text().strip() and settings.filters.enabled_platforms.get(platform, True):
                start(platform)

    def close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        timer.stop()
        hotkeys.unregister_all()
        window.pool.shutdown()
        try:
            save_config()
        except OSError:
            pass
        try:
            stopped = False
            if connector_shutdown is not None:
                try:
                    connector_shutdown(connectors)
                    stopped = True
                except Exception:
                    pass  # A failed stop must not skip the remaining connectors.
            if not stopped:
                for platform in connectors:
                    disconnect(platform)
        finally:
            if pipeline is not None:
                pipeline.close()
            active_secrets.clear()
            saved_secrets.clear()
            for edit in drawer.secrets.values():
                edit.clear()

    window.closing.connect(close)
    app.aboutToQuit.connect(close)
    QTimer.singleShot(0, window, start_configured)
    return window


def main(argv: list[str] | None = None) -> int:
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("NullChat")
    app.setApplicationDisplayName("NullChat")
    app.setApplicationVersion("0.2.1")
    window = build_overlay(app)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
