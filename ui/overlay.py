from __future__ import annotations

from collections import deque
from dataclasses import asdict
from datetime import datetime
from html import unescape
from math import ceil
from time import monotonic, time

from PySide6.QtCore import (
    QAbstractListModel, QEvent, QModelIndex, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import QPixmap, QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen, QTextCharFormat, QTextFormat, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLineEdit, QListView, QPushButton, QSlider,
    QSizeGrip, QSizePolicy, QStackedWidget, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from config.store import Preferences, clamp_opacity
from core.models import ChatMessage, ConnectionStatus, SearchQuery, sanitize_hex_color, validate_emote_url
from core.settings_schema import AppSettings, AppearanceSettings, app_settings_from_dict, resolve_theme_colors
from ui.emote_pool import EmoteAssetPool
from ui.settings import SettingsDrawer, plain_label
from ui.theme import ASSET_DIR, PLATFORM_LABEL, PLATFORM_NAME, STATUS_COLOR, build_stylesheet
from ui.win32_tools import restore_window_to_screen, set_always_on_top

EDGE = Qt.Edge
CURSOR = Qt.CursorShape


def _prefix(platform: str) -> str:
    return f"[{PLATFORM_LABEL.get(platform, '?')}]  "


def format_viewer_count(count: int | None) -> str:
    if count is None or isinstance(count, bool) or count < 0:
        return ""
    if count < 1_000:
        return str(count)
    if count < 1_000_000:
        scaled = round(count / 1_000, 1)
        if scaled >= 1_000:
            return f"{scaled / 1_000:.1f}".removesuffix(".0") + "M"
        return f"{scaled:.1f}".removesuffix(".0") + "K"
    return f"{round(count / 1_000_000, 1):.1f}".removesuffix(".0") + "M"


class ChatFeedModel(QAbstractListModel):
    def __init__(self, parent=None, limit=500) -> None:
        super().__init__(parent)
        self.messages: list[ChatMessage] = []
        self.limit = limit

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.messages)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            row = self.messages[index.row()]
            return f"{_prefix(row.platform)}{unescape(row.username)}  {unescape(row.system_text or row.text)}"
        return None

    def replace(self, messages) -> None:
        self.beginResetModel()
        self.messages = list(messages)[-self.limit:]
        self.endResetModel()

    def append(self, messages: list[ChatMessage]) -> int:
        if not messages:
            return 0
        messages = messages[-self.limit:]
        removed = max(0, len(self.messages) + len(messages) - self.limit)
        if removed:
            self.beginRemoveRows(QModelIndex(), 0, removed - 1)
            del self.messages[:removed]
            self.endRemoveRows()
        start = len(self.messages)
        self.beginInsertRows(QModelIndex(), start, start + len(messages) - 1)
        self.messages.extend(messages)
        self.endInsertRows()
        return removed


