"""
CarPlay Secondary Map Window (Cluster Display & Floating Overlay).
Displays Apple CarPlay's instrument cluster map stream (stream type 111)
in a dedicated secondary window or floating card with smooth drag and resize.
"""

import weakref
from typing import Optional, Callable
from PyQt6.QtCore import (
    Qt, QRect, QPoint, QEvent, QTimer, QPropertyAnimation, QEasingCurve,
)
from PyQt6.QtGui import QImage, QPixmap, QPainter, QColor, QFont, QKeyEvent, QMouseEvent, QWheelEvent
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QPushButton,
    QLabel,
    QFrame,
    QDialog,
    QComboBox,
    QSpinBox,
    QCheckBox,
    QFormLayout,
    QColorDialog,
    QGraphicsOpacityEffect,
)
try:
    from PyQt6.QtOpenGLWidgets import QOpenGLWidget
    BaseMapCanvasWidget = QOpenGLWidget
except Exception:
    BaseMapCanvasWidget = QWidget
from carplay.ui.layout import fit_card_rect, fit_video_rect
from carplay.ui.song_card import SongCardController
from carplay.ui.theme import DIALOG_STYLESHEET, compact_button_style, dialog_button_style, ui_font, window_flags
from carplay.utils.json_store import read_json_dict, write_json
from carplay.utils.paths import data_path
from carplay.utils.redact import scrub_text
from carplay.i18n import t

MAP_PREFS_FILE = data_path("carplay_map_settings.json")
MAP_HEADER_IDLE_MS = 3500
_LIVE_MAP_WINDOWS = weakref.WeakSet()
APPEARANCE_MODES = ("system", "day", "night")
WINDOW_MODES = ("window", "pinned", "card", "fullscreen")

MAP_DEFAULTS = {
    "x": 100,
    "y": 100,
    "width": 800,
    "height": 300,
    "always_on_top": True,
    "frameless": False,
    "fullscreen": False,
    "window_mode": "pinned",
    "appearance": "system",
    "aspect_ratio": 1600.0 / 600.0,
    "aspect_name": "8:3 (1600x600)",
    "stream_width": 1600,
    "stream_height": 600,
    "lock_aspect": True,
    "show_header_aspect": True,
    "show_header_pin": True,
    "show_header_frameless": True,
    "show_header_fullscreen": True,
    "show_header_appearance": True,
    "auto_hide_header": True,
    "background_color": "",
}

HEADER_BUTTON_KEYS = (
    ("show_header_aspect", "btn_map_settings"),
    ("show_header_pin", "btn_pin"),
    ("show_header_frameless", "btn_frameless"),
    ("show_header_fullscreen", "btn_fs"),
    ("show_header_appearance", "btn_appearance"),
)


def derive_window_mode(always_on_top: bool, frameless: bool, fullscreen: bool = False) -> str:
    if fullscreen:
        return "fullscreen"
    if frameless and always_on_top:
        return "card"
    if always_on_top:
        return "pinned"
    return "window"


def window_mode_flags(mode: str) -> tuple[bool, bool, bool]:
    """Returns (always_on_top, frameless, fullscreen) for a window mode."""
    if mode == "fullscreen":
        return True, True, True
    if mode == "card":
        return True, True, False
    if mode == "window":
        return False, False, False
    return True, False, False  # pinned


def sanitize_background_color(value) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    color = QColor(text)
    if not color.isValid():
        return ""
    return color.name(QColor.NameFormat.HexRgb)


def resolve_appearance(mode: str, system_dark: bool = False) -> str:
    """Resolves the CarPlay appearance to a concrete day/night palette."""
    if mode == "day":
        return "day"
    if mode == "night":
        return "night"
    return "night" if system_dark else "day"


def appearance_palette(mode: str, system_dark: bool = False) -> dict:
    """Flat neutral cluster overlay palette for the active CarPlay appearance."""
    if resolve_appearance(mode, system_dark) == "day":
        return {
            "background": QColor(244, 244, 244),
            "card": QColor(255, 255, 255, 245),
            "card_border": QColor(214, 214, 214),
            "title": QColor(23, 23, 23),
            "text": QColor(64, 64, 64),
            "dim": QColor(115, 115, 115),
            "accent": QColor(23, 23, 23),
        }
    return {
        "background": QColor(17, 17, 17),
        "card": QColor(26, 26, 26, 240),
        "card_border": QColor(46, 46, 46),
        "title": QColor(245, 245, 245),
        "text": QColor(212, 212, 212),
        "dim": QColor(138, 138, 138),
        "accent": QColor(245, 245, 245),
    }


def load_map_settings() -> dict:
    """Reads the map-window preferences, falling back to defaults when invalid."""
    data = read_json_dict(MAP_PREFS_FILE)
    if data:
        try:
            appearance = data.get("appearance", "system")
            if appearance not in APPEARANCE_MODES:
                appearance = "system"
            always_on_top = bool(data.get("always_on_top", True))
            frameless = bool(data.get("frameless", False))
            fullscreen = bool(data.get("fullscreen", False))
            window_mode = data.get("window_mode")
            if window_mode not in WINDOW_MODES:
                window_mode = derive_window_mode(always_on_top, frameless, fullscreen)
            return {
                "x": int(data.get("x", 100)),
                "y": int(data.get("y", 100)),
                "width": int(data.get("width", 800)),
                "height": int(data.get("height", 300)),
                "always_on_top": always_on_top,
                "frameless": frameless,
                "fullscreen": fullscreen,
                "window_mode": window_mode,
                "appearance": appearance,
                "aspect_ratio": float(data.get("aspect_ratio") or (1600.0 / 600.0)),
                "aspect_name": str(data.get("aspect_name", "8:3 (1600x600)")),
                "stream_width": int(data.get("stream_width", 1600)),
                "stream_height": int(data.get("stream_height", 600)),
                "lock_aspect": bool(data.get("lock_aspect", True)),
                "show_header_aspect": bool(data.get("show_header_aspect", True)),
                "show_header_pin": bool(data.get("show_header_pin", True)),
                "show_header_frameless": bool(data.get("show_header_frameless", True)),
                "show_header_fullscreen": bool(data.get("show_header_fullscreen", True)),
                "show_header_appearance": bool(data.get("show_header_appearance", True)),
                "auto_hide_header": bool(data.get("auto_hide_header", True)),
                "background_color": sanitize_background_color(data.get("background_color", "")),
            }
        except (TypeError, ValueError):
            pass
    return dict(MAP_DEFAULTS)


