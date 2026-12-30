from __future__ import annotations

from core.settings_schema import AppearanceSettings, resolve_theme_colors

PLATFORM_LABEL = {"twitch": "TW", "youtube": "YT", "tiktok": "TT"}
PLATFORM_NAME = {"twitch": "Twitch", "youtube": "YouTube", "tiktok": "TikTok"}
STATUS_COLOR = {"connected": "#7FFFD4", "connecting": "#FFE08A", "disconnected": "#A7B2C3", "error": "#FF8FA3"}


def rgba(color: str, opacity: float) -> str:
    return f"rgba({int(color[1:3], 16)}, {int(color[3:5], 16)}, {int(color[5:7], 16)}, {round(255 * opacity)})"


def build_stylesheet(appearance: AppearanceSettings) -> str:
    c = resolve_theme_colors(appearance)
    high = appearance.theme_id == "high_contrast"
    border = f"{2 if high else 1}px solid {c.border}" if appearance.show_borders else "none"
    focus = "#FFFF00" if high else c.accent_primary
    radius = appearance.corner_radius
    # Font names from settings are also used in QFont; never interpolate QSS syntax.
    family = "".join(ch for ch in appearance.font_family if ch.isascii() and (ch.isalnum() or ch in " _.-"))
    return f"""
    QWidget {{ color: {c.text}; font-family: "{family or 'Segoe UI'}";
              font-size: {appearance.font_size}px; font-weight: {appearance.font_weight}; }}
    #shadow {{ background: transparent; border-right: 1px solid {rgba(c.shadow, appearance.background_opacity * .42) if appearance.show_shadows else 'transparent'};
               border-bottom: 2px solid {rgba(c.shadow, appearance.background_opacity * .42) if appearance.show_shadows else 'transparent'};
               border-radius: {radius + 2}px; }}
    #shell, #previewShell {{ background: {rgba(c.background, appearance.background_opacity)};
                            border: {border}; border-radius: {radius}px; }}
    #header, #sidebar, #platformCard, #panel {{
        background: {rgba(c.surface, appearance.background_opacity)};
        border: {border}; border-radius: {max(3, radius)}px;
    }}
    #brand, #section {{ color: {c.accent_primary}; font-weight: 700; }}
    #empty, #detail, #muted {{ color: {c.text_muted}; }}
    #feedback {{ color: {c.accent_secondary}; }}
    QListView, QScrollArea, QTabWidget::pane {{ background: transparent; border: none; }}
    #drawerContent, #drawerContent > QWidget {{ background: transparent; }}
    QPushButton, QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
        background: {c.surface_alt}; border: 1px solid {c.border}; border-radius: 5px;
        padding: 4px 7px; min-height: 15px;
    }}
    #header QPushButton {{ font-size: 12px; padding: 0 3px; min-height: 0; }}
    #brand {{ font-size: 13px; }}
    QPushButton:hover, QTabBar::tab:hover {{ color: {c.accent_primary}; }}
    QPushButton:checked, #primary, #save, QTabBar::tab:selected {{
        background: {c.accent_primary}; color: {c.background}; font-weight: 700;
    }}
    #close:hover {{ background: {c.youtube}; color: {c.background}; }}
    QPushButton:disabled {{ color: {c.text_muted}; background: {c.surface}; }}
    QPushButton:focus, QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus, QListView:focus {{
        border: 2px solid {focus};
    }}
    QCheckBox:focus, QSlider:focus, QTabBar:focus {{ outline: 2px solid {focus}; }}
    QTabBar::tab {{ background: {c.surface}; border: 1px solid {c.border};
                    padding: 5px 7px; margin-right: 2px; border-top-left-radius: 5px; border-top-right-radius: 5px; }}
    QSlider::groove:horizontal {{ height: 3px; background: {c.border}; }}
    QSlider::handle:horizontal {{ width: 10px; margin: -4px 0; border-radius: 5px; background: {c.accent_secondary}; }}
    QScrollBar:vertical {{ background: transparent; width: 9px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {c.border}; min-height: 20px; border-radius: 4px; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QMenu, QComboBox QAbstractItemView, QToolTip {{ background: {c.surface}; color: {c.text};
                                                  border: 1px solid {c.border}; }}
    """
