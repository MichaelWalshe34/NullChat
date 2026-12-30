from __future__ import annotations

import sys

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

from config.store import ConfigStore, CredentialError
from core.bus import ChatEventBus
from core.models import ConnectionStatus
from ui.overlay import OverlayWindow
from ui.settings import SECRET_FIELDS, TARGET_FIELDS


def build_overlay(
    app: QApplication,
    store: ConfigStore | None = None,
    bus: ChatEventBus | None = None,
    connector_factory=None,
    connector_shutdown=None,
) -> OverlayWindow:
    store = store if store is not None else ConfigStore()
    bus = bus if bus is not None else ChatEventBus()
    prefs = store.load()
    saved_secrets = {}
    credential_error = ""
    for platform, (field, _) in SECRET_FIELDS.items():
        try:
            saved_secrets[platform] = getattr(store, f"get_{field}")()
        except CredentialError as error:
            credential_error = str(error)
    window = OverlayWindow(prefs, saved_secrets)
    drawer = window.drawer
    drawer.set_feedback(credential_error)

    if connector_factory is None:
        try:
            from connectors import create_connectors, shutdown_connectors
        except ModuleNotFoundError as error:
            if error.name != "connectors":
                raise
        else:
            connector_factory = create_connectors
            connector_shutdown = connector_shutdown or shutdown_connectors

    connectors = connector_factory(bus) if connector_factory is not None else {}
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

    def start(platform: str) -> None:
        connector = connectors.get(platform)
        if connector is None:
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

    def save() -> None:
        for platform, (field, _, _) in TARGET_FIELDS.items():
            setattr(prefs, field, drawer.targets[platform].text().strip())
        window.save_geometry(prefs)
        try:
            store.save(prefs)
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

    drawer.connect_requested.connect(start)
    drawer.retry_requested.connect(start)
    drawer.disconnect_requested.connect(disconnect)
    drawer.save_requested.connect(save)

    def pump() -> None:
        window.append_messages(bus.drain_messages())
        latest = {status.platform: status for status in bus.drain_statuses()}
        for status in latest.values():
            if status.platform in connectors:
                detail = status.detail
                for secret in (active_secrets.get(status.platform), saved_secrets.get(status.platform)):
                    if secret and secret in detail:
                        detail = "The connector returned a status containing private data."
                        break
                window.set_status(ConnectionStatus(status.platform, status.state, detail))

    timer = QTimer(window)
    timer.setTimerType(Qt.TimerType.CoarseTimer)
    timer.timeout.connect(pump)
    timer.start(50)

    closed = False

    def start_configured() -> None:
        if not closed:
            for platform, input_box in drawer.targets.items():
                if input_box.text().strip():
                    start(platform)

    def close() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        timer.stop()
        try:
            window.save_geometry(prefs)
            store.save(prefs)
        except OSError:
            pass
        finally:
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

    window.closing.connect(close)
    app.aboutToQuit.connect(close)
    QTimer.singleShot(0, window, start_configured)
    return window


def main(argv: list[str] | None = None) -> int:
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("NullChat")
    app.setApplicationDisplayName("NullChat")
    app.setApplicationVersion("0.1.0")
    window = build_overlay(app)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