class ChatDelegate(QStyledItemDelegate):
    def __init__(self, view: QListView, pool: EmoteAssetPool | None = None) -> None:
        super().__init__(view)
        self.view, self.pool = view, pool
        self._layouts = {}
        self._birth = {}
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._advance)
        self.set_appearance(AppearanceSettings())

    def set_appearance(self, appearance: AppearanceSettings) -> None:
        self.appearance = appearance
        self.colors = resolve_theme_colors(appearance)
        self.font = QFont(appearance.font_family)
        self.font.setPixelSize(appearance.font_size)
        self.font.setWeight(QFont.Weight(appearance.font_weight))
        self.line_height = QFontMetricsF(self.font).height() * appearance.line_height
        self._layouts.clear()
        if not appearance.animations_enabled:
            self.pause()
        self.view.doItemsLayout()
        self.view.viewport().update()

    def animate(self, rows) -> None:
        if self.appearance.animations_enabled and self.view.isVisible():
            now = monotonic()
            self._birth.update((id(row), now) for row in rows)
            if not self._timer.isActive():
                self._timer.start()

    def _advance(self):
        now = monotonic()
        self._birth = {key: start for key, start in self._birth.items() if now - start < .19}
        if not self._birth:
            self._timer.stop()
        self.view.viewport().update()

    def pause(self):
        self._timer.stop()
        self._birth.clear()

    def _row_layout(self, width, index):
        layout, height, _ = self._row(index.model().messages[index.row()], width)
        return layout, height

    def _row(self, row, width):
        key = id(row), width
        cached = self._layouts.get(key)
        if cached is not None:
            return cached[0]
        a, c = self.appearance, self.colors
        parts, formats, emotes = [], [], []
        length = 0

        def add(text, tint=None, bold=False, emote=None):
            nonlocal length
            # Decode transit escaping only for the literal QTextLayout sink, before measuring spans.
            text = unescape(text)
            count = len(text.encode("utf-16-le", "surrogatepass")) // 2
            if count and (tint or emote):
                span = QTextLayout.FormatRange()
                span.start, span.length = length, count
                fmt = QTextCharFormat()
                if tint:
                    fmt.setForeground(QColor(tint))
                if bold:
                    fmt.setFontWeight(QFont.Weight.Bold)
                if emote:
                    emotes.append((length, emote))
                    fmt.setProperty(QTextFormat.Property.FontPixelSize, a.emote_size)
                    fmt.setForeground(QColor(0, 0, 0, 0))
                span.format = fmt
                formats.append(span)
            parts.append(text)
            length += count

        event = row.event_type if row.event_type in ("subscription", "raid") else next(
            (flag for flag in ("subscription", "raid") if flag in row.highlights), "")
        if event:
            add(("SUBSCRIPTION" if event == "subscription" else "RAID") + "  |  ",
                getattr(c, f"highlight_{event}"), True)
        if a.show_platform_badges:
            add(_prefix(row.platform), getattr(c, row.platform, c.text_muted) if row.platform in PLATFORM_LABEL else c.text_muted, True)
        if a.show_timestamps:
            try:
                add(datetime.fromtimestamp(row.timestamp).strftime("%H:%M ") + " ", c.text_muted)
            except (OSError, OverflowError, ValueError):
                pass
        if a.show_usernames and row.username:
            tint = sanitize_hex_color(row.color)
            if a.theme_id == "high_contrast" or "username_default" in a.custom_colors or not tint or QColor(tint).lightness() < 130:
                tint = c.username_default
            add(row.username, tint, True)
            if a.show_platform_badges and row.badges:
                add("  " + " · ".join(row.badges[:4]), c.text_muted)
            add("  ")
        if row.system_text or not row.segments:
            add(row.system_text or row.text)
        else:
            for part in row.segments:
                emote = part.emote
                if part.kind == "emote" and emote:
                    if self.pool and self.pool.cache and validate_emote_url(emote.url):
                        add("\u2003", emote=emote)
                    else:
                        add(emote.code or part.text)
                else:
                    add(part.text)
        layout = QTextLayout("".join(parts), self.font)
        layout.setFormats(formats)
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(options)
        layout.setCacheEnabled(True)
        line_width = max(1, width - 2 * a.message_padding - 4 - self._avatar_offset(row))
        layout.beginLayout()
        height = 0
        while (line := layout.createLine()).isValid():
            line.setLineWidth(line_width)
            line.setPosition(QPointF(0, height))
            height += max(line.height(), self.line_height)
        layout.endLayout()
        if self._avatar_offset(row):
            height = max(height, a.emote_size)
        value = layout, ceil(height) + 2 * a.message_padding + a.message_spacing, emotes
        if len(self._layouts) >= 1120:
            self._layouts.pop(next(iter(self._layouts)))
        self._layouts[key] = value, row  # Keep identity stable while cached.
        return value

    def _avatar_offset(self, row):
        return self.appearance.emote_size + 6 if self.appearance.show_avatars and row.username else 0

    def sizeHint(self, option, index) -> QSize:
        width = self.view.viewport().width()
        return QSize(width, self._row_layout(width, index)[1])

    def paint(self, painter, option, index) -> None:
        row = index.model().messages[index.row()]
        a, c = self.appearance, self.colors
        r = QRectF(option.rect).adjusted(1, 0, -2, -a.message_spacing)
        fill = QColor(c.surface)
        fill.setAlphaF(a.background_opacity)
        flag = next((f for f in ("subscription", "raid", "mention", "question", "moderator")
                     if f in row.highlights or f == row.event_type), "")
        accent = QColor(getattr(c, f"highlight_{flag}", c.border))
        banner = flag in ("subscription", "raid")
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if id(row) in self._birth:
            fraction = min(1, (monotonic() - self._birth[id(row)]) / .19)
            painter.setOpacity(.24 + .76 * fraction)
            painter.translate((1 - fraction) * 6, 0)
        radius = a.corner_radius if a.message_style == "bubbles" or banner else 0
        if radius or a.message_style == "bubbles" or banner:
            if a.show_shadows:
                shadow = QColor(c.shadow)
                shadow.setAlphaF(a.background_opacity * .45)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(shadow)
                painter.drawRoundedRect(r.translated(0, min(2, a.message_spacing)), radius, radius)
            if banner:
                fill = QColor(c.surface_alt)
                fill.setAlphaF(a.background_opacity)
            painter.setBrush(fill)
            outline = QColor(c.border)
            outline.setAlphaF(a.background_opacity)
            painter.setPen(QPen(outline, 2 if a.theme_id == "high_contrast" else 1) if a.show_borders else Qt.PenStyle.NoPen)
            painter.drawRoundedRect(r, radius, radius)
        elif a.show_borders:
            line_color = QColor(c.border)
            line_color.setAlphaF(a.background_opacity)
            painter.setPen(QPen(line_color, 2 if a.theme_id == "high_contrast" else 1))
            painter.drawLine(r.bottomLeft(), r.bottomRight())
        if flag:
            painter.fillRect(QRectF(r.x() + 1, r.y() + 3, 3, max(1, r.height() - 6)), accent)
        origin = r.topLeft() + QPointF(a.message_padding + 1, a.message_padding)
        if self._avatar_offset(row):
            circle = QRectF(origin, QSize(a.emote_size, a.emote_size))
            path = QPainterPath()
            path.addEllipse(circle)
            painter.save()
            painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
            avatar = self.pool.pixmap(row.avatar_url, avatar=True) if self.pool else None
            if avatar is not None:
                side = min(avatar.width(), avatar.height())
                source = QRectF((avatar.width() - side) / 2, (avatar.height() - side) / 2, side, side)
                painter.drawPixmap(circle, avatar, source)
            else:
                painter.fillRect(circle, QColor(c.surface_alt))
                painter.setPen(QColor(c.accent_primary))
                painter.setFont(self.font)
                painter.drawText(circle, Qt.AlignmentFlag.AlignCenter, unescape(row.username)[:1].upper())
            painter.restore()
            origin += QPointF(self._avatar_offset(row), 0)
        painter.setPen(QColor(c.message_text))
        layout, _, emotes = self._row(row, option.rect.width())
        layout.draw(painter, origin)
        for position, emote in emotes:
            line = layout.lineForTextPosition(position)
            x, _ = line.cursorToX(position)
            end_x, _ = line.cursorToX(position + 1)
            box = QRectF(origin.x() + min(x, end_x), origin.y() + line.y(), a.emote_size, a.emote_size)
            frame = self.pool.pixmap(emote.url, animated=emote.animated)
            if frame is not None:
                size = frame.size().scaled(QSize(a.emote_size, a.emote_size), Qt.AspectRatioMode.KeepAspectRatio)
                dest = QRectF(QPointF(), size)
                dest.moveCenter(box.center())
                painter.drawPixmap(dest, frame, QRectF(frame.rect()))
            else:
                painter.setFont(self.font)
                painter.drawText(box, Qt.AlignmentFlag.AlignCenter, "☺")
        painter.restore()


