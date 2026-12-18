"""Shared Qt styling helpers for the CarPlay windows.

Both windows, the dialogs and the floating controls take their look from here:
a flat, neutral palette with one light accent, thin borders and small radii.
"""

import os

from PyQt6.QtCore import Qt, QByteArray
from PyQt6.QtGui import QFont, QIcon, QPixmap, QPainter
from PyQt6.QtSvg import QSvgRenderer

from carplay.utils.paths import ASSETS_DIR


# Flat neutral palette: near-black surfaces, one light accent, no gradients.
BG = "#111111"
SURFACE = "#181818"
SURFACE_ALT = "#1c1c1c"
BORDER = "#2e2e2e"
BORDER_HOVER = "#454545"
TEXT = "#ededed"
TEXT_MUTED = "#a3a3a3"
TEXT_DIM = "#737373"
ACCENT = "#e5e5e5"
ACCENT_HOVER = "#ffffff"
ACCENT_TEXT = "#111111"


# Windows ships Segoe UI; Ubuntu/Debian/Raspberry Pi OS ship Noto Sans or
# DejaVu Sans. A family stack gives the same look on both instead of leaving
# Qt to pick an arbitrary fallback when the first family is missing.
FONT_FAMILIES = (
    "Segoe UI",
    "Inter",
    "Noto Sans",
    "DejaVu Sans",
    "Liberation Sans",
    "Arial",
)


