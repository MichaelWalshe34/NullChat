from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFileDialog, QFontComboBox, QFrame,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QSlider, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from core.models import EMOTE_PROVIDERS, PLATFORMS, ConnectionStatus, sanitize_hex_color
from core.settings_schema import (
    BUILTIN_THEMES, DENSITY_PRESETS, FORBIDDEN_SECRET_KEYS, MAX_PRESET_BYTES, THEME_COLOR_FIELDS,
    AppearanceSettings, PresetValidationError, appearance_from_dict, appearance_to_dict,
    default_app_settings, export_preset_json, import_preset_json, reset_appearance_field, resolve_theme_colors,
)
from ui.preview import AppearancePreview
from ui.theme import PLATFORM_NAME, STATUS_COLOR

TARGET_FIELDS = {
    "twitch": ("twitch_channel", "Channel", "Channel name"),
    "youtube": ("youtube_video", "Channel, URL, or Video ID", "@handle, live URL, or video ID"),
    "tiktok": ("tiktok_username", "Username", "@username"),
}
SECRET_FIELDS = {
    "twitch": ("twitch_oauth_token", "OAuth token (optional)"),
}
PROVIDER_NAMES = {"twitch": "Twitch native", "7tv": "7TV", "bttv": "BetterTTV", "ffz": "FrankerFaceZ"}
TAB_NAMES = ("Connections", "Appearance", "Emotes & Filters", "Streamer Tools", "Presets")


