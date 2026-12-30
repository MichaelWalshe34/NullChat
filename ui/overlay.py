from __future__ import annotations

import re
from functools import lru_cache

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QPoint, QRect, QSize, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QTextCharFormat, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QListView, QPushButton, QSlider, QStackedWidget,
    QStyledItemDelegate, QVBoxLayout, QWidget,
)

from config.store import Preferences, clamp_opacity
from core.models import ChatMessage, ConnectionStatus
from ui.settings import SettingsDrawer, plain_label
from ui.theme import PLATFORM_COLOR, PLATFORM_LABEL, PLATFORM_NAME, STATUS_COLOR, STYLESHEET, TEXT

MAX_ROWS = 300
PAD = 6
EDGE = Qt.Edge
CURSOR = Qt.CursorShape


def _prefix(platform: str) -> str:
    return f"[{PLATFORM_LABEL[platform]}]  "


class ChatFeedModel(QAbstractListModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.messages: list[ChatMessage] = []

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.messages)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole):
            row = self.messages[index.row()]
            return f"{_prefix(row.platform)}{row.username}  {row.text}"
        return None

    def append(self, messages: list[ChatMessage]) -> int:
        if not messages:
            return 0
        messages = messages[-MAX_ROWS:]
        removed = max(0, len(self.messages) + len(messages) - MAX_ROWS)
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
    def __init__(self, view: QListView) -> None:
        super().__init__(view)
        self.view = view
        self.font = QFont(view.font())
        self.font.setPixelSize(13)
        self.layout_for = lru_cache(maxsize=MAX_ROWS * 2)(self._layout)

    @staticmethod
    def _span(start: int, length: int, color: str) -> QTextLayout.FormatRange:
        span = QTextLayout.FormatRange()
        span.start, span.length = start, length
        fmt = QTextCharFormat()
        fmt.setFontWeight(QFont.Weight.Bold)
        fmt.setForeground(QColor(color))
        span.format = fmt
        return span

    def _layout(self, width: int, platform: str, username: str, text: str, color: str):
        prefix = _prefix(platform)
        tint = QColor(color) if re.fullmatch(r"#[0-9A-Fa-f]{6}", color) else QColor(TEXT)
        if tint.lightness() < 130:
            tint = tint.lighter(170)
            if tint.lightness() < 130:
                tint = QColor(TEXT)
        # QTextLayout consumes literal text, never HTML or entities. Offsets are UTF-16.
        layout = QTextLayout(f"{prefix}{username}  {text}", self.font)
        layout.setFormats([
            self._span(0, len(prefix), PLATFORM_COLOR[platform]),
            self._span(len(prefix), len(username.encode("utf-16-le", "surrogatepass")) // 2, tint.name()),
        ])
        options = QTextOption()
        options.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(options)
        layout.setCacheEnabled(True)
        layout.beginLayout()
        height = 0
        while (line := layout.createLine()).isValid():
            line.setLineWidth(max(1, width - 2 * PAD))
            line.setPosition(QPoint(0, height))
            height += round(line.height())
        layout.endLayout()
        return layout, height + 2 * PAD

    def _row_layout(self, width, index):
        row = index.model().messages[index.row()]
        return self.layout_for(width, row.platform, row.username, row.text, row.color)

    def sizeHint(self, option, index) -> QSize:
        width = self.view.viewport().width()
        return QSize(width, self._row_layout(width, index)[1])

    def paint(self, painter, option, index) -> None:
        rect = option.rect
        if index.row() % 2 == 0:
            painter.fillRect(rect, QColor(255, 255, 255, 9))
        painter.setPen(QColor(TEXT))
        self._row_layout(rect.width(), index)[0].draw(painter, rect.topLeft() + QPoint(PAD, PAD))


class OverlayWindow(QWidget):
    closing = Signal()

    def __init__(self, prefs: Preferences | None = None, secrets: dict[str, str] | None = None) -> None:
        super().__init__(None, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        prefs = prefs or Preferences()
        self.setWindowTitle("NullChat")
        self.setMinimumSize(334, 220)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setStyleSheet(STYLESHEET)
        self._gesture = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(5, 5, 5, 5)
        shell = QFrame()
        shell.setObjectName("shell")
        shell.setCursor(CURSOR.ArrowCursor)
        outer.addWidget(shell)
        body = QVBoxLayout(shell)
        body.setContentsMargins(5, 5, 5, 5)
        body.setSpacing(5)

        self.header = QFrame()
        self.header.setObjectName("header")
        self.header.installEventFilter(self)
        toolbar = QHBoxLayout(self.header)
        toolbar.setContentsMargins(6, 4, 4, 4)
        toolbar.setSpacing(4)
        brand = plain_label("NullChat", "brand")
        brand.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        toolbar.addWidget(brand)
        toolbar.addSpacing(3)

        self.status_dots = {}
        for platform in ("tiktok", "twitch", "youtube"):
            dot = plain_label(f"•{PLATFORM_LABEL[platform]}")
            dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.status_dots[platform] = dot
            toolbar.addWidget(dot)
        toolbar.addStretch(1)

        self.pin_button = self._button("Pin", "Pin on Top", 30)
        self.pin_button.setCheckable(True)
        self.pin_button.toggled.connect(self.set_pinned)
        toolbar.addWidget(self.pin_button)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setAccessibleName("Window opacity")
        self.opacity_slider.setFixedWidth(47)
        self.opacity_slider.setRange(25, 100)
        self.opacity_slider.valueChanged.connect(lambda value: self.set_opacity(value / 100))
        toolbar.addWidget(self.opacity_slider)

        self.settings_button = self._button("⚙", "Settings", 24)
        self.settings_button.setCheckable(True)
        toolbar.addWidget(self.settings_button)
        minimize = self._button("−", "Minimize", 23)
        minimize.clicked.connect(self.showMinimized)
        toolbar.addWidget(minimize)
        close = self._button("×", "Close", 23)
        close.setObjectName("close")
        close.clicked.connect(self.close)
        toolbar.addWidget(close)
        body.addWidget(self.header)

        self.pages = QStackedWidget()
        feed_page = QWidget()
        feed_page.setAccessibleName("Live chat")
        feed_layout = QVBoxLayout(feed_page)
        feed_layout.setContentsMargins(3, 1, 3, 3)
        self.feed = QListView()
        self.feed.setAccessibleName("Read-only live chat")
        self.feed.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.feed.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.feed.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.feed.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.feed.setResizeMode(QListView.ResizeMode.Adjust)
        self.model = ChatFeedModel(self.feed)
        self.feed.setModel(self.model)
        self.feed.setItemDelegate(ChatDelegate(self.feed))
        self.empty = plain_label("Waiting for live chat…\nOpen Settings to connect a platform.", "empty")
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        feed_layout.addWidget(self.empty, 1)
        feed_layout.addWidget(self.feed, 1)
        self.feed.hide()
        self.pages.addWidget(feed_page)
        self.drawer = SettingsDrawer(prefs, secrets or {})
        self.pages.addWidget(self.drawer)
        self.settings_button.toggled.connect(lambda opened: self.pages.setCurrentIndex(int(opened)))
        body.addWidget(self.pages, 1)

        self.restore_geometry(prefs)
        self.set_pinned(prefs.pinned)
        self.set_opacity(prefs.opacity)
        for platform in self.status_dots:
            self.set_status(ConnectionStatus(platform, "disconnected"))

    @staticmethod
    def _button(text: str, label: str, width: int) -> QPushButton:
        button = QPushButton(text)
        button.setFixedSize(width, 24)
        button.setAccessibleName(label)
        button.setToolTip(label)
        return button

    def restore_geometry(self, prefs: Preferences) -> None:
        x, y = prefs.window_x, prefs.window_y
        screen = QGuiApplication.primaryScreen()
        if x is not None and y is not None:
            for candidate in QGuiApplication.screens():
                area = candidate.availableGeometry()
                if area.left() <= x <= area.right() and area.top() <= y <= area.bottom():
                    screen = candidate
                    break
        area = screen.availableGeometry()
        self.resize(
            max(self.minimumWidth(), min(prefs.window_width, area.width())),
            max(self.minimumHeight(), min(prefs.window_height, area.height())),
        )
        self.move(
            max(area.left(), min(x if x is not None else area.right() - self.width() - 14,
                                 area.right() - self.width() + 1)),
            max(area.top(), min(y if y is not None else area.top() + 40,
                                area.bottom() - self.height() + 1)),
        )

    def save_geometry(self, prefs: Preferences) -> None:
        geometry = self.normalGeometry() if self.isMinimized() else self.geometry()
        if geometry.isValid():
            prefs.window_x, prefs.window_y, prefs.window_width, prefs.window_height = geometry.getRect()
        prefs.pinned = self.pin_button.isChecked()
        prefs.opacity = self._opacity

    def set_opacity(self, value: float) -> None:
        self._opacity = clamp_opacity(value)
        self.setWindowOpacity(self._opacity)
        with QSignalBlocker(self.opacity_slider):
            self.opacity_slider.setValue(round(100 * self._opacity))
        self.opacity_slider.setToolTip(f"Opacity: {self.opacity_slider.value()}%")

    def set_pinned(self, pinned: bool) -> None:
        with QSignalBlocker(self.pin_button):
            self.pin_button.setChecked(pinned)
        flag = Qt.WindowType.WindowStaysOnTopHint
        if bool(self.windowFlags() & flag) == pinned:
            return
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

    def _near_bottom(self) -> bool:
        bar = self.feed.verticalScrollBar()
        return bar.maximum() - bar.value() <= 8

    def append_messages(self, messages: list[ChatMessage]) -> None:
        if not messages:
            return
        at_bottom = self._near_bottom()
        anchor = self.feed.indexAt(QPoint(1, 0))
        anchor_row = anchor.row()
        offset = -self.feed.visualRect(anchor).top() if anchor.isValid() else 0
        removed = self.model.append(messages)
        if not self.empty.isHidden():
            self.empty.hide()
            self.feed.show()
        self.feed.doItemsLayout()
        if at_bottom:
            self.feed.scrollToBottom()
        elif removed and anchor_row >= 0:
            if anchor_row < removed:
                self.feed.scrollToTop()
            else:
                self.feed.scrollTo(self.model.index(anchor_row - removed), QAbstractItemView.ScrollHint.PositionAtTop)
                bar = self.feed.verticalScrollBar()
                bar.setValue(bar.value() + offset)

    def set_status(self, status: ConnectionStatus) -> None:
        if status.platform not in self.status_dots:
            return
        dot = self.status_dots[status.platform]
        color = STATUS_COLOR[status.state]
        dot.setStyleSheet(f"color: {color}; font-size: 10px; font-weight: 700;")
        description = f"{PLATFORM_NAME[status.platform]}: {status.state}"
        dot.setAccessibleName(description)
        dot.setToolTip(description)
        self.drawer.set_status(status)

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
        self.closing.emit()
        super().closeEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.header:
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