def ui_font(point_size: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    """Returns the shared UI font with the cross-platform family stack."""
    font = QFont()
    font.setFamilies(list(FONT_FAMILIES))
    font.setPointSize(point_size)
    font.setWeight(weight)
    return font


MENU_STYLESHEET = f"""
    QMenu {{ background-color: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER}; border-radius: 4px; padding: 4px; }}
    QMenu::item {{ padding: 6px 20px 6px 12px; border-radius: 2px; }}
    QMenu::item:selected {{ background-color: #2a2a2a; }}
    QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 6px; }}
"""

DIALOG_STYLESHEET = f"""
    QDialog {{ background-color: {BG}; color: {TEXT}; font-family: 'Segoe UI', 'Noto Sans', 'DejaVu Sans', Arial, sans-serif; }}
    QLabel {{ color: {TEXT}; font-size: 13px; }}
    QComboBox, QSpinBox, QLineEdit {{
        background-color: {SURFACE_ALT}; color: {TEXT}; border: 1px solid {BORDER};
        border-radius: 4px; padding: 6px 8px; font-size: 13px;
    }}
    QComboBox:hover, QSpinBox:hover, QLineEdit:hover {{ border-color: {BORDER_HOVER}; }}
    QComboBox:focus, QSpinBox:focus, QLineEdit:focus {{ border-color: #666666; }}
    QLineEdit:disabled {{ color: {TEXT_DIM}; }}
    QPushButton#shortcutButton {{
        background-color: {SURFACE_ALT}; color: {TEXT}; border: 1px solid {BORDER};
        border-radius: 4px; padding: 5px 8px; font-size: 12px; text-align: center;
    }}
    QPushButton#shortcutButton:hover {{ border-color: {BORDER_HOVER}; background-color: #202020; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{
        background-color: {SURFACE_ALT}; color: {TEXT}; border: 1px solid {BORDER};
        selection-background-color: #2a2a2a; selection-color: {TEXT}; outline: 0;
    }}
    QSpinBox:disabled {{ color: {TEXT_DIM}; }}
    QCheckBox {{ color: {TEXT}; font-size: 13px; spacing: 8px; }}
    QCheckBox::indicator {{
        width: 14px; height: 14px; border: 1px solid {BORDER_HOVER}; border-radius: 2px;
        background-color: {SURFACE_ALT};
    }}
    QCheckBox::indicator:checked {{ background-color: {ACCENT}; border-color: {ACCENT}; }}
    QSlider::groove:horizontal {{ height: 3px; background: {BORDER}; border-radius: 1px; }}
    QSlider::sub-page:horizontal {{ background: {TEXT_MUTED}; border-radius: 1px; }}
    QSlider::handle:horizontal {{
        width: 12px; height: 12px; margin: -5px 0; border-radius: 6px;
        background: {TEXT}; border: 1px solid {BG};
    }}
    QSlider::handle:horizontal:hover {{ background: {ACCENT_HOVER}; }}
"""


def dialog_button_style(primary: bool = False) -> str:
    """Flat dialog button: light primary for Save, outlined for secondary."""
    if primary:
        return (
            f"QPushButton {{ background-color: {ACCENT}; color: {ACCENT_TEXT};"
            f" border: 1px solid {ACCENT}; border-radius: 4px; padding: 7px 16px;"
            " font-size: 13px; font-weight: 600; }"
            f" QPushButton:hover {{ background-color: {ACCENT_HOVER}; border-color: {ACCENT_HOVER}; }}"
            " QPushButton:pressed { background-color: #cfcfcf; }"
        )
    return (
        f"QPushButton {{ background-color: transparent; color: {TEXT}; border: 1px solid {BORDER};"
        " border-radius: 4px; padding: 7px 16px; font-size: 13px; }"
        f" QPushButton:hover {{ background-color: #202020; border-color: {BORDER_HOVER}; }}"
        " QPushButton:pressed { background-color: #141414; }"
    )


def toolbar_button_style(primary: bool = False) -> str:
    """Style for the main window's control panel buttons (borderless)."""
    if primary:
        background, color, hover, pressed = ACCENT, ACCENT_TEXT, ACCENT_HOVER, "#cfcfcf"
    else:
        background, color, hover, pressed = "transparent", TEXT, "#262626", "#141414"
    return f"""
        QPushButton {{
            background-color: {background};
            color: {color};
            border: none;
            border-radius: 4px;
            padding: 6px 12px;
            font-size: 13px;
        }}
        QPushButton:hover {{
            background-color: {hover};
        }}
        QPushButton:pressed {{
            background-color: {pressed};
        }}
    """


def compact_button_style() -> str:
    """Style for the map window's compact header buttons."""
    return f"""
        QPushButton {{
            background-color: transparent;
            color: {TEXT_MUTED};
            border: 1px solid {BORDER};
            border-radius: 4px;
            padding: 3px 9px;
            font-size: 12px;
        }}
        QPushButton:hover {{
            background-color: #222222;
            color: {TEXT};
            border-color: {BORDER_HOVER};
        }}
    """


def window_flags(frameless: bool = False, always_on_top: bool = False) -> Qt.WindowType:
    """Window flags shared by both CarPlay windows."""
    flags = Qt.WindowType.Window
    if always_on_top:
        flags |= Qt.WindowType.WindowStaysOnTopHint
    if frameless:
        flags |= Qt.WindowType.FramelessWindowHint
    return flags


def collapsible_toggle_style() -> str:
    """Discreet section header used by collapsible settings groups."""
    return f"""
        QPushButton {{
            background: transparent;
            color: {TEXT_MUTED};
            border: none;
            font-size: 12px;
            text-align: left;
            padding: 2px 0;
        }}
        QPushButton:hover {{
            color: {TEXT};
        }}
    """


def mini_button_style() -> str:
    """Compact controls inside the floating panel (borderless)."""
    return f"""
        QPushButton {{
            background-color: transparent;
            color: {TEXT_MUTED};
            border: none;
            border-radius: 3px;
            padding: 2px 6px;
            font-size: 11px;
        }}
        QPushButton:hover {{
            background-color: #242424;
            color: {TEXT};
        }}
        QPushButton:pressed {{
            background-color: #141414;
        }}
    """


def load_svg_icon(filename: str, color: str = "#d4d4d4", size: int = 24) -> QIcon:
    """Loads an SVG icon from assets/icons, tinting currentColor to `color`."""
    svg_path = os.path.join(ASSETS_DIR, "icons", filename)
    if not os.path.isfile(svg_path):
        return QIcon()
    try:
        with open(svg_path, "r", encoding="utf-8") as f:
            content = f.read()
        tinted = content.replace("currentColor", color)
        renderer = QSvgRenderer(QByteArray(tinted.encode("utf-8")))
        if not renderer.isValid():
            return QIcon(svg_path)
        render_size = max(size * 2, 48)
        pixmap = QPixmap(render_size, render_size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        renderer.render(painter)
        painter.end()
        return QIcon(pixmap)
    except Exception:
        return QIcon(svg_path)