def plain_label(text: str = "", name: str = "") -> QLabel:
    label = QLabel(objectName=name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    return label


def status_detail(status: ConnectionStatus, retry: int) -> str:
    parts = [status.detail] if status.detail else []
    if status.state == "connected" and status.viewer_count is not None:
        parts.append(f"{status.viewer_count:,} viewers")
    if status.rate_limited:
        parts.append("Rate limited")
    if retry > 0:
        parts.append(f"Retrying in {retry}s")
    return " · ".join(parts)


def _button(text, action, layout):
    button = QPushButton(text)
    button.clicked.connect(action)
    layout.addWidget(button)
    return button


def _choice(options):
    control = QComboBox()
    control.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    for key, label in options:
        control.addItem(label, key)
    return control


def _number(low, high, step=1):
    control = QDoubleSpinBox() if isinstance(step, float) else QSpinBox()
    control.setRange(low, high)
    control.setSingleStep(step)
    return control


def _slider(low, high):
    control = QSlider(Qt.Orientation.Horizontal)
    control.setRange(low, high)
    return control


class SettingsDrawer(QWidget):
    connect_requested = Signal(str)
    disconnect_requested = Signal(str)
    retry_requested = Signal(str)
    save_requested = Signal()
    appearance_changed = Signal()
    filters_changed = Signal()
    streamer_requested = Signal(str, object)
    hotkeys_requested = Signal(str, str)
    restore_requested = Signal()

    def __init__(self, settings, secrets: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.targets: dict[str, QLineEdit] = {}
        self.secrets: dict[str, QLineEdit] = {}
        self.status_labels: dict[str, QLabel] = {}
        self.details: dict[str, QLabel] = {}
        self.buttons: dict[str, dict[str, QPushButton]] = {}
        self.available = set(PLATFORMS)
        self.appearance_controls = {}
        self.color_controls = {}
        self.filter_controls = {}
        self.provider_labels = {}
        self.stream_controls = {}
        self.stream_status = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 4)
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideRight)
        layout.addWidget(self.tabs, 1)
        for title, short, build in zip(TAB_NAMES, ("Connect", "Style", "Filters", "Tools", "Presets"),
                                       (lambda box: self._connections(box, secrets), self._build_appearance,
                                        self._filters, self._streamer, self._presets)):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            content = QWidget(objectName="drawerContent")
            inner = QVBoxLayout(content)
            inner.setContentsMargins(5, 5, 5, 6)
            inner.setSpacing(6)
            inner.addWidget(plain_label(title.upper(), "section"))
            build(inner)
            inner.addStretch()
            scroll.setWidget(content)
            tab = self.tabs.addTab(scroll, short)
            self.tabs.setTabToolTip(tab, title)
            self.tabs.tabBar().setAccessibleTabName(tab, title)
        self.feedback = plain_label(name="feedback")
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        _button("Save settings", self.save_requested.emit, layout).setObjectName("save")
        self.sync_appearance()
        self.sync_filters()
        self.set_provider_status({})
        self.sync_streamer()
        self.sync_presets()

    @staticmethod
    def _add_field(layout, field, label, value, password=False):
        entry = plain_label(label)
        edit = QLineEdit(value, objectName=field)
        edit.setAccessibleName(label)
        edit.setMaxLength(4096 if password else 256)
        entry.setBuddy(edit)
        layout.addWidget(entry)
        if not password:
            layout.addWidget(edit)
            return edit
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        show = QPushButton("Show")
        show.setAccessibleName(f"Show or hide {label}")
        show.setCheckable(True)

        def reveal(visible):
            edit.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
            show.setText("Hide" if visible else "Show")

        show.toggled.connect(reveal)
        row.addWidget(show)
        layout.addLayout(row)
        return edit

    def _connections(self, cards, secrets):
        for platform in PLATFORMS:
            name = PLATFORM_NAME[platform]
            card = QFrame(objectName="platformCard")
            section = QVBoxLayout(card)
            section.setContentsMargins(8, 6, 8, 6)
            section.setSpacing(4)
            heading = QHBoxLayout()
            heading.addWidget(plain_label(name, "section"))
            self.status_labels[platform] = plain_label()
            heading.addWidget(self.status_labels[platform], alignment=Qt.AlignmentFlag.AlignRight)
            section.addLayout(heading)
            field, label, placeholder = TARGET_FIELDS[platform]
            target = self.targets[platform] = self._add_field(section, field, label, getattr(self.settings, field))
            target.setPlaceholderText(placeholder)
            if platform in SECRET_FIELDS:
                field, label = SECRET_FIELDS[platform]
                self.secrets[platform] = self._add_field(section, field, label, secrets.get(platform, ""), True)
            actions = QHBoxLayout()
            self.buttons[platform] = {}
            for label, signal in (("Connect", self.connect_requested), ("Disconnect", self.disconnect_requested),
                                  ("Retry", self.retry_requested)):
                button = _button(label, lambda _, p=platform, s=signal: s.emit(p), actions)
                button.setAccessibleName(f"{label} {name}")
                self.buttons[platform][label] = button
            section.addLayout(actions)
            detail = self.details[platform] = plain_label(name="detail")
            detail.setWordWrap(True)
            section.addWidget(detail)
            self.set_status(ConnectionStatus(platform, "disconnected"), 0)
            cards.addWidget(card)

    @staticmethod
    def _field(layout, label, control, reset=None):
        row = QHBoxLayout()
        entry = plain_label(label)
        entry.setWordWrap(True)
        entry.setMinimumWidth(65)
        entry.setBuddy(control)
        row.addWidget(entry, 2)
        row.addWidget(control, 3)
        control.setAccessibleName(label)
        if reset:
            _button("Reset", reset, row).setAccessibleName(f"Reset {label}")
        layout.addLayout(row)

    def _change_appearance(self, field, value):
        changes = DENSITY_PRESETS[value] if field == "density" else {}
        self.set_appearance(replace(self.settings.appearance, **{field: value, **changes}), sync=bool(changes))

    def _appearance_field(self, layout, field, label, control):
        self.appearance_controls[field] = control
        self._field(layout, label, control, lambda: self.reset_field(field))
        if isinstance(control, QFontComboBox):
            control.currentFontChanged.connect(lambda font: self._change_appearance(field, font.family()))
        elif isinstance(control, QComboBox):
            control.currentIndexChanged.connect(lambda _: self._change_appearance(field, control.currentData()))
        elif isinstance(control, QSlider):
            control.valueChanged.connect(lambda value: self._change_appearance(field, value / 100))
        elif isinstance(control, QCheckBox):
            control.toggled.connect(lambda value: self._change_appearance(field, value))
        else:
            control.valueChanged.connect(lambda value: self._change_appearance(field, value))

    def _build_appearance(self, box):
        self._appearance_field(box, "theme_id", "Theme", _choice((k, t.name) for k, t in BUILTIN_THEMES.items()))
        self._appearance_field(box, "density", "Density", _choice((k, k.title()) for k in DENSITY_PRESETS))
        self._appearance_field(box, "message_style", "Message style", _choice((("bubbles", "Bubbles"), ("lines", "Lines"))))
        box.addWidget(plain_label("LIVE PREVIEW", "section"))
        self.preview = AppearancePreview(self.settings.appearance)
        box.addWidget(self.preview)
        note = plain_label("Window opacity affects the whole overlay; background opacity affects its panels and bubbles.", "muted")
        note.setWordWrap(True)
        box.addWidget(note)
        self._appearance_field(box, "window_opacity", "Window opacity", _slider(25, 100))
        self._appearance_field(box, "background_opacity", "Background opacity", _slider(0, 100))
        family = QFontComboBox()
        family.setEditable(False)
        family.setMinimumContentsLength(8)
        family.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._appearance_field(box, "font_family", "Font family", family)
        for field, label, low, high, step in (
            ("font_size", "Font size", 9, 28, 1), ("font_weight", "Font weight", 300, 800, 100),
            ("line_height", "Line height", 1, 2.2, .05), ("emote_size", "Emote size", 14, 64, 1),
            ("message_padding", "Message padding", 0, 24, 1), ("message_spacing", "Message spacing", 0, 20, 1),
            ("corner_radius", "Corner radius", 0, 24, 1), ("max_visible_messages", "Visible chat limit", 50, 1000, 10),
        ):
            self._appearance_field(box, field, label, _number(low, high, step))
        for field, label in (
            ("show_avatars", "Avatars"), ("show_timestamps", "Timestamps"), ("show_usernames", "Usernames"),
            ("show_platform_badges", "Platform and role badges"), ("show_borders", "Borders"),
            ("show_shadows", "Shadows"), ("animations_enabled", "Animations"), ("minimal_header", "Minimal header"),
            ("show_header_status", "Header status"), ("show_header_opacity", "Header opacity control"),
            ("show_sidebar", "Quick navigation sidebar"),
        ):
            self._appearance_field(box, field, label, QCheckBox("Show" if field.startswith("show_") else "On"))
        box.addWidget(plain_label("CUSTOM THEME COLORS", "section"))
        for field in THEME_COLOR_FIELDS:
            row = QHBoxLayout()
            label = plain_label(field.replace("_", " ").capitalize())
            label.setWordWrap(True)
            row.addWidget(label, 1)
            swatch = _button(" ", lambda _, k=field: self._pick_color(k), row)
            swatch.setFixedWidth(26)
            swatch.setAccessibleName(f"Choose {label.text()} color")
            edit = QLineEdit()
            edit.setMaxLength(7)
            edit.setAccessibleName(f"{label.text()} hex color")
            edit.setFixedWidth(75)
            label.setBuddy(edit)
            edit.textEdited.connect(lambda text, k=field: self._enter_color(k, text))
            edit.editingFinished.connect(self.sync_appearance)
            row.addWidget(edit)
            _button("Reset", lambda _, k=field: self._enter_color(k, "", sync=True), row).setAccessibleName(f"Reset {label.text()} color")
            self.color_controls[field] = edit, swatch
            box.addLayout(row)
        _button("Reset all custom colors", lambda: self.reset_field("custom_colors"), box)
        _button("Restore appearance defaults", lambda: self.set_appearance(AppearanceSettings()), box)

    def _pick_color(self, field):
        theme = resolve_theme_colors(self.settings.appearance)
        color = QColorDialog.getColor(QColor(getattr(theme, field)), self, "Choose theme color")
        if color.isValid():
            self._enter_color(field, color.name(), sync=True)

    def _enter_color(self, field, text, *, sync=False):
        color = sanitize_hex_color(text)
        if text and not color:
            return
        colors = dict(self.settings.appearance.custom_colors)
        if color:
            colors[field] = color
        else:
            colors.pop(field, None)
        self.set_appearance(replace(self.settings.appearance, custom_colors=colors), sync=sync)

    def reset_field(self, field):
        self.set_appearance(reset_appearance_field(self.settings.appearance, field))

    def set_appearance(self, appearance, *, sync=True):
        self.settings.appearance = appearance
        if sync:
            self.sync_appearance()
        else:
            self._sync_colors(update_text=False)
            self.preview.set_appearance(appearance)
        self.appearance_changed.emit()

    def sync_appearance(self):
        a = self.settings.appearance
        for field, control in self.appearance_controls.items():
            value = getattr(a, field)
            with QSignalBlocker(control):
                if isinstance(control, QFontComboBox):
                    from PySide6.QtGui import QFont
                    control.setCurrentFont(QFont(value))
                elif isinstance(control, QComboBox):
                    control.setCurrentIndex(control.findData(value))
                elif isinstance(control, QSlider):
                    control.setValue(round(value * 100))
                elif isinstance(control, QCheckBox):
                    control.setChecked(value)
                else:
                    control.setValue(value)
        self._sync_colors()
        self.preview.set_appearance(a)

    def _sync_colors(self, update_text=True):
        a = self.settings.appearance
        theme = resolve_theme_colors(a)
        for field, (edit, swatch) in self.color_controls.items():
            color = getattr(theme, field)
            if update_text and edit.text() != a.custom_colors.get(field, ""):
                edit.setText(a.custom_colors.get(field, ""))
            edit.setPlaceholderText(color)
            swatch.setStyleSheet(f"background: {color};")

    def _filters(self, box):
        for group, entries in (("enabled_platforms", PLATFORM_NAME), ("emote_providers", PROVIDER_NAMES)):
            box.addWidget(plain_label("PLATFORMS" if group == "enabled_platforms" else "EMOTE PROVIDERS", "section"))
            for key, label in entries.items():
                row = QHBoxLayout()
                control = self.filter_controls[group, key] = QCheckBox(label)
                control.toggled.connect(lambda checked, g=group, k=key: self._filter_change(g, checked, k))
                row.addWidget(control, 1)
                if group == "emote_providers":
                    status = self.provider_labels[key] = plain_label("Unavailable", "muted")
                    status.setWordWrap(True)
                    row.addWidget(status)
                box.addLayout(row)
        for field, label in (("mention_aliases", "Mention aliases"), ("blocked_terms", "Blocked terms")):
            edit = self.filter_controls[field, None] = QLineEdit(placeholderText="Separate with commas")
            edit.setMaxLength(6500)
            self._field(box, label, edit)
            edit.editingFinished.connect(lambda e=edit, k=field: self._filter_change(k, [part.strip() for part in e.text().split(",") if part.strip()]))
        for field, label in (
            ("spam_filter_enabled", "Spam filter"), ("duplicate_filter_enabled", "Duplicate filter"),
            ("highlight_mentions", "Highlight mentions"), ("highlight_questions", "Highlight questions"),
            ("highlight_moderators", "Highlight moderators"), ("highlight_subscriptions", "Highlight subscriptions"),
            ("highlight_raids", "Highlight raids"),
        ):
            control = self.filter_controls[field, None] = QCheckBox(label)
            control.toggled.connect(lambda checked, k=field: self._filter_change(k, checked))
            box.addWidget(control)
        for field, label, low, high, step in (
            ("duplicate_window_seconds", "Duplicate window (s)", 1, 300, 1.0),
            ("spam_max_repeated_chars", "Repeated characters", 3, 100, 1),
            ("spam_max_messages_per_window", "Spam message limit", 2, 50, 1),
            ("spam_window_seconds", "Spam window (s)", 1, 60, 1.0),
        ):
            control = self.filter_controls[field, None] = _number(low, high, step)
            control.valueChanged.connect(lambda value, k=field: self._filter_change(k, value))
            self._field(box, label, control)

    def _filter_change(self, field, value, key=None):
        if key is None:
            setattr(self.settings.filters, field, value)
        else:
            getattr(self.settings.filters, field)[key] = value
            if field == "emote_providers":
                self.provider_labels[key].setText("Waiting for provider" if value else "Disabled")
        self.filters_changed.emit()

    def sync_filters(self):
        for (field, key), control in self.filter_controls.items():
            value = getattr(self.settings.filters, field)
            with QSignalBlocker(control):
                if key is not None or isinstance(control, QCheckBox):
                    control.setChecked(value[key] if key is not None else value)
                elif isinstance(control, QLineEdit):
                    control.setText(", ".join(value))
                else:
                    control.setValue(value)

    def set_provider_status(self, statuses):
        for provider, label in self.provider_labels.items():
            label.setText("Disabled" if not self.settings.filters.emote_providers.get(provider)
                          else statuses.get(provider, "Unavailable"))

    def _streamer(self, box):
        for field, label in (("always_on_top", "Always on top"), ("click_through", "Click-through"),
                             ("capture_excluded", "Exclude overlay from Windows capture")):
            control = self.stream_controls[field] = QCheckBox(label)
            control.toggled.connect(lambda checked, k=field: self.streamer_requested.emit(k, checked))
            box.addWidget(control)
            status = self.stream_status[field] = plain_label(name="muted")
            status.setWordWrap(True)
            box.addWidget(status)
        note = plain_label("Set and apply an unlock shortcut before enabling click-through. You can also right-click the NullChat system tray icon to unlock. Capture exclusion does not protect against every capture method.", "detail")
        note.setWordWrap(True)
        box.addWidget(note)
        for field, label in (("click_through_hotkey", "Click-through unlock"), ("toggle_visibility_hotkey", "Show / hide overlay")):
            control = self.stream_controls[field] = QLineEdit()
            control.setMaxLength(40)
            self._field(box, label, control)
            status = self.stream_status[field] = plain_label(name="muted")
            status.setWordWrap(True)
            box.addWidget(status)
        _button("Apply hotkeys", lambda: self.hotkeys_requested.emit(
            self.stream_controls["click_through_hotkey"].text(), self.stream_controls["toggle_visibility_hotkey"].text()), box)

    def sync_streamer(self, *, hotkeys=True):
        for field, control in self.stream_controls.items():
            with QSignalBlocker(control):
                value = getattr(self.settings.streamer, field)
                if isinstance(control, QCheckBox):
                    control.setChecked(value)
                elif hotkeys:
                    control.setText(value)

    def _presets(self, box):
        self.preset_name = QLineEdit(placeholderText="e.g. Stream night")
        self.preset_name.setMaxLength(64)
        self._field(box, "Preset name", self.preset_name)
        _button("Save current appearance", self._save_preset, box)
        self.preset_picker = QComboBox()
        self.preset_picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._field(box, "Saved preset", self.preset_picker)
        row = QHBoxLayout()
        self.load_preset = _button("Load", self._load_preset, row)
        self.delete_preset = _button("Delete", self._delete_preset, row)
        box.addLayout(row)
        row = QHBoxLayout()
        _button("Import JSON", self._import_preset, row)
        _button("Export JSON", self._export_preset, row)
        box.addLayout(row)
        _button("Restore Defaults", self._restore_defaults, box)

    def sync_presets(self, selected=None):
        names = sorted(self.settings.saved_presets, key=str.casefold)
        current = selected or self.preset_picker.currentText()
        self.preset_picker.clear()
        self.preset_picker.addItems(names)
        if current in names:
            self.preset_picker.setCurrentText(current)
        for button in (self.load_preset, self.delete_preset):
            button.setEnabled(bool(names))

    def _store_preset(self, name, appearance):
        if not name or name.casefold() in FORBIDDEN_SECRET_KEYS:
            self.set_feedback("Enter a non-reserved preset name.")
            return False
        if name not in self.settings.saved_presets and len(self.settings.saved_presets) >= 30:
            self.set_feedback("Delete a saved preset first. The limit is 30.")
            return False
        self.settings.saved_presets[name] = appearance_to_dict(appearance)
        self.sync_presets(name)
        return True

    def _save_preset(self):
        name = self.preset_name.text().strip()
        if self._store_preset(name, self.settings.appearance):
            self.set_feedback("Appearance preset saved. Use Save settings to write it now.")

    def _load_preset(self):
        name = self.preset_picker.currentText()
        if name in self.settings.saved_presets:
            self.set_appearance(appearance_from_dict(self.settings.saved_presets[name]))
            self.set_feedback("Appearance preset applied.")

    def _delete_preset(self):
        self.settings.saved_presets.pop(self.preset_picker.currentText(), None)
        self.sync_presets()
        self.set_feedback("Preset removed.")

    def _import_preset(self):
        name, _ = QFileDialog.getOpenFileName(self, "Import appearance preset", "", "JSON files (*.json)")
        if not name:
            return
        try:
            with Path(name).open("rb") as source:
                raw = source.read(MAX_PRESET_BYTES + 1)
            if len(raw) > MAX_PRESET_BYTES:
                raise PresetValidationError("Preset JSON exceeds the 64 KB size limit.")
            label, appearance = import_preset_json(raw.decode("utf-8-sig"))
        except PresetValidationError:
            # Schema errors can echo attacker-controlled keys; do not print them inline.
            self.set_feedback("Invalid preset: expected a supported appearance schema, safe fields and colors, and at most 64 KB.")
        except (OSError, ValueError, RecursionError, OverflowError):
            self.set_feedback("Could not read a valid UTF-8 preset JSON file.")
        else:
            if self._store_preset(label, appearance):
                self.set_appearance(appearance)
                self.set_feedback("Appearance preset imported and applied.")

    def _export_preset(self):
        name, _ = QFileDialog.getSaveFileName(self, "Export current appearance", "NullChat-preset.json", "JSON files (*.json)")
        if not name:
            return
        try:
            label = self.preset_name.text().strip() or "NullChat Appearance"
            Path(name).write_text(export_preset_json(label, self.settings.appearance), encoding="utf-8")
        except OSError:
            self.set_feedback("Could not write the appearance preset.")
        else:
            self.set_feedback("Current appearance exported.")

    def _restore_defaults(self):
        if QMessageBox.question(self, "Restore defaults?",
                                "Reset connections, appearance, filters, window placement and streamer tools, and remove saved presets? "
                                "Stored credentials will be kept.") != QMessageBox.StandardButton.Yes:
            return
        defaults = default_app_settings()
        for platform, (field, _, _) in TARGET_FIELDS.items():
            self.targets[platform].clear()
            setattr(self.settings, field, getattr(defaults, field))
        self.settings.saved_presets = defaults.saved_presets
        self.settings.filters = defaults.filters
        self.sync_presets()
        self.sync_filters()
        self.set_appearance(defaults.appearance)
        self.restore_requested.emit()
        self.set_feedback("Defaults restored. Stored credentials were kept.")

    def set_status(self, status: ConnectionStatus, retry: int = 0) -> None:
        platform = status.platform
        if platform not in self.status_labels:
            return
        state = status.state
        badge = self.status_labels[platform]
        badge.setText(state)
        badge.setStyleSheet(f"color: {STATUS_COLOR[state]}; font-weight: 600;")
        detail = self.details[platform]
        text = status_detail(status, retry)
        detail.setText(text)
        detail.setVisible(bool(text))
        buttons = self.buttons[platform]
        available = platform in self.available
        buttons["Connect"].setEnabled(available and state == "disconnected")
        buttons["Disconnect"].setEnabled(available and state in ("connecting", "connected", "error"))
        buttons["Retry"].setEnabled(available and (state == "error" or retry > 0))

    def set_feedback(self, message: str) -> None:
        self.feedback.setText(message)
        self.feedback.setVisible(bool(message))
