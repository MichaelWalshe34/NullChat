from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal
from PySide6.QtGui import QGuiApplication

from core.settings_schema import AppSettings, validate_hotkey

MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WDA_EXCLUDEFROMCAPTURE = 0x11
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x80000
WS_EX_TRANSPARENT = 0x20
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 1, 2, 4, 16, 32
_NO_MOVE = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE


def parse_hotkey(hotkey: str) -> tuple[int, int] | None:
    cleaned = validate_hotkey(hotkey, "")
    if not cleaned or any(not part.strip() for part in hotkey.split("+")):
        return None
    *modifiers, key = cleaned.split("+")
    mods = {"Ctrl": 2, "Shift": 4, "Alt": 1, "Meta": 8}
    special = {"Space": 0x20, "Tab": 9, "Esc": 27, "Insert": 45, "Delete": 46,
               "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34}
    vk = ord(key) if len(key) == 1 else 0x6F + int(key[1:]) if key.startswith("F") else special[key]
    return MOD_NOREPEAT | sum(mods[mod] for mod in modifiers), vk


def native_window_supported() -> bool:
    return sys.platform == "win32" and QGuiApplication.platformName() == "windows"


def _user32():
    if not native_window_supported():
        return None
    user = ctypes.WinDLL("user32", use_last_error=True)
    for name, result, args in (
        ("SetWindowPos", wintypes.BOOL, (wintypes.HWND, wintypes.HWND, *([ctypes.c_int] * 4), wintypes.UINT)),
        ("SetWindowDisplayAffinity", wintypes.BOOL, (wintypes.HWND, wintypes.DWORD)),
        ("RegisterHotKey", wintypes.BOOL, (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)),
        ("UnregisterHotKey", wintypes.BOOL, (wintypes.HWND, ctypes.c_int)),
    ):
        proc = getattr(user, name, None)
        if proc is not None:
            proc.restype, proc.argtypes = result, args
    getter = getattr(user, "GetWindowLongPtrW", user.GetWindowLongW)
    setter = getattr(user, "SetWindowLongPtrW", user.SetWindowLongW)
    getter.restype, getter.argtypes = ctypes.c_ssize_t, (wintypes.HWND, ctypes.c_int)
    setter.restype, setter.argtypes = ctypes.c_ssize_t, (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
    user.get_style, user.set_style = getter, setter
    return user


def set_always_on_top(hwnd: int, enabled: bool) -> tuple[bool, str]:
    user = _user32()
    if not user or not hwnd:
        return False, "Native pinning requires a Windows window."
    ok = bool(user.SetWindowPos(hwnd, -1 if enabled else -2, 0, 0, 0, 0, _NO_MOVE))
    return ok, ("Always on top." if enabled else "Unpinned.") if ok else "Windows could not change pinning."


def set_click_through(hwnd: int, enabled: bool) -> tuple[bool, str]:
    user = _user32()
    if not user or not hwnd:
        return False, "Click-through requires a Windows window."
    ctypes.set_last_error(0)
    before = user.get_style(hwnd, GWL_EXSTYLE)
    if not before and ctypes.get_last_error():
        return False, "Windows could not read the window style."
    # Qt's translucent window owns its layered style. Never strip it on unlock.
    style = before | WS_EX_LAYERED | WS_EX_TRANSPARENT if enabled else before & ~WS_EX_TRANSPARENT
    if style != before:
        ctypes.set_last_error(0)
        if not user.set_style(hwnd, GWL_EXSTYLE, style) and ctypes.get_last_error():
            return False, "Windows could not change click-through."
        if not user.SetWindowPos(hwnd, None, 0, 0, 0, 0, _NO_MOVE | SWP_NOZORDER | SWP_FRAMECHANGED):
            user.set_style(hwnd, GWL_EXSTYLE, before)
            return False, "Windows could not refresh click-through."
    return True, "Click-through enabled." if enabled else "Click-through disabled."


def set_capture_excluded(hwnd: int, enabled: bool) -> tuple[bool, str]:
    user = _user32()
    apply = getattr(user, "SetWindowDisplayAffinity", None)
    if not hwnd or apply is None:
        return False, "Capture exclusion is unavailable on this window."
    if enabled and sys.platform == "win32" and sys.getwindowsversion().build < 19041:
        return False, "Capture exclusion requires Windows 10 version 2004 or later."
    if not apply(hwnd, WDA_EXCLUDEFROMCAPTURE if enabled else 0):
        return False, "Windows denied the capture setting; exclusion is not confirmed."
    return True, ("Excluded from Windows capture APIs that honor this setting."
                  if enabled else "Capture exclusion disabled.")


class _HotkeySignals(QObject):
    hotkey_triggered = Signal(str)


class GlobalHotkeyManager(QAbstractNativeEventFilter):
    def __init__(self, app, hwnd: int) -> None:
        super().__init__()
        self._signals = _HotkeySignals()
        self.hotkey_triggered = self._signals.hotkey_triggered
        self.app, self.hwnd = app, hwnd
        self._user = _user32()
        self._registrations: dict[str, tuple[int, tuple[int, int]]] = {}
        if self._user and self.hwnd:
            self.app.installNativeEventFilter(self)

    def register(self, action_id: str, hotkey: str) -> tuple[bool, str]:
        parsed = parse_hotkey(hotkey)
        if parsed is None:
            return False, "Invalid shortcut; use a modifier and a key."
        if not self._user or not self.hwnd:
            return False, "Global shortcuts require a native Windows window."
        previous = self._registrations.get(action_id)
        if previous and previous[1] == parsed:
            return True, f"Registered {hotkey}."
        used = {item[0] for item in self._registrations.values()}
        slot = next(i for i in range(1, len(used) + 2) if i not in used)
        if not self._user.RegisterHotKey(self.hwnd, slot, *parsed):
            return False, "Shortcut unavailable (already in use or reserved)." + (" Previous shortcut retained." if previous else "")
        if previous:
            self._user.UnregisterHotKey(self.hwnd, previous[0])
        self._registrations[action_id] = slot, parsed
        return True, f"Registered {hotkey}."

    def is_registered(self, action_id: str) -> bool:
        return action_id in self._registrations

    def nativeEventFilter(self, event_type, message):
        if bytes(event_type) not in (b"windows_generic_MSG", b"windows_dispatcher_MSG") or message is None:
            return False, 0
        # Shiboken VoidPtr can be false even when its address is nonzero.
        addr = int(message)
        if not addr:
            return False, 0
        info = wintypes.MSG.from_address(addr)
        if info.message == WM_HOTKEY and info.hWnd == self.hwnd:
            for action_id, (slot, _) in self._registrations.items():
                if slot == info.wParam:
                    self.hotkey_triggered.emit(action_id)
                    return True, 0
        return False, 0

    def unregister_all(self) -> None:
        if self._user and self.hwnd:
            for slot, _ in self._registrations.values():
                self._user.UnregisterHotKey(self.hwnd, slot)
            self.app.removeNativeEventFilter(self)
        self._registrations.clear()
        self._user = None


def restore_window_to_screen(window, settings: AppSettings) -> None:
    screens = QGuiApplication.screens()
    screen = next((s for s in screens if settings.screen_name and s.name() == settings.screen_name), None)
    if screen is None:
        screen = QGuiApplication.primaryScreen()
    if screen is None:
        window.resize(settings.window_width, settings.window_height)
        return
    # Qt stores geometry in device-independent pixels; scaling again would double-apply DPI.
    area = screen.availableGeometry()
    width = min(area.width(), max(window.minimumWidth(), settings.window_width))
    height = min(area.height(), max(window.minimumHeight(), settings.window_height))
    x = settings.window_x if settings.window_x is not None else area.right() - width - 14
    y = settings.window_y if settings.window_y is not None else area.top() + 40
    window.setGeometry(max(area.left(), min(x, area.right() - width + 1)),
                       max(area.top(), min(y, area.bottom() - height + 1)), width, height)