def save_map_settings(
    x: int, y: int, width: int, height: int,
    always_on_top: bool, frameless: bool, appearance: str = "system",
    aspect_ratio: float = 1600.0 / 600.0,
    aspect_name: str = "8:3 (1600x600)",
    stream_width: int = 1600,
    stream_height: int = 600,
    lock_aspect: bool = True,
    fullscreen: bool = False,
    window_mode: Optional[str] = None,
    show_header_aspect: bool = True,
    show_header_pin: bool = True,
    show_header_frameless: bool = True,
    show_header_fullscreen: bool = True,
    show_header_appearance: bool = True,
    auto_hide_header: bool = True,
    background_color: str = "",
):
    if window_mode not in WINDOW_MODES:
        window_mode = derive_window_mode(always_on_top, frameless, fullscreen)
    write_json(MAP_PREFS_FILE, {
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "always_on_top": always_on_top,
        "frameless": frameless,
        "fullscreen": bool(fullscreen),
        "window_mode": window_mode,
        "appearance": appearance if appearance in APPEARANCE_MODES else "system",
        "aspect_ratio": aspect_ratio,
        "aspect_name": aspect_name,
        "stream_width": stream_width,
        "stream_height": stream_height,
        "lock_aspect": lock_aspect,
        "show_header_aspect": bool(show_header_aspect),
        "show_header_pin": bool(show_header_pin),
        "show_header_frameless": bool(show_header_frameless),
        "show_header_fullscreen": bool(show_header_fullscreen),
        "show_header_appearance": bool(show_header_appearance),
        "auto_hide_header": bool(auto_hide_header),
        "background_color": sanitize_background_color(background_color),
    })


class MapSettingsResult(tuple):
    """7-tuple compatible result carrying map window appearance attributes."""

    def __new__(
        cls, w, h, ratio, name, sw, sh, lock,
        window_mode: str = "pinned",
        show_header_aspect: bool = True,
        show_header_pin: bool = True,
        show_header_frameless: bool = True,
        show_header_fullscreen: bool = True,
        show_header_appearance: bool = True,
        auto_hide_header: bool = True,
        background_color: str = "",
    ):
        obj = super().__new__(cls, (w, h, ratio, name, sw, sh, lock))
        obj.window_mode = window_mode if window_mode in WINDOW_MODES else "pinned"
        obj.show_header_aspect = bool(show_header_aspect)
        obj.show_header_pin = bool(show_header_pin)
        obj.show_header_frameless = bool(show_header_frameless)
        obj.show_header_fullscreen = bool(show_header_fullscreen)
        obj.show_header_appearance = bool(show_header_appearance)
        obj.auto_hide_header = bool(auto_hide_header)
        obj.background_color = sanitize_background_color(background_color)
        return obj