def build_feed(parent, pool=None):
    feed = QListView(parent)
    feed.setAccessibleName("Read-only chat")
    feed.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    feed.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    feed.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    feed.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    feed.setResizeMode(QListView.ResizeMode.Adjust)
    model = ChatFeedModel(feed)
    delegate = ChatDelegate(feed, pool)
    feed.setModel(model)
    feed.setItemDelegate(delegate)
    if pool is not None:
        pool.asset_updated.connect(feed.viewport().update)
    return feed, model, delegate


class OverlayWindow(QWidget):
    closing = Signal()
    shown = Signal()
    pin_changed = Signal(bool)
    click_through_requested = Signal(bool)

    def __init__(
        self, prefs: AppSettings | Preferences | None = None, secrets: dict[str, str] | None = None,
        *, pipeline=None, native_tools=False,
    ) -> None:
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.settings = app_settings_from_dict(asdict(prefs)) if isinstance(prefs, Preferences) else prefs or AppSettings()
        self.pipeline = pipeline
        self._native_handle = 0
        self._gesture = None
        self._unread = 0
        self._updating_scroll = False
        self._history = deque(maxlen=1000)
        self._statuses = {}
        self._filter_active = False
        self.setWindowTitle("NullChat")
        self.setMinimumSize(334, 220)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(5, 5, 5, 5)
        self.shadow = QFrame(objectName="shadow")
        outer.addWidget(self.shadow)
        shadow_layout = QVBoxLayout(self.shadow)
        shadow_layout.setContentsMargins(0, 0, 1, 2)
        shell = QFrame(objectName="shell")
        shell.setCursor(CURSOR.ArrowCursor)
        shadow_layout.addWidget(shell)
        body = QVBoxLayout(shell)
        body.setContentsMargins(5, 5, 5, 5)
        body.setSpacing(5)

        self.header = QFrame(objectName="header")
        self.header.installEventFilter(self)
        self.toolbar = toolbar = QHBoxLayout(self.header)
        toolbar.setContentsMargins(5, 4, 3, 4)
        toolbar.setSpacing(3)
        self.emblem = plain_label()
        self.emblem.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.emblem.setPixmap(QPixmap(f"{ASSET_DIR}/norb.png").scaledToWidth(24, Qt.TransformationMode.SmoothTransformation))
        toolbar.addWidget(self.emblem)
        self.brand = brand = plain_label("NullChat", "brand")
        brand.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)
        brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        toolbar.addWidget(brand)
        self.metrics = QFrame(objectName="metrics")
        stats = QHBoxLayout(self.metrics)
        stats.setContentsMargins(6, 0, 6, 0)
        stats.setSpacing(10)
        self.uptime = plain_label("", "uptime")
        self.uptime.setToolTip("Time live on Twitch")
        stats.addWidget(self.uptime)
        stats.addStretch()
        self.clock = QTimer(self)
        self.clock.setInterval(1000)
        self.clock.timeout.connect(self._refresh_clock)
        self.status_dots = {}
        for platform, tag in PLATFORM_LABEL.items():
            dot = self.status_dots[platform] = plain_label(f"●{tag}")
            dot.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
            dot.installEventFilter(self)
            stats.addWidget(dot)
        toolbar.addStretch(1)

        self.pin_button = self._button("Pin", "Pin on Top", 30)
        self.pin_button.setCheckable(True)
        self.pin_button.toggled.connect(self.set_pinned)
        toolbar.addWidget(self.pin_button)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setAccessibleName("Window opacity")
        self.opacity_slider.setFixedWidth(36)
        self.opacity_slider.setRange(25, 100)
        self.opacity_slider.valueChanged.connect(lambda value: self.set_opacity(value / 100))
        toolbar.addWidget(self.opacity_slider)

        self.lock_button = self._button("◇", "Enable click-through", 22)
        self.lock_button.setCheckable(True)
        self.lock_button.toggled.connect(self.click_through_requested)
        toolbar.addWidget(self.lock_button)
        self.sidebar_button = self._button("☰", "Search, filters and navigation", 22)
        self.sidebar_button.setCheckable(True)
        toolbar.addWidget(self.sidebar_button)
        self.settings_button = self._button("⚙", "Settings", 22)
        self.settings_button.setCheckable(True)
        toolbar.addWidget(self.settings_button)
        self.minimize = self._button("–", "Minimize", 22)
        self.minimize.clicked.connect(self.showMinimized)
        toolbar.addWidget(self.minimize)
        close = self._button("×", "Close", 22)
        close.setObjectName("close")
        close.clicked.connect(self.close)
        toolbar.addWidget(close)
        body.addWidget(self.header)
        body.addWidget(self.metrics)

        self.sidebar = QFrame(objectName="sidebar")
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(6, 4, 6, 4)
        self.nav_buttons = {}
        for labels in ((("Chat", -1), ("Connections", 0), ("Appearance", 1)),
                       (("Emotes && Filters", 2), ("Streamer Tools", 3), ("Presets", 4))):
            navigation = QHBoxLayout()
            navigation.setSpacing(3)
            for label, page in labels:
                button = self.nav_buttons[page] = QPushButton(label)
                button.clicked.connect(lambda _, i=page: self.open_page(i))
                navigation.addWidget(button)
            sidebar_layout.addLayout(navigation)
        tools = QHBoxLayout()
        tools.setSpacing(3)
        self.search = QLineEdit(placeholderText="Search recent chat")
        self.search.setAccessibleName("Search recent chat")
        self.search.setMinimumWidth(0)
        self.search.setMaxLength(200)
        tools.addWidget(self.search, 1)
        self.platform_pills = {}
        for platform, tag in PLATFORM_LABEL.items():
            button = self.platform_pills[platform] = QPushButton(tag)
            button.setAccessibleName(f"Show {PLATFORM_NAME[platform]} messages")
            button.setCheckable(True)
            button.setChecked(True)
            button.clicked.connect(self._apply_filter)
            tools.addWidget(button)
        sidebar_layout.addLayout(tools)
        body.addWidget(self.sidebar)
        self.sidebar_button.toggled.connect(self._toggle_sidebar)

        self.pages = QStackedWidget()
        feed_page = QWidget()
        feed_layout = QVBoxLayout(feed_page)
        feed_layout.setContentsMargins(3, 1, 3, 3)
        self.pool = EmoteAssetPool(pipeline.emote_cache if pipeline is not None else None, self)
        self.feed, self.model, self.delegate = build_feed(feed_page, self.pool)
        self.empty = plain_label("Waiting for live chat…\nOpen Settings to connect a platform.", "empty")
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        feed_layout.addWidget(self.empty, 1)
        feed_layout.addWidget(self.feed, 1)
        self.feed.hide()
        self.jump_button = QPushButton("Jump to newest", self.feed.viewport(), objectName="primary")
        self.jump_button.clicked.connect(self.jump_to_newest)
        self.jump_button.hide()
        self.feed.viewport().installEventFilter(self)
        self.feed.verticalScrollBar().valueChanged.connect(self._scroll_changed)
        self.pages.addWidget(feed_page)
        self.drawer = SettingsDrawer(self.settings, secrets or {})
        self.pages.addWidget(self.drawer)
        self.settings_button.toggled.connect(self._toggle_settings)
        body.addWidget(self.pages, 1)
        self.resize_grip = QSizeGrip(shell)
        self.resize_grip.setAccessibleName("Resize window")
        self.resize_grip.setToolTip("Drag to resize")
        body.addWidget(self.resize_grip, 0, Qt.AlignmentFlag.AlignRight)
        self._search_timer = QTimer(self)
        self._search_timer.setInterval(120)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._apply_filter)
        self.search.textChanged.connect(lambda: self._search_timer.start())
        self._countdown = QTimer(self)
        self._countdown.setInterval(500)
        self._countdown.timeout.connect(self._update_statuses)

        restore_window_to_screen(self, self.settings)
        self.apply_appearance()
        if native_tools:
            with QSignalBlocker(self.pin_button):
                self.pin_button.setChecked(self.settings.streamer.always_on_top)
        else:
            self.set_pinned(self.settings.streamer.always_on_top)
        for platform in self.status_dots:
            self.set_status(ConnectionStatus(platform, "disconnected"))

    @staticmethod
    def _button(text: str, label: str, width: int) -> QPushButton:
        button = QPushButton(text)
        button.setFixedSize(width, 24)
        button.setAccessibleName(label)
        button.setToolTip(label)
        return button

    def _toggle_sidebar(self, opened):
        self.settings.appearance.show_sidebar = opened
        self.sidebar.setVisible(opened and not self.settings.appearance.minimal_header)

    def _toggle_settings(self, opened):
        self.pages.setCurrentIndex(int(opened))
        self._sync_asset_playback()

    def open_page(self, index):
        if index >= 0:
            self.drawer.tabs.setCurrentIndex(index)
        self.settings_button.setChecked(index >= 0)

    def apply_appearance(self):
        a = self.settings.appearance
        bottom = self._near_bottom()
        bar = self.feed.verticalScrollBar()
        value = bar.value()
        self.setStyleSheet(build_stylesheet(a))
        self.set_opacity(a.window_opacity, sync_drawer=False)
        self.pool.set_animations_enabled(a.animations_enabled)
        self.delegate.set_appearance(a)
        if a.max_visible_messages != self.model.limit:
            self.model.limit = a.max_visible_messages
            self._apply_filter()
        self.toolbar.setContentsMargins(5, 1 if a.minimal_header else 4, 3, 1 if a.minimal_header else 4)
        self.emblem.setVisible(a.theme_id == "norb")
        for dot in self.status_dots.values():
            dot.setVisible(a.show_header_status)
        self._update_statuses()
        self.opacity_slider.setVisible(a.show_header_opacity and not a.minimal_header)
        for control in (self.minimize, self.lock_button, self.sidebar_button):
            control.setVisible(not a.minimal_header)
        with QSignalBlocker(self.sidebar_button):
            self.sidebar_button.setChecked(a.show_sidebar)
        self.sidebar.setVisible(a.show_sidebar and not a.minimal_header)
        if bottom:
            self.feed.scrollToBottom()
        else:
            bar.setValue(value)

    def save_geometry(self, prefs: AppSettings) -> None:
        geometry = self.normalGeometry() if self.isMinimized() else self.geometry()
        if geometry.isValid():
            prefs.window_x, prefs.window_y, prefs.window_width, prefs.window_height = geometry.getRect()
        screen = self.screen()
        if screen is not None and not self.isMinimized():
            prefs.screen_name, prefs.dpi_scale = screen.name(), screen.devicePixelRatio()

    def set_opacity(self, value: float, *, sync_drawer=True) -> None:
        actual = clamp_opacity(value)
        self.settings.appearance.window_opacity = actual
        self.setWindowOpacity(actual)
        with QSignalBlocker(self.opacity_slider):
            self.opacity_slider.setValue(round(100 * actual))
        self.opacity_slider.setToolTip(f"Window opacity: {self.opacity_slider.value()}%")
        if sync_drawer:
            self.drawer.sync_appearance()

    def use_native_handle(self, hwnd):
        self._native_handle = hwnd

    def set_pinned(self, pinned: bool) -> None:
        if self._native_handle:
            ok, detail = set_always_on_top(self._native_handle, pinned)
            self.drawer.stream_status["always_on_top"].setText(detail)
            if not ok:
                pinned = self.settings.streamer.always_on_top
        else:
            flag = Qt.WindowType.WindowStaysOnTopHint
            if bool(self.windowFlags() & flag) != pinned:
                bar = self.feed.verticalScrollBar()
                value, at_bottom = bar.value(), self._near_bottom()
                visible, geometry = self.isVisible(), self.geometry()
                self.setWindowFlag(flag, pinned)
                self.setGeometry(geometry)
                if visible:
                    self.show()
                    self.feed.doItemsLayout()
                    if at_bottom:
                        self.feed.scrollToBottom()
                    else:
                        bar.setValue(value)
        self.settings.streamer.always_on_top = pinned
        with QSignalBlocker(self.pin_button):
            self.pin_button.setChecked(pinned)
        self.pin_changed.emit(pinned)

    def set_lock_indicator(self, locked):
        with QSignalBlocker(self.lock_button):
            self.lock_button.setChecked(locked)
        self.lock_button.setText("◆" if locked else "◇")
        text = (f"Click-through active · unlock with {self.settings.streamer.click_through_hotkey} or the system tray"
                if locked else "Enable click-through")
        self.lock_button.setToolTip(text)
        self.lock_button.setAccessibleName(text)

    def _near_bottom(self) -> bool:
        bar = self.feed.verticalScrollBar()
        return bar.maximum() - bar.value() <= 8

    def _place_jump(self):
        self.jump_button.adjustSize()
        viewport = self.feed.viewport()
        self.jump_button.move(max(0, (viewport.width() - self.jump_button.width()) // 2),
                              max(0, viewport.height() - self.jump_button.height() - 8))

    def _scroll_changed(self):
        if not self._updating_scroll and self._near_bottom():
            self._unread = 0
            self.jump_button.hide()

    def jump_to_newest(self):
        self.feed.scrollToBottom()
        self._unread = 0
        self.jump_button.hide()

    def _matches(self, row):
        if row.platform not in self.platform_pills or not self.platform_pills[row.platform].isChecked():
            return False
        query = self.search.text().strip().casefold()
        return not query or any(query in text.casefold() or query in unescape(text).casefold()
                                for text in (row.username, row.text, row.system_text, row.channel))

    def _apply_filter(self):
        search = self.search.text().strip()
        platforms = {p for p, pill in self.platform_pills.items() if pill.isChecked()}
        self._filter_active = bool(search or len(platforms) != len(self.platform_pills))
        if self.pipeline is not None and search and platforms:
            rows = self.pipeline.search_recent(SearchQuery(text=search, platforms=platforms, limit=self.model.limit))
        else:
            rows = [row for row in self._history if self._matches(row)]
        self.model.replace(rows)
        self._feed_visibility()
        self.jump_to_newest()

    def _feed_visibility(self):
        show = bool(self.model.messages)
        if self._filter_active:
            self.empty.setText("No matching messages.")
        elif self.empty.text() == "No matching messages.":
            self.empty.setText("Waiting for live chat…\nOpen Settings to connect a platform.")
        self.empty.setVisible(not show)
        self.feed.setVisible(show)

    def append_messages(self, messages: list[ChatMessage]) -> None:
        if not messages:
            return
        self._history.extend(messages)
        seen = [row for row in messages if self._matches(row)] if self._filter_active else messages
        if not seen:
            return
        at_bottom = self._near_bottom()
        anchor = self.feed.indexAt(QPoint(1, 0))
        anchor_row = anchor.row()
        offset = -self.feed.visualRect(anchor).top() if anchor.isValid() else 0
        self._updating_scroll = True
        try:
            removed = self.model.append(seen)
            self._feed_visibility()
            self.feed.doItemsLayout()
            if at_bottom:
                self.jump_to_newest()
                self.delegate.animate(seen[-20:])
            else:
                if removed and anchor_row >= 0:
                    if anchor_row < removed:
                        self.feed.scrollToTop()
                    else:
                        self.feed.scrollTo(self.model.index(anchor_row - removed), QAbstractItemView.ScrollHint.PositionAtTop)
                        bar = self.feed.verticalScrollBar()
                        bar.setValue(bar.value() + offset)
                self._unread += len(seen)
                self.jump_button.setText(f"Jump to newest ({self._unread})")
                self._place_jump()
                self.jump_button.show()
        finally:
            self._updating_scroll = False

    def set_status(self, status: ConnectionStatus) -> None:
        if status.platform not in self.status_dots:
            return
        self._statuses[status.platform] = status, monotonic()
        self._update_statuses()

    def _status_dot_text(self, status: ConnectionStatus, compact: bool) -> str:
        count = format_viewer_count(status.viewer_count) if status.state == "connected" else ""
        if compact and self.settings.appearance.theme_id != "norb":
            return f"●{count}" if count else "●"
        base = f"●{PLATFORM_LABEL[status.platform]}"
        return f"{base} {count}" if count else base

    def _refresh_clock(self):
        entry = self._statuses.get("twitch")
        status, received = entry if entry else (None, 0)
        # Allow two missed 30-second polls, then drop stale live information.
        live = bool(status and status.state == "connected" and status.stream_started_at
                    and monotonic() - received < 90)
        self.metrics.setVisible(live or self.settings.appearance.show_header_status)
        self.uptime.setVisible(live)
        if live:
            elapsed = max(0, int(time() - status.stream_started_at))
            hours, rest = divmod(elapsed, 3600)
            self.uptime.setText(f"LIVE {hours:02}:{rest // 60:02}:{rest % 60:02}")
        else:
            self.uptime.clear()
        if live and self.isVisible() and not self.isMinimized():
            if not self.clock.isActive():
                self.clock.start()
        else:
            self.clock.stop()

    def _update_statuses(self):
        self._refresh_clock()
        now = monotonic()
        ticking = False
        colors = resolve_theme_colors(self.settings.appearance)
        compact = self.width() < 380
        for status, started in self._statuses.values():
            retry = max(0, ceil(status.retry_in_seconds - (now - started)))
            ticking |= retry > 0
            dot = self.status_dots[status.platform]
            color = STATUS_COLOR[status.state]
            if self.settings.appearance.theme_id == "norb" and status.state == "connected":
                color = getattr(colors, status.platform)
            dot.setText(self._status_dot_text(status, compact))
            dot.setStyleSheet(f"color: {color}; font-size: 10px; font-weight: 700;")
            description = f"{PLATFORM_NAME[status.platform]}: {status.state}"
            if status.state == "connected" and status.viewer_count is not None:
                description += f" · {status.viewer_count:,} viewers"
            dot.setAccessibleName(description)
            # Only controlled tokens enter Qt's auto-formatted tooltip.
            detail = description
            if status.rate_limited:
                detail += " · Rate limited"
            if retry:
                detail += f" · Retrying in {retry}s"
            dot.setToolTip(detail)
            self.drawer.set_status(status, retry)
        if ticking and self.isVisible() and not self.isMinimized():
            if not self._countdown.isActive():
                self._countdown.start()
        else:
            self._countdown.stop()

    def _sync_asset_playback(self):
        if self.isVisible() and not self.isMinimized() and self.pages.currentIndex() == 0:
            self.pool.resume_all()
        else:
            self.pool.pause_all()
            self.delegate.pause()

    def resizeEvent(self, event):
        compact = event.size().width() < 380
        self.brand.setVisible(not compact)
        self.toolbar.setSpacing(2 if compact else 3)
        for platform, dot in self.status_dots.items():
            entry = self._statuses.get(platform)
            status = entry[0] if entry else ConnectionStatus(platform, "disconnected")
            dot.setText(self._status_dot_text(status, compact))
        self.opacity_slider.setFixedWidth(24 if compact else 36)
        super().resizeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.shown.emit()
        self._sync_asset_playback()
        self._update_statuses()

    def hideEvent(self, event):
        self.pool.pause_all()
        self.delegate.pause()
        self._countdown.stop()
        self.clock.stop()
        super().hideEvent(event)

    def changeEvent(self, event):
        if self.settings.streamer.click_through and (
            event.type() == QEvent.Type.ActivationChange and self.isActiveWindow()
            or event.type() == QEvent.Type.WindowStateChange and self.isMinimized()
        ):
            self.click_through_requested.emit(False)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_asset_playback()
            self._update_statuses()
        super().changeEvent(event)

    def _edges(self, point: QPoint) -> Qt.Edge:
        x, y = point.x(), point.y()
        left, right = x < 5, x >= self.width() - 5
        top, bottom = y < 5, y >= self.height() - 5
        edges = EDGE(0)
        if left or (top or bottom) and x < 13:
            edges |= EDGE.LeftEdge
        elif right or (top or bottom) and x >= self.width() - 13:
            edges |= EDGE.RightEdge
        if top or (left or right) and y < 13:
            edges |= EDGE.TopEdge
        elif bottom or (left or right) and y >= self.height() - 13:
            edges |= EDGE.BottomEdge
        return edges

    def _move_gesture(self, event) -> None:
        edges, start, original = self._gesture
        delta = event.globalPosition().toPoint() - start
        geometry = QRect(original)
        if not edges:
            self.move(geometry.topLeft() + delta)
            return
        if edges & EDGE.LeftEdge:
            geometry.setLeft(min(geometry.left() + delta.x(), geometry.right() - self.minimumWidth() + 1))
        if edges & EDGE.RightEdge:
            geometry.setWidth(max(geometry.width() + delta.x(), self.minimumWidth()))
        if edges & EDGE.TopEdge:
            geometry.setTop(min(geometry.top() + delta.y(), geometry.bottom() - self.minimumHeight() + 1))
        if edges & EDGE.BottomEdge:
            geometry.setHeight(max(geometry.height() + delta.y(), self.minimumHeight()))
        self.setGeometry(geometry)

    def mousePressEvent(self, event) -> None:
        edges = self._edges(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and edges:
            if not self.windowHandle().startSystemResize(edges):
                self._gesture = edges, event.globalPosition().toPoint(), self.geometry()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._gesture:
            self._move_gesture(event)
            return
        edges = self._edges(event.position().toPoint())
        self.setCursor({
            EDGE.LeftEdge | EDGE.TopEdge: CURSOR.SizeFDiagCursor,
            EDGE.RightEdge | EDGE.BottomEdge: CURSOR.SizeFDiagCursor,
            EDGE.LeftEdge | EDGE.BottomEdge: CURSOR.SizeBDiagCursor,
            EDGE.RightEdge | EDGE.TopEdge: CURSOR.SizeBDiagCursor,
            EDGE.LeftEdge: CURSOR.SizeHorCursor, EDGE.RightEdge: CURSOR.SizeHorCursor,
            EDGE.TopEdge: CURSOR.SizeVerCursor, EDGE.BottomEdge: CURSOR.SizeVerCursor,
        }.get(edges, CURSOR.ArrowCursor))

    def mouseReleaseEvent(self, event) -> None:
        self._gesture = None
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:
        self._search_timer.stop()
        self._countdown.stop()
        self.delegate.pause()
        self.pool.shutdown()
        self.closing.emit()
        super().closeEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if hasattr(self, 'feed') and watched is self.feed.viewport() and event.type() == QEvent.Type.Resize:
            if hasattr(self, 'jump_button'):
                self._place_jump()
        if watched is self.header or watched in self.status_dots.values():
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                if not self.windowHandle().startSystemMove():
                    self._gesture = EDGE(0), event.globalPosition().toPoint(), self.geometry()
                return True
            if event.type() == QEvent.Type.MouseMove and self._gesture:
                self._move_gesture(event)
                return True
            if event.type() == QEvent.Type.MouseButtonRelease and self._gesture:
                self._gesture = None
                return True
        return super().eventFilter(watched, event)
