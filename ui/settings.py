from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from config.store import Preferences
from core.models import PLATFORMS, ConnectionStatus
from ui.theme import PLATFORM_NAME, STATUS_COLOR

TARGET_FIELDS = {
    "twitch": ("twitch_channel", "Channel", "Channel name"),
    "youtube": ("youtube_video", "Video ID or URL", "Video ID or live URL"),
    "tiktok": ("tiktok_username", "Username", "@username"),
}
SECRET_FIELDS = {
    "twitch": ("twitch_oauth_token", "OAuth token (optional)"),
    "youtube": ("youtube_api_key", "Data API key"),
}


def plain_label(text: str = "", name: str = "") -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setObjectName(name)
    return label


class SettingsDrawer(QWidget):
    connect_requested = Signal(str)
    disconnect_requested = Signal(str)
    retry_requested = Signal(str)
    save_requested = Signal()

    def __init__(self, prefs: Preferences, secrets: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.targets: dict[str, QLineEdit] = {}
        self.secrets: dict[str, QLineEdit] = {}
        self.status_labels: dict[str, QLabel] = {}
        self.details: dict[str, QLabel] = {}
        self.buttons: dict[str, dict[str, QPushButton]] = {}
        self.available = set(PLATFORMS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 6)
        layout.setSpacing(6)
        layout.addWidget(plain_label("Connections", "settingsTitle"))

        scroller = QScrollArea()
        scroller.setWidgetResizable(True)
        scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("drawerContent")
        cards = QVBoxLayout(content)
        cards.setContentsMargins(0, 0, 4, 0)
        cards.setSpacing(6)
        for platform in PLATFORMS:
            name = PLATFORM_NAME[platform]
            card = QFrame()
            card.setObjectName("platformCard")
            section = QVBoxLayout(card)
            section.setContentsMargins(8, 6, 8, 6)
            section.setSpacing(4)

            heading = QHBoxLayout()
            heading.addWidget(plain_label(name, "section"))
            self.status_labels[platform] = plain_label()
            heading.addWidget(self.status_labels[platform], alignment=Qt.AlignmentFlag.AlignRight)
            section.addLayout(heading)

            field, label, placeholder = TARGET_FIELDS[platform]
            self.targets[platform] = self._add_field(section, field, label, getattr(prefs, field))
            self.targets[platform].setPlaceholderText(placeholder)
            if platform in SECRET_FIELDS:
                field, label = SECRET_FIELDS[platform]
                self.secrets[platform] = self._add_field(
                    section, field, label, secrets.get(platform, ""), password=True,
                )

            actions = QHBoxLayout()
            actions.setSpacing(4)
            self.buttons[platform] = {}
            for label, signal in (
                ("Connect", self.connect_requested),
                ("Disconnect", self.disconnect_requested),
                ("Retry", self.retry_requested),
            ):
                button = QPushButton(label)
                button.setAccessibleName(f"{label} {name}")
                button.clicked.connect(lambda _, p=platform, s=signal: s.emit(p))
                self.buttons[platform][label] = button
                actions.addWidget(button)
            section.addLayout(actions)
            detail = plain_label(name="detail")
            detail.setWordWrap(True)
            self.details[platform] = detail
            section.addWidget(detail)
            self.set_status(ConnectionStatus(platform, "disconnected"))
            cards.addWidget(card)
        cards.addStretch()
        scroller.setWidget(content)
        layout.addWidget(scroller, 1)

        self.feedback = plain_label(name="feedback")
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        save = QPushButton("Save settings")
        save.setObjectName("save")
        save.clicked.connect(self.save_requested.emit)
        layout.addWidget(save)

    @staticmethod
    def _add_field(
        layout: QVBoxLayout, field: str, label: str, value: str, password: bool = False,
    ) -> QLineEdit:
        edit = QLineEdit()
        edit.setObjectName(field)
        edit.setAccessibleName(label)
        if password:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setText(value)
        entry_label = plain_label(label)
        entry_label.setBuddy(edit)
        layout.addWidget(entry_label)
        layout.addWidget(edit)
        return edit

    def set_status(self, status: ConnectionStatus) -> None:
        platform = status.platform
        if platform not in self.status_labels:
            return
        state = status.state
        badge = self.status_labels[platform]
        badge.setText(state)
        badge.setStyleSheet(f"color: {STATUS_COLOR[state]}; font-weight: 600;")
        detail = self.details[platform]
        detail.setText(status.detail)
        detail.setVisible(bool(status.detail))
        buttons = self.buttons[platform]
        available = platform in self.available
        buttons["Connect"].setEnabled(available and state == "disconnected")
        buttons["Disconnect"].setEnabled(available and state in ("connecting", "connected", "error"))
        buttons["Retry"].setEnabled(available and state == "error")

    def set_feedback(self, message: str) -> None:
        self.feedback.setText(message)
        self.feedback.setVisible(bool(message))
