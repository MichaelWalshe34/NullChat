CANVAS = "#1A1D21"
SURFACE = "#23272E"
MINT = "#7FFFD4"
LILAC = "#C8A2FF"
TEXT = "#F1F5F9"
MUTED = "#A7B2C3"
BORDER = "#3C424E"

PLATFORM_LABEL = {"twitch": "TW", "youtube": "YT", "tiktok": "TT"}
PLATFORM_NAME = {"twitch": "Twitch", "youtube": "YouTube", "tiktok": "TikTok"}
PLATFORM_COLOR = {"twitch": LILAC, "youtube": "#FF9DA8", "tiktok": MINT}
STATUS_COLOR = {
    "disconnected": MUTED, "connecting": "#F2C879",
    "connected": "#6EE7B7", "error": "#FF909F",
}

STYLESHEET = f"""
QWidget {{ color: {TEXT}; font-size: 12px; }}
QFrame#shell {{ background: rgba(26,29,33,250); border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame#header, QFrame#platformCard {{ background: {SURFACE}; border-radius: 5px; }}
QLabel#brand {{ font-weight: 700; color: {MINT}; font-size: 13px; }}
QLabel#section {{ color: {MUTED}; font-weight: 700; font-size: 10px; }}
QLabel#settingsTitle {{ color: #D8B4FE; font-size: 17px; font-weight: 700; }}
QLabel#empty {{ color: {MUTED}; padding: 12px; }}
QLabel#detail, QLabel#feedback {{ color: {MUTED}; }}
QListView, QScrollArea, QWidget#drawerContent {{ background: transparent; border: none; }}
QLineEdit {{ background: {CANVAS}; border: 1px solid {BORDER}; border-radius: 4px; padding: 5px; }}
QPushButton {{
    background: #2C323B; border: 1px solid {BORDER}; border-radius: 4px; padding: 4px;
}}
QPushButton:checked {{ color: {MINT}; border-color: #6EE7B7; }}
QPushButton:hover {{ background: #373F4A; }}
QPushButton:disabled {{ color: #8893A3; background: {SURFACE}; }}
QLineEdit:focus, QPushButton:focus {{ border-color: #D8B4FE; }}
QPushButton#save {{ color: {MINT}; border-color: #6EE7B7; }}
QPushButton#close:hover {{ background: #54323B; }}
QSlider {{ background: transparent; }}
QSlider::groove:horizontal {{ background: {BORDER}; height: 3px; }}
QSlider::handle:horizontal {{ background: {MINT}; width: 7px; margin: -3px 0; border-radius: 3px; }}
QSlider::handle:horizontal:focus {{ background: #D8B4FE; }}
QScrollBar:vertical {{ background: {CANVAS}; width: 9px; margin: 1px; }}
QScrollBar::handle:vertical {{ background: #575F71; min-height: 22px; border-radius: 3px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
"""