class MapSettingsDialog(QDialog):
    """Configuration dialog for the CarPlay Secondary Map / Cluster Display Window."""

    ASPECT_PRESETS = [
        ("8:3 (1600 × 600)", 1600.0 / 600.0, 1600, 600),
        ("16:9 (1280 × 720)", 16.0 / 9.0, 1280, 720),
        ("4:3 (800 × 600)", 4.0 / 3.0, 800, 600),
        ("21:9 (2560 × 1080)", 21.0 / 9.0, 2560, 1080),
        ("16:10 (1280 × 800)", 16.0 / 10.0, 1280, 800),
        ("3:1 (1200 × 400)", 3.0, 1200, 400),
        ("custom", 0.0, None, None),
    ]

    def __init__(
        self,
        current_width: int,
        current_height: int,
        current_aspect_ratio: float,
        current_stream_w: int = 1600,
        current_stream_h: int = 600,
        lock_aspect: bool = True,
        current_window_mode: str = "pinned",
        show_header_aspect: bool = True,
        show_header_pin: bool = True,
        show_header_frameless: bool = True,
        show_header_fullscreen: bool = True,
        show_header_appearance: bool = True,
        auto_hide_header: bool = True,
        background_color: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(t("map.settings_title"))
        self.setFixedWidth(440)
        self.setStyleSheet(DIALOG_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        title = QLabel(t("map.settings_title"), self)
        title.setStyleSheet("font-size: 15px; font-weight: 600; color: #ededed;")
        layout.addWidget(title)

        form = QFormLayout()
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(10)

        # Aspect Ratio preset
        self.combo_aspect = QComboBox(self)
        matched_idx = len(self.ASPECT_PRESETS) - 1
        for idx, (name, ratio, _, _) in enumerate(self.ASPECT_PRESETS):
            self.combo_aspect.addItem(t("settings.custom") if name == "custom" else name)
            if ratio > 0 and abs(ratio - current_aspect_ratio) < 0.05:
                matched_idx = idx
        self.combo_aspect.setCurrentIndex(matched_idx)
        form.addRow(t("map.aspect"), self.combo_aspect)

        self.chk_lock_aspect = QCheckBox(t("map.lock_aspect"), self)
        self.chk_lock_aspect.setChecked(lock_aspect)
        form.addRow("", self.chk_lock_aspect)

        self.combo_window_mode = QComboBox(self)
        for label, value in (
            (t("map.mode_window"), "window"),
            (t("map.mode_pinned"), "pinned"),
            (t("map.mode_card"), "card"),
            (t("map.mode_fullscreen"), "fullscreen"),
        ):
            self.combo_window_mode.addItem(label, value)
        mode_idx = self.combo_window_mode.findData(
            current_window_mode if current_window_mode in WINDOW_MODES else "pinned"
        )
        self.combo_window_mode.setCurrentIndex(max(0, mode_idx))
        form.addRow(t("map.window_mode"), self.combo_window_mode)

        # Window dimensions
        self.spin_win_w = QSpinBox(self)
        self.spin_win_w.setRange(320, 3840)
        self.spin_win_w.setSingleStep(20)
        self.spin_win_w.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin_win_w.setValue(current_width)
        form.addRow(t("map.window_width"), self.spin_win_w)

        self.spin_win_h = QSpinBox(self)
        self.spin_win_h.setRange(120, 2160)
        self.spin_win_h.setSingleStep(10)
        self.spin_win_h.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin_win_h.setValue(current_height)
        form.addRow(t("map.window_height"), self.spin_win_h)

        # Stream dimensions (requested from iPhone)
        self.spin_stream_w = QSpinBox(self)
        self.spin_stream_w.setRange(640, 3840)
        self.spin_stream_w.setSingleStep(20)
        self.spin_stream_w.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin_stream_w.setValue(current_stream_w)
        form.addRow(t("map.video_width"), self.spin_stream_w)

        self.spin_stream_h = QSpinBox(self)
        self.spin_stream_h.setRange(240, 2160)
        self.spin_stream_h.setSingleStep(10)
        self.spin_stream_h.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin_stream_h.setValue(current_stream_h)
        form.addRow(t("map.video_height"), self.spin_stream_h)

        # Background color picker (empty = automatic day/night palette)
        self._background_color = sanitize_background_color(background_color)
        bg_row = QHBoxLayout()
        bg_row.setSpacing(6)
        self.btn_bg_color = QPushButton(t("map.pick_color"), self)
        self.btn_bg_color.setStyleSheet(compact_button_style())
        self.btn_bg_color.clicked.connect(self._pick_background_color)
        bg_row.addWidget(self.btn_bg_color)
        self.lbl_bg_color = QLabel("", self)
        self.lbl_bg_color.setStyleSheet("color: #a3a3a3; font-size: 12px;")
        bg_row.addWidget(self.lbl_bg_color, stretch=1)
        self.btn_bg_auto = QPushButton(t("map.auto"), self)
        self.btn_bg_auto.setStyleSheet(compact_button_style())
        self.btn_bg_auto.setToolTip(t("map.bg_auto_tip"))
        self.btn_bg_auto.clicked.connect(self._clear_background_color)
        bg_row.addWidget(self.btn_bg_auto)
        form.addRow(t("map.background_color"), bg_row)
        self._update_background_ui()

        # Header button visibility options
        header_grid = QGridLayout()
        header_grid.setHorizontalSpacing(12)
        header_grid.setVerticalSpacing(6)
        header_options = (
            ("show_header_aspect", t("map.header_aspect"), show_header_aspect),
            ("show_header_pin", t("map.header_pin"), show_header_pin),
            ("show_header_frameless", t("map.header_frameless"), show_header_frameless),
            ("show_header_fullscreen", t("map.header_fullscreen"), show_header_fullscreen),
            ("show_header_appearance", t("map.header_appearance"), show_header_appearance),
        )
        self.header_checks = {}
        for idx, (key, label, enabled) in enumerate(header_options):
            check = QCheckBox(label, self)
            check.setChecked(bool(enabled))
            self.header_checks[key] = check
            header_grid.addWidget(check, idx // 2, idx % 2)
        form.addRow(t("map.header_buttons"), header_grid)

        self.chk_auto_hide_header = QCheckBox(t("map.auto_hide_header"), self)
        self.chk_auto_hide_header.setChecked(bool(auto_hide_header))
        self.chk_auto_hide_header.setToolTip(t("map.auto_hide_header_tip"))
        form.addRow("", self.chk_auto_hide_header)

        layout.addLayout(form)

        info = QLabel(
            t("map.info"),
            self,
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #737373; font-size: 11px;")
        layout.addWidget(info)

        self.combo_aspect.currentIndexChanged.connect(self._on_aspect_changed)
        self.spin_win_w.valueChanged.connect(self._on_win_w_changed)

        btn_box = QHBoxLayout()
        btn_box.setSpacing(8)
        btn_box.addStretch(1)
        btn_cancel = QPushButton(t("settings.cancel"), self)
        btn_cancel.setStyleSheet(dialog_button_style(False))
        btn_cancel.clicked.connect(self.reject)
        btn_box.addWidget(btn_cancel)

        btn_save = QPushButton(t("settings.save"), self)
        btn_save.setStyleSheet(dialog_button_style(True))
        btn_save.clicked.connect(self.accept)
        btn_box.addWidget(btn_save)

        layout.addLayout(btn_box)

    def _on_aspect_changed(self, idx: int):
        _, ratio, sw, sh = self.ASPECT_PRESETS[idx]
        if ratio > 0:
            new_h = int(self.spin_win_w.value() / ratio)
            self.spin_win_h.setValue(new_h)
            if sw and sh:
                self.spin_stream_w.setValue(sw)
                self.spin_stream_h.setValue(sh)

    def _on_win_w_changed(self, val: int):
        if self.chk_lock_aspect.isChecked():
            idx = self.combo_aspect.currentIndex()
            _, ratio, _, _ = self.ASPECT_PRESETS[idx]
            if ratio > 0:
                self.spin_win_h.setValue(int(val / ratio))

    def _update_background_ui(self):
        self.lbl_bg_color.setText(self._background_color or t("map.automatic"))
        self.btn_bg_auto.setEnabled(bool(self._background_color))

    def _pick_background_color(self):
        initial = QColor(self._background_color) if self._background_color else QColor("#111111")
        color = QColorDialog.getColor(initial, self, t("map.color_dialog"))
        if color.isValid():
            self._background_color = color.name(QColor.NameFormat.HexRgb)
            self._update_background_ui()

    def _clear_background_color(self):
        self._background_color = ""
        self._update_background_ui()

    def get_values(self):
        idx = self.combo_aspect.currentIndex()
        name, ratio, _, _ = self.ASPECT_PRESETS[idx]
        if name == "custom":
            name = t("settings.custom")
        w = self.spin_win_w.value()
        h = self.spin_win_h.value()
        sw = self.spin_stream_w.value()
        sh = self.spin_stream_h.value()
        lock = self.chk_lock_aspect.isChecked()
        eff_ratio = ratio if ratio > 0 else (w / max(1, h))
        return MapSettingsResult(
            w, h, eff_ratio, name, sw, sh, lock,
            window_mode=self.combo_window_mode.currentData() or "pinned",
            show_header_aspect=self.header_checks["show_header_aspect"].isChecked(),
            show_header_pin=self.header_checks["show_header_pin"].isChecked(),
            show_header_frameless=self.header_checks["show_header_frameless"].isChecked(),
            show_header_fullscreen=self.header_checks["show_header_fullscreen"].isChecked(),
            show_header_appearance=self.header_checks["show_header_appearance"].isChecked(),
            auto_hide_header=self.chk_auto_hide_header.isChecked(),
            background_color=self._background_color,
        )


def open_map_settings_dialog(parent=None, topmost: bool = False) -> bool:
    """Edits the map-window preferences from any settings entry point."""
    prefs = load_map_settings()
    dialog = MapSettingsDialog(
        current_width=prefs.get("width", 800), current_height=prefs.get("height", 300),
        current_aspect_ratio=prefs.get("aspect_ratio", 1600.0 / 600.0),
        current_stream_w=prefs.get("stream_width", 1600),
        current_stream_h=prefs.get("stream_height", 600),
        lock_aspect=prefs.get("lock_aspect", True),
        current_window_mode=prefs.get("window_mode", "pinned"),
        show_header_aspect=prefs.get("show_header_aspect", True),
        show_header_pin=prefs.get("show_header_pin", True),
        show_header_frameless=prefs.get("show_header_frameless", True),
        show_header_fullscreen=prefs.get("show_header_fullscreen", True),
        show_header_appearance=prefs.get("show_header_appearance", True),
        auto_hide_header=prefs.get("auto_hide_header", True),
        background_color=prefs.get("background_color", ""),
        parent=parent,
    )
    if topmost:
        dialog.setWindowFlags(
            Qt.WindowType.Dialog | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint | Qt.WindowType.WindowStaysOnTopHint
        )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    res = dialog.get_values()
    w, h, ratio, name, sw, sh, lock = res[:7]
    window_mode = getattr(res, "window_mode", prefs.get("window_mode", "pinned"))
    always_on_top, frameless, fullscreen = window_mode_flags(window_mode)
    save_map_settings(
        x=prefs.get("x", 100), y=prefs.get("y", 100), width=w, height=h,
        always_on_top=always_on_top, frameless=frameless,
        appearance=prefs.get("appearance", "system"), aspect_ratio=ratio, aspect_name=name, stream_width=sw,
        stream_height=sh, lock_aspect=lock,
        fullscreen=fullscreen, window_mode=window_mode,
        show_header_aspect=getattr(res, "show_header_aspect", prefs.get("show_header_aspect", True)),
        show_header_pin=getattr(res, "show_header_pin", prefs.get("show_header_pin", True)),
        show_header_frameless=getattr(res, "show_header_frameless", prefs.get("show_header_frameless", True)),
        show_header_fullscreen=getattr(res, "show_header_fullscreen", prefs.get("show_header_fullscreen", True)),
        show_header_appearance=getattr(res, "show_header_appearance", prefs.get("show_header_appearance", True)),
        auto_hide_header=getattr(res, "auto_hide_header", prefs.get("auto_hide_header", True)),
        background_color=getattr(res, "background_color", prefs.get("background_color", "")),
    )
    # Apply to any existing map window right away (appearance, color, mode).
    for live_window in list(_LIVE_MAP_WINDOWS):
        try:
            live_window.reload_from_settings()
        except Exception as exc:
            print(f"[Map] No se pudo actualizar la ventana de mapa: {exc}")
    return True


class MapCanvas(BaseMapCanvasWidget):
    """Renders the cluster map stream with high performance direct drawing.

    The last frame is retained while the stream pauses or the window is in the
    background; custom overlays refresh when the CarPlay appearance changes.
    """

    def __init__(self, parent=None, appearance: str = "system", background_color: str = ""):
        super().__init__(parent)
        self.current_image: Optional[QImage] = None
        self._target_rect: QRect = QRect()
        self._custom_status = False
        self.status_text = t("map.canvas_waiting")
        self._appearance = appearance if appearance in APPEARANCE_MODES else "system"
        self._custom_background: Optional[QColor] = None
        self._palette = appearance_palette(self._appearance)
        self._song_card: Optional[tuple] = None
        # Cache fonts used on every frame.
        self._badge_font = ui_font(9)
        self._card_title_font = ui_font(11, QFont.Weight.DemiBold)
        self._card_artist_font = ui_font(9)
        self.set_background_color(background_color)

    @property
    def appearance(self) -> str:
        return self._appearance

    @property
    def palette_colors(self) -> dict:
        return self._palette

    @property
    def background_color(self) -> str:
        return (
            self._custom_background.name(QColor.NameFormat.HexRgb)
            if self._custom_background is not None else ""
        )

    def set_background_color(self, color_value: str):
        """Empty value restores the automatic day/night palette color."""
        text = sanitize_background_color(color_value)
        self._custom_background = QColor(text) if text else None
        self._refresh_palette()
        self.update()

    def _refresh_palette(self, system_dark: bool = False):
        self._palette = appearance_palette(self._appearance, system_dark)
        if self._custom_background is not None:
            self._palette["background"] = QColor(self._custom_background)

    @property
    def current_pixmap(self) -> Optional[QPixmap]:
        """Lazily converted pixmap, kept for API compatibility.

        Painting draws the QImage directly, so no full-frame QPixmap copy is
        produced for every incoming frame anymore.
        """
        if self.current_image is None or self.current_image.isNull():
            return None
        return QPixmap.fromImage(self.current_image)

    def apply_appearance(self, mode: str, system_dark: bool = False):
        """Custom cluster overlays refresh when CarPlay appearance changes."""
        self._appearance = mode if mode in APPEARANCE_MODES else "system"
        self._refresh_palette(system_dark)
        self.update()

    def set_song_card(self, title: Optional[str], artist: Optional[str]):
        self._song_card = (title, artist) if title else None
        self.update()

    def update_frame(self, qimage: QImage):
        previous_size = self.current_image.size() if self.current_image is not None else None
        self.current_image = qimage
        if previous_size != qimage.size():
            self._recalc_rect()
        self.update()

    def set_status(self, text: str):
        if text:
            self._custom_status = True
        self.status_text = text
        self.update()

    def retranslate(self):
        if not getattr(self, "_custom_status", False):
            self.status_text = t("map.canvas_waiting")
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._recalc_rect()

    def _recalc_rect(self):
        img = self.current_image
        if not img or img.isNull():
            self._target_rect = self.rect()
            return
        self._target_rect = fit_video_rect(
            self.width(), self.height(), img.width(), img.height()
        )

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        palette = self._palette
        painter.fillRect(self.rect(), palette["background"])

        if self.current_image and not self.current_image.isNull():
            painter.drawImage(self._target_rect, self.current_image)
            # Subtle badge
            painter.setPen(palette["dim"])
            painter.setFont(self._badge_font)
            painter.drawText(12, 22, t("map.live_badge"))
        else:
            self._draw_standby(painter)

        if self._song_card:
            self._draw_song_card(painter)

    def _draw_song_card(self, painter: QPainter):
        """Dashboard song card overlay (DiPlay #215)."""
        title, artist = self._song_card
        palette = self._palette
        card = fit_card_rect(self.width(), self.height(), 420, 64, margin=40)
        card.moveTop(10)
        painter.setBrush(palette["card"])
        painter.setPen(palette["card_border"])
        painter.drawRoundedRect(card, 4, 4)
        painter.setPen(palette["title"])
        painter.setFont(self._card_title_font)
        painter.drawText(card.adjusted(14, 6, -14, -28), Qt.AlignmentFlag.AlignLeft, title or "")
        painter.setPen(palette["dim"])
        painter.setFont(self._card_artist_font)
        painter.drawText(card.adjusted(14, 30, -14, -4), Qt.AlignmentFlag.AlignLeft, artist or "")

    def _draw_standby(self, painter: QPainter):
        palette = self._palette
        # Preparation content fits short landscape screens (#181).
        card_rect = fit_card_rect(self.width(), self.height(), 520, 180, margin=30)
        cx, cy, card_w, card_h = card_rect.x(), card_rect.y(), card_rect.width(), card_rect.height()
        compact = card_h < 140

        painter.setBrush(palette["card"])
        painter.setPen(palette["card_border"])
        painter.drawRoundedRect(card_rect, 4, 4)

        painter.setPen(palette["title"])
        painter.setFont(ui_font(13 if compact else 15, QFont.Weight.DemiBold))
        painter.drawText(cx, cy + min(34, card_h // 4), card_w, 26, Qt.AlignmentFlag.AlignCenter, t("map.standby_title"))

        painter.setPen(palette["text"])
        painter.setFont(ui_font(10))
        painter.drawText(cx, cy + min(68, card_h // 2), card_w, 22, Qt.AlignmentFlag.AlignCenter, self.status_text)

        if not compact:
            painter.setPen(palette["dim"])
            painter.setFont(ui_font(9))
            painter.drawText(cx, cy + 98, card_w, 18, Qt.AlignmentFlag.AlignHCenter, t("map.standby_hint1"))
            painter.drawText(cx, cy + 116, card_w, 18, Qt.AlignmentFlag.AlignHCenter, t("map.standby_hint2"))


def retranslate_map_windows():
    """Refreshes every live map window after a language change."""
    for window in list(_LIVE_MAP_WINDOWS):
        try:
            window.retranslate()
        except Exception:
            pass


class CarPlayMapWindow(QWidget):
    """
    Dedicated extra window for CarPlay instrument cluster / secondary maps.
    Can operate in windowed mode, floating PIP card, or fullscreen.
    """

    def __init__(self, on_raise_main: Optional[Callable[[], None]] = None, parent=None):
        super().__init__(parent)
        self.on_raise_main = on_raise_main
        _LIVE_MAP_WINDOWS.add(self)

        self.prefs = load_map_settings()
        self.aspect_ratio = self.prefs.get("aspect_ratio", 1600.0 / 600.0)
        self.aspect_name = self.prefs.get("aspect_name", "8:3 (1600x600)")
        self.stream_width = self.prefs.get("stream_width", 1600)
        self.stream_height = self.prefs.get("stream_height", 600)
        self.lock_aspect = self.prefs.get("lock_aspect", True)
        self.lock_custom_aspect = False
        self.always_on_top = self.prefs.get("always_on_top", True)
        self.frameless = self.prefs.get("frameless", False)
        self.window_mode = self.prefs.get(
            "window_mode",
            derive_window_mode(self.always_on_top, self.frameless),
        )
        self.fullscreen_default = bool(self.prefs.get("fullscreen", False))
        self._pending_fullscreen = self.fullscreen_default
        self.appearance = self.prefs.get("appearance", "system")
        self.show_header_aspect = bool(self.prefs.get("show_header_aspect", True))
        self.show_header_pin = bool(self.prefs.get("show_header_pin", True))
        self.show_header_frameless = bool(self.prefs.get("show_header_frameless", True))
        self.show_header_fullscreen = bool(self.prefs.get("show_header_fullscreen", True))
        self.show_header_appearance = bool(self.prefs.get("show_header_appearance", True))
        self.auto_hide_header = bool(self.prefs.get("auto_hide_header", True))
        self.background_color = sanitize_background_color(self.prefs.get("background_color", ""))

        self.setWindowTitle(t("map.window_title"))
        self.resize(self.prefs.get("width", 800), self.prefs.get("height", 300))
        self.move(self.prefs.get("x", 100), self.prefs.get("y", 100))
        self.setMinimumSize(320, 120)

        self._drag_pos: Optional[QPoint] = None
        self._apply_window_flags()

        # Dashboard song card (#215): generation-guarded timers in the
        # controller ensure old timers can't clear or recreate newer content.
        self.song_card = SongCardController(
            on_show=lambda title, artist: self.canvas.set_song_card(title, artist),
            on_clear=lambda: self.canvas.set_song_card(None, None),
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Header bar
        self.header = QFrame(self)
        self.header.setFixedHeight(38)
        self.header.setStyleSheet("background-color: #181818; border-bottom: 1px solid #2e2e2e;")
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(12, 0, 12, 0)
        header_layout.setSpacing(6)

        self.lbl_title = QLabel(t("map.title"), self.header)
        self.lbl_title.setStyleSheet("color: #a3a3a3; font-size: 12px; font-weight: 600;")
        header_layout.addWidget(self.lbl_title)

        header_layout.addStretch(1)

        # Aspect ratio & resolution settings button
        self.btn_map_settings = QPushButton(t("map.btn_aspect"), self.header)
        self.btn_map_settings.setToolTip(t("map.btn_aspect_tip"))
        self.btn_map_settings.setStyleSheet(self._button_style())
        self.btn_map_settings.clicked.connect(self.open_settings_dialog)
        header_layout.addWidget(self.btn_map_settings)

        # Pin / Always on top button
        self.btn_pin = QPushButton(t("map.btn_pin") if self.always_on_top else t("map.btn_normal"), self.header)
        self.btn_pin.setToolTip(t("map.btn_pin_tip"))
        self.btn_pin.setStyleSheet(self._button_style())
        self.btn_pin.clicked.connect(self.toggle_always_on_top)
        header_layout.addWidget(self.btn_pin)

        # Frameless / Card mode button
        self.btn_frameless = QPushButton(t("map.btn_card") if self.frameless else t("map.btn_window"), self.header)
        self.btn_frameless.setToolTip(t("map.btn_frameless_tip"))
        self.btn_frameless.setStyleSheet(self._button_style())
        self.btn_frameless.clicked.connect(self.toggle_frameless)
        header_layout.addWidget(self.btn_frameless)

        # Fullscreen button
        self.btn_fs = QPushButton(t("map.btn_fullscreen"), self.header)
        self.btn_fs.setToolTip(t("map.btn_fullscreen_tip"))
        self.btn_fs.setStyleSheet(self._button_style())
        self.btn_fs.clicked.connect(self.toggle_fullscreen)
        header_layout.addWidget(self.btn_fs)

        # Appearance button (custom cluster overlays refresh on change, #178)
        self.btn_appearance = QPushButton(self._appearance_label(), self.header)
        self.btn_appearance.setToolTip(t("map.btn_appearance_tip"))
        self.btn_appearance.setStyleSheet(self._button_style())
        self.btn_appearance.clicked.connect(self.cycle_appearance)
        header_layout.addWidget(self.btn_appearance)

        # Close / Hide button
        self.btn_close = QPushButton("✕", self.header)
        self.btn_close.setToolTip(t("map.btn_close_tip"))
        self.btn_close.setStyleSheet(self._button_style())
        self.btn_close.clicked.connect(self.hide)
        header_layout.addWidget(self.btn_close)

        layout.addWidget(self.header)

        # Map display canvas
        self.canvas = MapCanvas(
            self, appearance=self.appearance, background_color=self.background_color
        )
        layout.addWidget(self.canvas, stretch=1)
        self._apply_header_controls()
        self._setup_header_autohide()

        # Wheel resizing fires many events per second: debounce disk writes.
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(300)
        self._save_timer.timeout.connect(self._save_state)

    def _apply_window_flags(self):
        self.setWindowFlags(
            window_flags(frameless=self.frameless, always_on_top=self.always_on_top)
        )

    def _button_style(self) -> str:
        return compact_button_style()

    def _appearance_label(self) -> str:
        labels = {
            "system": t("map.appearance_system"),
            "day": t("map.appearance_day"),
            "night": t("map.appearance_night"),
        }
        return labels.get(self.appearance, t("map.appearance_system"))

    def _apply_header_controls(self):
        """Shows or hides each header button according to saved options."""
        enabled = {
            "show_header_aspect": getattr(self, "show_header_aspect", True),
            "show_header_pin": getattr(self, "show_header_pin", True),
            "show_header_frameless": getattr(self, "show_header_frameless", True),
            "show_header_fullscreen": getattr(self, "show_header_fullscreen", True),
            "show_header_appearance": getattr(self, "show_header_appearance", True),
        }
        for option, attr in HEADER_BUTTON_KEYS:
            button = getattr(self, attr, None)
            if button is not None:
                button.setVisible(bool(enabled.get(option, True)))

    def _setup_header_autohide(self):
        self._header_effect = QGraphicsOpacityEffect(self.header)
        self._header_effect.setOpacity(1.0)
        self.header.setGraphicsEffect(self._header_effect)

        self._header_anim = QPropertyAnimation(self._header_effect, b"opacity")
        self._header_anim.setDuration(250)
        self._header_anim.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self._header_anim.finished.connect(self._on_header_anim_finished)

        self._header_idle_timer = QTimer(self)
        self._header_idle_timer.setSingleShot(True)
        self._header_idle_timer.timeout.connect(self._fade_header_out)

        widgets = [self, self.header, self.canvas] + self.header.findChildren(QWidget)
        for widget in widgets:
            widget.setMouseTracking(True)
            widget.installEventFilter(self)

    def _on_header_anim_finished(self):
        if getattr(self, "_header_effect", None) is not None and self._header_effect.opacity() <= 0.01:
            self.header.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def _fade_header_out(self):
        if not self.auto_hide_header or self.isFullScreen() or not self.isVisible():
            return
        # Let clicks and mouse movement pass through while fading/hidden.
        self.header.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._header_anim.stop()
        self._header_anim.setStartValue(self._header_effect.opacity())
        self._header_anim.setEndValue(0.0)
        self._header_anim.start()

    def _wake_header(self):
        if not hasattr(self, "_header_effect"):
            return
        self.header.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self._header_anim.stop()
        if self._header_effect.opacity() < 1.0:
            self._header_anim.setStartValue(self._header_effect.opacity())
            self._header_anim.setEndValue(1.0)
            self._header_anim.start()
        if self.auto_hide_header and not self.isFullScreen():
            self._header_idle_timer.start(MAP_HEADER_IDLE_MS)

    def _reset_header_visible(self):
        if not hasattr(self, "_header_effect"):
            return
        self._header_anim.stop()
        self._header_idle_timer.stop()
        self._header_effect.setOpacity(1.0)
        self.header.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        if not self.isFullScreen():
            self.header.show()

    def eventFilter(self, obj, event):
        if event.type() in (
            QEvent.Type.MouseMove, QEvent.Type.HoverMove, QEvent.Type.Enter,
            QEvent.Type.MouseButtonPress, QEvent.Type.Wheel,
        ):
            self._wake_header()
        return super().eventFilter(obj, event)

    def cycle_appearance(self):
        idx = APPEARANCE_MODES.index(self.appearance) if self.appearance in APPEARANCE_MODES else 0
        self.set_appearance(APPEARANCE_MODES[(idx + 1) % len(APPEARANCE_MODES)])

    def set_appearance(self, mode: str):
        """Custom cluster overlays refresh when the CarPlay appearance changes."""
        self.appearance = mode if mode in APPEARANCE_MODES else "system"
        self.btn_appearance.setText(self._appearance_label())
        self.canvas.apply_appearance(self.appearance)
        self._save_state()

    def is_foreground(self) -> bool:
        """Foreground detection for the floating map: hidden or minimized
        windows are not foreground."""
        return self.isVisible() and not self.isMinimized()

    def showEvent(self, event):
        super().showEvent(event)
        # Repaint the retained map frame when the window returns to the
        # foreground (no new frame is required).
        self.canvas.update()
        if self._pending_fullscreen:
            self._pending_fullscreen = False
            QTimer.singleShot(0, self._apply_pending_fullscreen)
        else:
            self._wake_header()

    def hideEvent(self, event):
        if hasattr(self, "_header_idle_timer"):
            self._header_idle_timer.stop()
        super().hideEvent(event)

    def _apply_pending_fullscreen(self):
        if not self.isVisible() or self.isFullScreen():
            return
        self.showFullScreen()
        self._enter_fullscreen_state()

    def _enter_fullscreen_state(self):
        if hasattr(self, "_header_idle_timer"):
            self._header_idle_timer.stop()
        self.header.hide()
        self.btn_fs.setText(t("map.btn_fullscreen_exit"))

    def _leave_fullscreen_state(self):
        self._reset_header_visible()
        self.btn_fs.setText(t("map.btn_fullscreen"))
        self._wake_header()

    def toggle_always_on_top(self):
        self.always_on_top = not self.always_on_top
        self.btn_pin.setText(t("map.btn_pin") if self.always_on_top else t("map.btn_normal"))
        self._apply_window_flags()
        self.show()
        self._save_state()

    def toggle_frameless(self):
        self.frameless = not self.frameless
        self.btn_frameless.setText(t("map.btn_card") if self.frameless else t("map.btn_window"))
        self._apply_window_flags()
        self.show()
        self._save_state()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self._leave_fullscreen_state()
        else:
            self.showFullScreen()
            self._enter_fullscreen_state()
        self._save_state()

    def _apply_window_mode(self, mode: str):
        always_on_top, frameless, fullscreen = window_mode_flags(mode)
        self.window_mode = mode if mode in WINDOW_MODES else "pinned"
        flags_changed = (always_on_top != self.always_on_top) or (frameless != self.frameless)
        self.always_on_top = always_on_top
        self.frameless = frameless
        if flags_changed:
            self._apply_window_flags()
        self.btn_pin.setText(t("map.btn_pin") if self.always_on_top else t("map.btn_normal"))
        self.btn_frameless.setText(t("map.btn_card") if self.frameless else t("map.btn_window"))
        if fullscreen and not self.isFullScreen():
            self.showFullScreen()
            self._enter_fullscreen_state()
        elif not fullscreen and self.isFullScreen():
            self.showNormal()
            self._leave_fullscreen_state()
        elif not self.isFullScreen():
            self.show()
            if not self.auto_hide_header:
                self._reset_header_visible()

    def open_settings_dialog(self):
        dlg = MapSettingsDialog(
            current_width=self.width(),
            current_height=self.height(),
            current_aspect_ratio=self.aspect_ratio,
            current_stream_w=self.stream_width,
            current_stream_h=self.stream_height,
            lock_aspect=self.lock_aspect,
            current_window_mode=getattr(
                self, "window_mode",
                derive_window_mode(self.always_on_top, self.frameless, self.isFullScreen()),
            ),
            show_header_aspect=getattr(self, "show_header_aspect", True),
            show_header_pin=getattr(self, "show_header_pin", True),
            show_header_frameless=getattr(self, "show_header_frameless", True),
            show_header_fullscreen=getattr(self, "show_header_fullscreen", True),
            show_header_appearance=getattr(self, "show_header_appearance", True),
            auto_hide_header=getattr(self, "auto_hide_header", True),
            background_color=getattr(self, "background_color", ""),
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            res = dlg.get_values()
            w, h, ratio, name, sw, sh, lock = res[:7]
            self.stream_width = sw
            self.stream_height = sh
            self.lock_aspect = lock
            self.lock_custom_aspect = lock
            self.aspect_name = name
            self.aspect_ratio = ratio if ratio > 0 else (w / max(1, h))
            self.show_header_aspect = bool(getattr(res, "show_header_aspect", self.show_header_aspect))
            self.show_header_pin = bool(getattr(res, "show_header_pin", self.show_header_pin))
            self.show_header_frameless = bool(getattr(res, "show_header_frameless", self.show_header_frameless))
            self.show_header_fullscreen = bool(getattr(res, "show_header_fullscreen", self.show_header_fullscreen))
            self.show_header_appearance = bool(getattr(res, "show_header_appearance", self.show_header_appearance))
            self.auto_hide_header = bool(getattr(res, "auto_hide_header", self.auto_hide_header))
            self.background_color = sanitize_background_color(
                getattr(res, "background_color", self.background_color)
            )
            self.canvas.set_background_color(self.background_color)
            self._apply_header_controls()
            mode = getattr(res, "window_mode", getattr(self, "window_mode", "pinned"))
            self._apply_window_mode(mode)
            if self.auto_hide_header:
                self._wake_header()
            else:
                self._reset_header_visible()
            self.resize(w, h)
            self._save_state()

    def reload_from_settings(self):
        """Applies saved map preferences to an existing window immediately."""
        prefs = load_map_settings()
        self.stream_width = int(prefs.get("stream_width", self.stream_width))
        self.stream_height = int(prefs.get("stream_height", self.stream_height))
        self.lock_aspect = bool(prefs.get("lock_aspect", self.lock_aspect))
        self.lock_custom_aspect = self.lock_aspect
        self.aspect_name = str(prefs.get("aspect_name", self.aspect_name))
        ratio = float(prefs.get("aspect_ratio", self.aspect_ratio) or self.aspect_ratio)
        if ratio > 0:
            self.aspect_ratio = ratio
        self.appearance = str(prefs.get("appearance", self.appearance))
        if self.appearance not in APPEARANCE_MODES:
            self.appearance = "system"
        self.background_color = sanitize_background_color(prefs.get("background_color", ""))
        self.canvas.apply_appearance(self.appearance)
        self.canvas.set_background_color(self.background_color)
        self.btn_appearance.setText(self._appearance_label())

        self.show_header_aspect = bool(prefs.get("show_header_aspect", True))
        self.show_header_pin = bool(prefs.get("show_header_pin", True))
        self.show_header_frameless = bool(prefs.get("show_header_frameless", True))
        self.show_header_fullscreen = bool(prefs.get("show_header_fullscreen", True))
        self.show_header_appearance = bool(prefs.get("show_header_appearance", True))
        self.auto_hide_header = bool(prefs.get("auto_hide_header", True))
        self._apply_header_controls()

        w = int(prefs.get("width", self.width()))
        h = int(prefs.get("height", self.height()))
        mode = prefs.get("window_mode")
        if mode not in WINDOW_MODES:
            mode = derive_window_mode(
                bool(prefs.get("always_on_top", True)),
                bool(prefs.get("frameless", False)),
                bool(prefs.get("fullscreen", False)),
            )
        if self.isVisible():
            self._apply_window_mode(mode)
            self.resize(w, h)
            if self.auto_hide_header:
                self._wake_header()
            else:
                self._reset_header_visible()
        else:
            always_on_top, frameless, fullscreen = window_mode_flags(mode)
            flags_changed = (always_on_top != self.always_on_top) or (frameless != self.frameless)
            self.window_mode = mode if mode in WINDOW_MODES else "pinned"
            self.always_on_top = always_on_top
            self.frameless = frameless
            if flags_changed:
                self._apply_window_flags()
            self.btn_pin.setText(t("map.btn_pin") if self.always_on_top else t("map.btn_normal"))
            self.btn_frameless.setText(t("map.btn_card") if self.frameless else t("map.btn_window"))
            self.btn_fs.setText(t("map.btn_fullscreen"))
            self._pending_fullscreen = bool(fullscreen)
            self.resize(w, h)

    def retranslate(self):
        """Refreshes all visible texts after a language change."""
        self.setWindowTitle(t("map.window_title"))
        if hasattr(self, "lbl_title"):
            self.lbl_title.setText(t("map.title"))
        if hasattr(self, "btn_map_settings"):
            self.btn_map_settings.setText(t("map.btn_aspect"))
            self.btn_map_settings.setToolTip(t("map.btn_aspect_tip"))
        if hasattr(self, "btn_pin"):
            self.btn_pin.setText(t("map.btn_pin") if self.always_on_top else t("map.btn_normal"))
            self.btn_pin.setToolTip(t("map.btn_pin_tip"))
        if hasattr(self, "btn_frameless"):
            self.btn_frameless.setText(t("map.btn_card") if self.frameless else t("map.btn_window"))
            self.btn_frameless.setToolTip(t("map.btn_frameless_tip"))
        if hasattr(self, "btn_fs"):
            self.btn_fs.setText(
                t("map.btn_fullscreen_exit") if self.isFullScreen() else t("map.btn_fullscreen")
            )
            self.btn_fs.setToolTip(t("map.btn_fullscreen_tip"))
        if hasattr(self, "btn_appearance"):
            self.btn_appearance.setText(self._appearance_label())
            self.btn_appearance.setToolTip(t("map.btn_appearance_tip"))
        if hasattr(self, "btn_close"):
            self.btn_close.setToolTip(t("map.btn_close_tip"))
        if hasattr(self, "canvas"):
            self.canvas.retranslate()
        self.update()

    def update_map_frame(self, qimage: QImage):
        # Retained-map aspect updates: the window aspect follows the actual
        # stream geometry unless the user locked a custom aspect ratio.
        if not qimage.isNull() and qimage.height() > 0:
            if not getattr(self, "lock_custom_aspect", False):
                self.aspect_ratio = qimage.width() / qimage.height()
        self.canvas.update_frame(qimage)

    def set_status(self, text: str):
        # UI boundary: mask identifiers before they reach the painted status.
        self.canvas.set_status(scrub_text(text))

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_pos is not None and event.buttons() == Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._drag_pos is not None:
            self._drag_pos = None
            self._save_state()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.on_raise_main:
                self.on_raise_main()
            else:
                self.toggle_fullscreen()
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent):
        """Smooth resizing with mouse wheel, preserving aspect ratio without jumping."""
        delta = event.angleDelta().y()
        if delta == 0:
            return

        factor = 1.08 if delta > 0 else 0.92
        curr_w = self.width()
        new_w = int(curr_w * factor)
        new_w = max(320, min(3840, new_w))
        ratio = self.aspect_ratio if self.aspect_ratio > 0 else (self.width() / max(1, self.height()))
        new_h = int(new_w / ratio)

        # Center resize
        dx = (new_w - curr_w) // 2
        dy = (new_h - self.height()) // 2
        self.setGeometry(self.x() - dx, self.y() - dy, new_w, new_h)
        if hasattr(self, "_save_timer"):
            self._save_timer.start()
        else:
            self._save_state()
        event.accept()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_F11:
            self.toggle_fullscreen()
        elif event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.toggle_fullscreen()
        elif event.key() == Qt.Key.Key_M:
            self.hide()
        super().keyPressEvent(event)

    def closeEvent(self, event):
        self._save_state()
        super().closeEvent(event)

    def _save_state(self):
        if hasattr(self, "_save_timer"):
            self._save_timer.stop()
        mode = derive_window_mode(self.always_on_top, self.frameless, self.isFullScreen())
        self.window_mode = mode
        save_map_settings(
            x=self.x(), y=self.y(), width=self.width(), height=self.height(),
            always_on_top=self.always_on_top, frameless=self.frameless,
            appearance=self.appearance, aspect_ratio=self.aspect_ratio,
            aspect_name=getattr(self, "aspect_name", "8:3 (1600x600)"),
            stream_width=getattr(self, "stream_width", 1600),
            stream_height=getattr(self, "stream_height", 600),
            lock_aspect=getattr(self, "lock_aspect", True),
            fullscreen=self.isFullScreen(),
            window_mode=mode,
            show_header_aspect=getattr(self, "show_header_aspect", True),
            show_header_pin=getattr(self, "show_header_pin", True),
            show_header_frameless=getattr(self, "show_header_frameless", True),
            show_header_fullscreen=getattr(self, "show_header_fullscreen", True),
            show_header_appearance=getattr(self, "show_header_appearance", True),
            auto_hide_header=getattr(self, "auto_hide_header", True),
            background_color=getattr(self, "background_color", ""),
        )
