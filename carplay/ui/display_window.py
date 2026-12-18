"""
Multiplatform CarPlay Display Window built with PyQt6.
Renders decoded H.264 video at 60 FPS, captures touch/mouse events, and forwards them to the iPhone.
"""

import time
from typing import Optional, Callable
from PyQt6.QtCore import Qt, QEvent, QTimer, pyqtSignal, QPointF, QRect, QPropertyAnimation, QEasingCurve, QSize
from PyQt6.QtGui import QImage, QPainter, QColor, QFont, QKeyEvent, QKeySequence, QMouseEvent
from PyQt6.QtWidgets import (
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QLabel,
    QFrame,
    QDialog,
    QComboBox,
    QSpinBox,
    QFormLayout,
    QGridLayout,
    QMessageBox,
    QCheckBox,
    QSlider,
    QMenu,
    QLineEdit,
    QGraphicsOpacityEffect,
)
from carplay.airplay.hid import TouchContact
from carplay.utils.redact import scrub_text
from carplay.utils.paths import data_path, default_car_name
from carplay.i18n import (
    SUPPORTED_LANGUAGES, get_language, language_name, normalize_language,
    set_language, t,
)
from carplay.utils.json_store import merge_json, read_json_dict
from carplay.ui.layout import fit_card_rect, fit_video_rect
from carplay.ui.theme import (
    ui_font,
    DIALOG_STYLESHEET, MENU_STYLESHEET, collapsible_toggle_style,
    dialog_button_style, mini_button_style,
    toolbar_button_style, window_flags, load_svg_icon,
)
from carplay.airplay.resolution_scale import (
    DEFAULT_PERCENT,
    MAX_PERCENT,
    MIN_PERCENT,
    percent_label,
    resolve_scale,
    sanitize_percent,
)

SETTINGS_FILE = data_path("carplay_settings.json")
SETTINGS_DIALOG_WIDTH = 470


def sanitize_volume(value, default: int = 100) -> int:
    """Clamps a local playback volume percentage to 0..100."""
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return default


SHORTCUT_ACTIONS = (
    ("home", "shortcut.home", "H"),
    ("siri", "shortcut.siri", "Space"),
    ("audio", "shortcut.audio", "A"),
    ("maps", "shortcut.maps", "M"),
    ("settings", "shortcut.settings", "S"),
    ("fullscreen", "shortcut.fullscreen", "F11"),
    ("up", "shortcut.up", "Up"),
    ("down", "shortcut.down", "Down"),
    ("left", "shortcut.left", "Left"),
    ("right", "shortcut.right", "Right"),
    ("select", "shortcut.select", "Return"),
    ("back", "shortcut.back", "Esc"),
)
DEFAULT_SHORTCUTS = {action_id: default for action_id, _label, default in SHORTCUT_ACTIONS}

_SHORTCUT_DISPLAY = {
    "Return": "Enter",
    "Escape": "Esc",
    "Up": "↑",
    "Down": "↓",
    "Left": "←",
    "Right": "→",
}

_MODIFIER_KEYS = {
    Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt,
    Qt.Key.Key_Meta, Qt.Key.Key_AltGr,
}


def sanitize_shortcuts(value) -> dict:
    """Returns a complete action -> QKeySequence portable-text mapping."""
    source = value if isinstance(value, dict) else {}
    result = {}
    for action_id, _label, default in SHORTCUT_ACTIONS:
        raw = source.get(action_id)
        sequence = raw.strip() if isinstance(raw, str) else ""
        if sequence:
            try:
                parsed = QKeySequence(sequence)
                sequence = (
                    parsed.toString(QKeySequence.SequenceFormat.PortableText)
                    if not parsed.isEmpty() else ""
                )
            except Exception:
                sequence = ""
        result[action_id] = sequence or default
    return result


def shortcut_from_event(event: QKeyEvent) -> str:
    """Portable text for a key press, ignoring lone modifier keys."""
    if event.key() in _MODIFIER_KEYS:
        return ""
    sequence = QKeySequence(event.keyCombination()).toString(
        QKeySequence.SequenceFormat.PortableText
    )
    if sequence == "Enter":
        return "Return"
    if sequence.endswith("+Enter"):
        return sequence[:-5] + "Return"
    return sequence


def shortcut_display_text(sequence: str) -> str:
    if sequence == "Space":
        return t("shortcut.space")
    return _SHORTCUT_DISPLAY.get(sequence, sequence)


def sanitize_remote_port(value, default: int = 8765) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return default
    return port if 1 <= port <= 65535 else default


def sanitize_remote_token(value) -> str:
    return str(value or "").strip()[:256]


DEFAULT_USER_SETTINGS = {
    "width": 1280,
    "height": 720,
    "fps": 60,
    "bitrate_kbps": 0,
    "low_latency": True,
    "resolution_percent": DEFAULT_PERCENT,
    "frameless": False,
    "aspect_mode": "fit",
    "hw_accel": False,
    "fullscreen": False,
    "wifi_ssid": default_car_name(),
    "wifi_password": "carplay1234",
    "wifi_channel": 0,
    "wifi_interface": "auto",
    "auto_hotspot": True,
    "iphone_bt_address": "",
    "audio_output": "system",
    "microphone_enabled": True,
    "microphone_input": "system",
    "music_volume": 100,
    "app_volume": 100,
    "shortcuts": dict(DEFAULT_SHORTCUTS),
    "remote_enabled": True,
    "remote_port": 8765,
    "remote_token": "",
    "language": "en",
    "show_fps": True,
}


class SettingsResult(tuple):
    """6-tuple compatible container carrying extra display and audio attributes."""
    def __new__(cls, w, h, fps, bitrate, low_latency, resolution_percent, aspect_mode="fit", hw_accel=False, wifi_channel=0, audio_output="system", microphone_enabled=True, microphone_input="system", music_volume=100, app_volume=100, shortcuts=None, remote_enabled=True, remote_port=8765, remote_token="", language="en", show_fps=True):
        obj = super().__new__(cls, (w, h, fps, bitrate, low_latency, resolution_percent))
        obj.aspect_mode = aspect_mode
        obj.hw_accel = hw_accel
        obj.wifi_channel = wifi_channel
        obj.audio_output = audio_output
        obj.microphone_enabled = bool(microphone_enabled)
        obj.microphone_input = str(microphone_input or "system")
        obj.music_volume = sanitize_volume(music_volume)
        obj.app_volume = sanitize_volume(app_volume)
        obj.shortcuts = sanitize_shortcuts(shortcuts)
        obj.remote_enabled = bool(remote_enabled)
        obj.remote_port = sanitize_remote_port(remote_port)
        obj.remote_token = sanitize_remote_token(remote_token)
        obj.language = normalize_language(language)
        obj.show_fps = bool(show_fps)
        return obj


class ShortcutCaptureButton(QPushButton):
    """Button that captures the next key press as a shortcut."""

    shortcutCaptured = pyqtSignal(str)

    def __init__(self, shortcut: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("shortcutButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(96)
        self.setToolTip(t("shortcut.click_tip"))
        self._shortcut = shortcut or ""
        self._capturing = False
        self.clicked.connect(self._toggle_capture)
        self._refresh_text()

    def shortcut(self) -> str:
        return self._shortcut

    def set_shortcut(self, shortcut: str):
        self._shortcut = shortcut or ""
        if not self._capturing:
            self._refresh_text()

    def _refresh_text(self):
        self.setText(shortcut_display_text(self._shortcut) if self._shortcut else t("shortcut.none"))

    def _toggle_capture(self):
        if self._capturing:
            self._finish_capture(None)
            return
        self._capturing = True
        self.setText(t("shortcut.press_key"))
        self.setFocus(Qt.FocusReason.MouseFocusReason)

    def _finish_capture(self, shortcut):
        self._capturing = False
        if shortcut:
            # Emit before updating so a duplicate handler can swap old values.
            self.shortcutCaptured.emit(shortcut)
            self._shortcut = shortcut
        self._refresh_text()

    def keyPressEvent(self, event: QKeyEvent):
        if self._capturing:
            sequence = shortcut_from_event(event)
            if sequence:
                self._finish_capture(sequence)
            event.accept()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event):
        if self._capturing:
            self._finish_capture(None)
        super().focusOutEvent(event)


def detect_screen_resolution() -> tuple[int, int]:
    """Detects primary screen geometry, ensuring even dimensions for H.264."""
    try:
        from PyQt6.QtWidgets import QApplication
        import sys
        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv)
        screen = app.primaryScreen()
        if screen is not None:
            geom = screen.geometry()
            w, h = geom.width(), geom.height()
            if w > 0 and h > 0:
                return (w - (w % 2), h - (h % 2))
    except Exception:
        pass
    return (1280, 720)


def load_user_settings() -> dict:
    """Reads saved preferences, falling back to defaults on any unreadable value."""
    data = read_json_dict(SETTINGS_FILE)
    if data:
        try:
            wifi_channel = int(data.get("wifi_channel", 0) or 0)
            return {
                "width": int(data.get("width", 1280)),
                "height": int(data.get("height", 720)),
                "fps": int(data.get("fps", 60)),
                "bitrate_kbps": int(data.get("bitrate_kbps", 0)),
                "low_latency": bool(data.get("low_latency", True)),
                # Legacy saved values remain compatible: missing or odd
                # values fall back to the shared integer 30..160 limits.
                "resolution_percent": sanitize_percent(data.get("resolution_percent", DEFAULT_PERCENT)),
                "frameless": bool(data.get("frameless", False)),
                "aspect_mode": str(data.get("aspect_mode", "fit")),
                "hw_accel": bool(data.get("hw_accel", False)),
                "fullscreen": bool(data.get("fullscreen", False)),
                "wifi_ssid": str(data.get("wifi_ssid") or default_car_name()),
                "wifi_password": str(data.get("wifi_password", "carplay1234")),
                "wifi_channel": wifi_channel if wifi_channel == 0 or wifi_channel > 14 else 0,
                "wifi_interface": str(data.get("wifi_interface", "auto")),
                "auto_hotspot": bool(data.get("auto_hotspot", True)),
                "iphone_bt_address": str(data.get("iphone_bt_address") or ""),
                "audio_output": str(data.get("audio_output") or "system"),
                "microphone_enabled": bool(data.get("microphone_enabled", True)),
                "microphone_input": str(data.get("microphone_input") or "system"),
                "music_volume": sanitize_volume(data.get("music_volume", 100)),
                "app_volume": sanitize_volume(data.get("app_volume", 100)),
                "shortcuts": sanitize_shortcuts(data.get("shortcuts")),
                "remote_enabled": bool(data.get("remote_enabled", True)),
                "remote_port": sanitize_remote_port(data.get("remote_port", 8765)),
                "remote_token": sanitize_remote_token(data.get("remote_token", "")),
                "language": normalize_language(data.get("language", "en")),
                "show_fps": bool(data.get("show_fps", True)),
            }
        except (TypeError, ValueError):
            pass
    defaults = dict(DEFAULT_USER_SETTINGS)
    defaults["shortcuts"] = dict(DEFAULT_SHORTCUTS)
    return defaults


def save_user_settings(
    width: int,
    height: int,
    fps: int,
    bitrate_kbps: int = 0,
    low_latency: bool = True,
    resolution_percent: int = DEFAULT_PERCENT,
    frameless: bool = False,
    aspect_mode: str = "fit",
    hw_accel: bool = False,
    fullscreen: bool = False,
    wifi_ssid: str = "CarPlay-Linux",
    wifi_password: str = "carplay1234",
    wifi_channel: int = 0,
    wifi_interface: str = "auto",
    auto_hotspot: bool = True,
    audio_output: str = "system",
    microphone_enabled: bool = True,
    microphone_input: str = "system",
    music_volume: int = 100,
    app_volume: int = 100,
    iphone_bt_address: str = "",
    shortcuts: Optional[dict] = None,
    remote_enabled: bool = True,
    remote_port: int = 8765,
    remote_token: str = "",
    language: Optional[str] = None,
    show_fps: bool = True,
):
    payload = {
        "width": width,
        "height": height,
        "fps": fps,
        "bitrate_kbps": bitrate_kbps,
        "low_latency": low_latency,
        "resolution_percent": sanitize_percent(resolution_percent),
        "frameless": frameless,
        "aspect_mode": aspect_mode,
        "hw_accel": hw_accel,
        "fullscreen": fullscreen,
        "wifi_ssid": wifi_ssid,
        "wifi_password": wifi_password,
        "wifi_channel": wifi_channel,
        "wifi_interface": wifi_interface,
        "auto_hotspot": auto_hotspot,
        "audio_output": audio_output,
        "microphone_enabled": bool(microphone_enabled),
        "microphone_input": microphone_input or "system",
        "music_volume": sanitize_volume(music_volume),
        "app_volume": sanitize_volume(app_volume),
        "iphone_bt_address": iphone_bt_address,
        "shortcuts": sanitize_shortcuts(shortcuts),
        "remote_enabled": bool(remote_enabled),
        "remote_port": sanitize_remote_port(remote_port),
        "remote_token": sanitize_remote_token(remote_token),
        "show_fps": bool(show_fps),
    }
    if language is not None:
        payload["language"] = normalize_language(language)
    saved = merge_json(SETTINGS_FILE, payload)
    if not saved:
        print(f"[Settings] Error guardando {SETTINGS_FILE}")


class SettingsDialog(QDialog):
    """Configuration dialog for CarPlay resolution, FPS, bitrate, and codec parameters."""

    # Audio settings are local; emitting them while the dialog is open lets the
    # window apply them without waiting for Guardar.
    audio_preview_changed = pyqtSignal(int, int, str)

    def __init__(
        self,
        current_width: int,
        current_height: int,
        current_fps: int,
        current_bitrate: int = 0,
        current_low_latency: bool = True,
        current_resolution_percent: int = DEFAULT_PERCENT,
        current_aspect_mode: str = "fit",
        current_hw_accel: bool = False,
        current_wifi_channel: int = 0,
        current_audio_output: str = "system",
        current_microphone_enabled: bool = True,
        current_microphone_input: str = "system",
        current_music_volume: int = 100,
        current_app_volume: int = 100,
        current_shortcuts: Optional[dict] = None,
        current_remote_enabled: bool = True,
        current_remote_port: int = 8765,
        current_remote_token: str = "",
        current_language: Optional[str] = None,
        current_show_fps: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(t("settings.title"))
        # Ensure dialog always stays on top and is treated as a top-level modal dialog,
        # preventing it from getting hidden or minimized behind parent window
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setFixedWidth(SETTINGS_DIALOG_WIDTH)
        self.setStyleSheet(DIALOG_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)

        title = QLabel(t("settings.title"), self)
        title.setStyleSheet("font-size: 15px; font-weight: 600; color: #ededed;")
        layout.addWidget(title)

        # Sección General colapsable (expandida por defecto)
        self.btn_general_toggle = QPushButton(t("settings.general_hide"), self)
        self.btn_general_toggle.setCheckable(True)
        self.btn_general_toggle.setChecked(True)
        self.btn_general_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_general_toggle.setStyleSheet(collapsible_toggle_style())

        self.general_container = QWidget(self)
        self.general_container.setVisible(True)
        form = QFormLayout(self.general_container)
        form.setContentsMargins(0, 4, 0, 4)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(8)

        # Preset selector
        self.preset_combo = QComboBox(self)
        screen_w, screen_h = detect_screen_resolution()
        self.presets = [
            ("1280 × 720 (720p)", 1280, 720),
            ("1920 × 1080 (1080p)", 1920, 1080),
            (t("settings.display_preset", w=screen_w, h=screen_h), screen_w, screen_h),
            ("1024 × 600", 1024, 600),
            ("800 × 480", 800, 480),
            (t("settings.custom"), None, None),
        ]
        for name, _, _ in self.presets:
            self.preset_combo.addItem(name)

        form.addRow(t("settings.resolution"), self.preset_combo)

        # Custom width and height (side-by-side separated by 'X')
        res_custom_row = QHBoxLayout()
        res_custom_row.setSpacing(8)

        self.spin_width = QSpinBox(self)
        self.spin_width.setRange(640, 3840)
        self.spin_width.setSingleStep(10)
        self.spin_width.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin_width.setValue(current_width)
        res_custom_row.addWidget(self.spin_width, stretch=1)

        x_label = QLabel("×", self)
        x_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        x_label.setStyleSheet("color: #737373; font-size: 12px; padding: 0 2px;")
        res_custom_row.addWidget(x_label)

        self.spin_height = QSpinBox(self)
        self.spin_height.setRange(480, 2160)
        self.spin_height.setSingleStep(10)
        self.spin_height.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin_height.setValue(current_height)
        res_custom_row.addWidget(self.spin_height, stretch=1)

        form.addRow(t("settings.size_px"), res_custom_row)

        # Screen Aspect Ratio / Fit mode
        self.aspect_combo = QComboBox(self)
        self.aspect_combo.addItem(t("settings.aspect_fit"), "fit")
        self.aspect_combo.addItem(t("settings.aspect_fill"), "fill")
        if current_aspect_mode == "fill":
            self.aspect_combo.setCurrentIndex(1)
        else:
            self.aspect_combo.setCurrentIndex(0)
        form.addRow(t("settings.video_fit"), self.aspect_combo)

        # Custom resolution scale: integer percentages 30..160, shared limits,
        # with the 160% endpoint labelled 160% (1.6x) (#179, #230).
        scale_row = QHBoxLayout()
        scale_row.setSpacing(10)
        self.scale_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.scale_slider.setRange(MIN_PERCENT, MAX_PERCENT)
        self.scale_slider.setValue(sanitize_percent(current_resolution_percent))
        self.scale_slider.setSingleStep(1)
        self.scale_label = QLabel(percent_label(self.scale_slider.value()), self)
        self.scale_label.setMinimumWidth(96)
        self.scale_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.scale_slider.valueChanged.connect(
            lambda value: self.scale_label.setText(percent_label(value))
        )
        scale_row.addWidget(self.scale_slider, stretch=1)
        scale_row.addWidget(self.scale_label)
        scale_wrap = QHBoxLayout()
        scale_wrap.addLayout(scale_row)
        form.addRow(t("settings.scale"), scale_wrap)

        # FPS counter overlay toggle
        self.show_fps_check = QCheckBox(t("settings.show_fps_show"), self)
        self.show_fps_check.setChecked(bool(current_show_fps))
        self.show_fps_check.setToolTip(t("settings.show_fps_tip"))
        form.addRow(t("settings.show_fps"), self.show_fps_check)

        # Select matching preset or Custom
        matched_idx = len(self.presets) - 1
        for idx, (_, pw, ph) in enumerate(self.presets):
            if pw == current_width and ph == current_height:
                matched_idx = idx
                break
        self.preset_combo.setCurrentIndex(matched_idx)
        self._update_spins_enabled(matched_idx)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)

        # Audio output. "system" keeps the OS default (Linux unchanged); a
        # named device is persisted and resolved again on the next stream.
        self.audio_output_combo = QComboBox(self)
        self.audio_output_combo.addItem(t("settings.system"), "system")
        try:
            from carplay.airplay.audio_receiver import list_output_devices

            for device_name in list_output_devices():
                self.audio_output_combo.addItem(device_name, device_name)
        except Exception:
            pass
        matched_audio_idx = 0
        for index in range(self.audio_output_combo.count()):
            if self.audio_output_combo.itemData(index) == current_audio_output:
                matched_audio_idx = index
                break
        else:
            # Keep a saved device selectable while it is unplugged; otherwise
            # a live volume preview would silently overwrite it with "system".
            if current_audio_output and current_audio_output != "system":
                self.audio_output_combo.addItem(
                    t("settings.unavailable", name=current_audio_output),
                    current_audio_output,
                )
                matched_audio_idx = self.audio_output_combo.count() - 1
        self.audio_output_combo.setCurrentIndex(matched_audio_idx)
        form.addRow(t("settings.audio_output"), self.audio_output_combo)

        # Local gains: CarPlay delivers the media/music stream and app/voice
        # streams separately, so each receiver can be attenuated on its own.
        self.music_volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.music_volume_slider.setRange(0, 100)
        self.music_volume_slider.setValue(sanitize_volume(current_music_volume))
        self.music_volume_slider.setToolTip(t("settings.music_volume_tip"))
        self.music_volume_label = QLabel(
            f"{self.music_volume_slider.value()}%", self
        )
        self.music_volume_label.setMinimumWidth(40)
        self.music_volume_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.music_volume_slider.valueChanged.connect(
            lambda value: self.music_volume_label.setText(f"{value}%")
        )
        music_volume_row = QHBoxLayout()
        music_volume_row.setSpacing(10)
        music_volume_row.addWidget(self.music_volume_slider, stretch=1)
        music_volume_row.addWidget(self.music_volume_label)
        form.addRow(t("settings.music_volume"), music_volume_row)

        self.app_volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.app_volume_slider.setRange(0, 100)
        self.app_volume_slider.setValue(sanitize_volume(current_app_volume))
        self.app_volume_slider.setToolTip(t("settings.app_volume_tip"))
        self.app_volume_label = QLabel(f"{self.app_volume_slider.value()}%", self)
        self.app_volume_label.setMinimumWidth(40)
        self.app_volume_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.app_volume_slider.valueChanged.connect(
            lambda value: self.app_volume_label.setText(f"{value}%")
        )
        app_volume_row = QHBoxLayout()
        app_volume_row.setSpacing(10)
        app_volume_row.addWidget(self.app_volume_slider, stretch=1)
        app_volume_row.addWidget(self.app_volume_label)
        form.addRow(t("settings.app_volume"), app_volume_row)

        # Microphone uplink (Siri, calls and app voice notes). The iPhone only
        # sees audioInputFormats while this is enabled; the selected input is
        # resolved again at every stream, so unplugging a USB mic falls back to
        # the system default instead of breaking capture.
        self.microphone_check = QCheckBox(t("settings.microphone_enable"), self)
        self.microphone_check.setToolTip(t("settings.microphone_tip"))
        self.microphone_check.setChecked(bool(current_microphone_enabled))
        form.addRow(t("settings.microphone"), self.microphone_check)

        self.microphone_input_combo = QComboBox(self)
        self.microphone_input_combo.addItem(t("settings.system"), "system")
        try:
            from carplay.airplay.microphone import list_input_devices

            for device_name in list_input_devices():
                self.microphone_input_combo.addItem(device_name, device_name)
        except Exception:
            pass
        matched_mic_idx = 0
        for index in range(self.microphone_input_combo.count()):
            if self.microphone_input_combo.itemData(index) == current_microphone_input:
                matched_mic_idx = index
                break
        else:
            # Keep a saved device selectable while it is unplugged instead of
            # silently replacing it with the system default on the next save.
            if current_microphone_input and current_microphone_input != "system":
                self.microphone_input_combo.addItem(
                    t("settings.unavailable", name=current_microphone_input),
                    current_microphone_input,
                )
                matched_mic_idx = self.microphone_input_combo.count() - 1
        self.microphone_input_combo.setCurrentIndex(matched_mic_idx)
        self.microphone_input_combo.setEnabled(bool(current_microphone_enabled))
        self.microphone_check.toggled.connect(
            self.microphone_input_combo.setEnabled
        )
        form.addRow(t("settings.microphone_input"), self.microphone_input_combo)

        # Language selector (applies to all UI text)
        self.language_combo = QComboBox(self)
        active_language = normalize_language(
            current_language if current_language is not None else get_language()
        )
        for code in SUPPORTED_LANGUAGES:
            self.language_combo.addItem(language_name(code), code)
        lang_idx = self.language_combo.findData(active_language)
        self.language_combo.setCurrentIndex(max(0, lang_idx))
        form.addRow(t("language.label"), self.language_combo)

        layout.addWidget(self.btn_general_toggle)
        layout.addWidget(self.general_container)

        # Apartado Avanzado colapsable (Tasa de refresco, Bitrate de video, Decodificador, Canal Wi-Fi)
        self.btn_advanced_toggle = QPushButton(t("settings.advanced_expand"), self)
        self.btn_advanced_toggle.setCheckable(True)
        self.btn_advanced_toggle.setChecked(False)
        self.btn_advanced_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_advanced_toggle.setStyleSheet(collapsible_toggle_style())

        self.advanced_container = QWidget(self)
        self.advanced_container.setVisible(False)
        advanced_form = QFormLayout(self.advanced_container)
        advanced_form.setContentsMargins(0, 4, 0, 4)
        advanced_form.setHorizontalSpacing(14)
        advanced_form.setVerticalSpacing(8)

        # FPS selector
        self.fps_combo = QComboBox(self)
        self.fps_combo.addItem("60 FPS", 60)
        self.fps_combo.addItem("30 FPS", 30)
        if current_fps == 30:
            self.fps_combo.setCurrentIndex(1)
        else:
            self.fps_combo.setCurrentIndex(0)
        advanced_form.addRow(t("settings.fps"), self.fps_combo)

        # Bitrate selector
        self.bitrate_combo = QComboBox(self)
        self.bitrate_combo.addItem(t("settings.bitrate_auto"), 0)
        self.bitrate_combo.addItem(t("settings.bitrate_high"), 15000)
        self.bitrate_combo.addItem(t("settings.bitrate_medium"), 8000)
        self.bitrate_combo.addItem(t("settings.bitrate_low"), 4000)
        for i in range(self.bitrate_combo.count()):
            if self.bitrate_combo.itemData(i) == current_bitrate:
                self.bitrate_combo.setCurrentIndex(i)
                break
        advanced_form.addRow(t("settings.bitrate"), self.bitrate_combo)

        # Codec / Hardware acceleration mode
        self.codec_combo = QComboBox(self)
        self.codec_combo.addItem(t("settings.codec_cpu_low"), "cpu_low")
        self.codec_combo.addItem(t("settings.codec_cpu_std"), "cpu_std")
        self.codec_combo.addItem(t("settings.codec_gpu"), "gpu")
        if current_hw_accel:
            self.codec_combo.setCurrentIndex(2)
        elif not current_low_latency:
            self.codec_combo.setCurrentIndex(1)
        else:
            self.codec_combo.setCurrentIndex(0)
        advanced_form.addRow(t("settings.decoder"), self.codec_combo)

        # Wi-Fi Hotspot Channel selector (Strictly 5 GHz for CarPlay)
        self.wifi_channel_combo = QComboBox(self)
        self.wifi_channels = [(t("settings.wifi_channel_auto"), 0)]
        self.wifi_channels += [
            (t("settings.wifi_channel_n", channel=channel), channel)
            for channel in (48, 149, 100, 44, 40, 36, 104, 108, 112, 153, 157, 161)
        ]
        matched_ch_idx = 0
        for idx, (label, ch_val) in enumerate(self.wifi_channels):
            self.wifi_channel_combo.addItem(label, ch_val)
            if ch_val == current_wifi_channel:
                matched_ch_idx = idx
        self.wifi_channel_combo.setCurrentIndex(matched_ch_idx)
        advanced_form.addRow(t("settings.wifi_channel"), self.wifi_channel_combo)

        # Remote web panel startup defaults (applied on next app start).
        self.remote_check = QCheckBox(t("settings.remote_enabled"), self)
        self.remote_check.setChecked(bool(current_remote_enabled))
        self.remote_check.setToolTip(t("settings.remote_enabled_tip"))
        advanced_form.addRow(t("settings.web_panel"), self.remote_check)

        self.remote_port_spin = QSpinBox(self)
        self.remote_port_spin.setRange(1, 65535)
        self.remote_port_spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.remote_port_spin.setValue(sanitize_remote_port(current_remote_port))
        self.remote_port_spin.setToolTip(t("settings.remote_port_tip"))
        advanced_form.addRow(t("settings.remote_port"), self.remote_port_spin)

        self.remote_token_edit = QLineEdit(self)
        self.remote_token_edit.setText(sanitize_remote_token(current_remote_token))
        self.remote_token_edit.setPlaceholderText(t("settings.remote_token_placeholder"))
        self.remote_token_edit.setMaxLength(256)
        self.remote_token_edit.setToolTip(t("settings.remote_token_tip"))
        advanced_form.addRow(t("settings.remote_token"), self.remote_token_edit)

        self.remote_port_spin.setEnabled(bool(current_remote_enabled))
        self.remote_token_edit.setEnabled(bool(current_remote_enabled))
        self.remote_check.toggled.connect(self.remote_port_spin.setEnabled)
        self.remote_check.toggled.connect(self.remote_token_edit.setEnabled)

        remote_note = QLabel(t("settings.remote_note"), self)
        remote_note.setWordWrap(True)
        remote_note.setStyleSheet("color: #737373; font-size: 11px;")
        advanced_form.addRow("", remote_note)

        layout.addWidget(self.btn_advanced_toggle)
        layout.addWidget(self.advanced_container)

        # Sección Asignación de teclas colapsable
        self.btn_shortcuts_toggle = QPushButton(t("settings.shortcuts_expand"), self)
        self.btn_shortcuts_toggle.setCheckable(True)
        self.btn_shortcuts_toggle.setChecked(False)
        self.btn_shortcuts_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_shortcuts_toggle.setStyleSheet(collapsible_toggle_style())

        self.shortcuts_container = QWidget(self)
        self.shortcuts_container.setVisible(False)
        shortcuts_form = QGridLayout(self.shortcuts_container)
        shortcuts_form.setContentsMargins(0, 4, 0, 4)
        shortcuts_form.setHorizontalSpacing(8)
        shortcuts_form.setVerticalSpacing(5)
        shortcuts_form.setColumnStretch(1, 1)
        shortcuts_form.setColumnStretch(3, 1)
        shortcuts_source = sanitize_shortcuts(current_shortcuts)
        self.shortcut_buttons = {}
        for index, (action_id, label_key, _default) in enumerate(SHORTCUT_ACTIONS):
            button = ShortcutCaptureButton(shortcuts_source[action_id], self)
            button.shortcutCaptured.connect(
                lambda sequence, a=action_id: self._on_shortcut_captured(a, sequence)
            )
            self.shortcut_buttons[action_id] = button
            row = index // 2
            col = (index % 2) * 2
            shortcuts_form.addWidget(QLabel(t(label_key), self.shortcuts_container), row, col)
            shortcuts_form.addWidget(button, row, col + 1)

        self.btn_shortcuts_reset = QPushButton(t("settings.reset_shortcuts"), self)
        self.btn_shortcuts_reset.setStyleSheet(dialog_button_style(False))
        self.btn_shortcuts_reset.clicked.connect(self._reset_shortcuts)
        shortcuts_form.addWidget(
            self.btn_shortcuts_reset, len(SHORTCUT_ACTIONS) // 2, 0, 1, 2
        )

        layout.addWidget(self.btn_shortcuts_toggle)
        layout.addWidget(self.shortcuts_container)

        # Acordeón: al expandir una sección se colapsa la anterior
        accordion_sections = [
            (
                self.btn_general_toggle,
                self.general_container,
                t("settings.general_expand"),
                t("settings.general_hide"),
            ),
            (
                self.btn_advanced_toggle,
                self.advanced_container,
                t("settings.advanced_expand"),
                t("settings.advanced_hide"),
            ),
            (
                self.btn_shortcuts_toggle,
                self.shortcuts_container,
                t("settings.shortcuts_expand"),
                t("settings.shortcuts_hide"),
            ),
        ]

        def _make_section_toggle(btn, container, expand_label, collapse_label):
            def _on_toggle(checked: bool):
                container.setVisible(checked)
                btn.setText(collapse_label if checked else expand_label)
                if checked:
                    for other_btn, _, _, _ in accordion_sections:
                        if other_btn is not btn and other_btn.isChecked():
                            other_btn.setChecked(False)
                self.adjustSize()

            return _on_toggle

        for btn, container, expand_label, collapse_label in accordion_sections:
            btn.toggled.connect(
                _make_section_toggle(btn, container, expand_label, collapse_label)
            )

        # Live audio preview: debounced so dragging a slider does not write the
        # settings file or touch every active receiver for every integer step.
        self._audio_preview_dirty = False
        self._audio_preview_timer = QTimer(self)
        self._audio_preview_timer.setSingleShot(True)
        self._audio_preview_timer.setInterval(120)
        self._audio_preview_timer.timeout.connect(self._emit_audio_preview)
        self.music_volume_slider.valueChanged.connect(self._schedule_audio_preview)
        self.app_volume_slider.valueChanged.connect(self._schedule_audio_preview)
        self.audio_output_combo.currentIndexChanged.connect(
            self._schedule_audio_preview
        )
        self.finished.connect(lambda _result: self._flush_audio_preview())

        # Extra map settings button
        self.btn_map_cfg = QPushButton(t("settings.map_window_btn"), self)
        self.btn_map_cfg.setStyleSheet(dialog_button_style(False))
        self.btn_map_cfg.clicked.connect(self._open_map_settings)
        layout.addWidget(self.btn_map_cfg)

        # Info note
        info_lbl = QLabel(
            t("settings.info"),
            self,
        )
        info_lbl.setWordWrap(True)
        info_lbl.setStyleSheet("color: #737373; font-size: 11px;")
        layout.addWidget(info_lbl)

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)
        btn_layout.addStretch(1)

        self.btn_cancel = QPushButton(t("settings.cancel"), self)
        self.btn_cancel.setStyleSheet(dialog_button_style(False))
        self.btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(self.btn_cancel)

        self.btn_save = QPushButton(t("settings.save"), self)
        self.btn_save.setStyleSheet(dialog_button_style(True))
        self.btn_save.clicked.connect(self.accept)
        btn_layout.addWidget(self.btn_save)

        layout.addLayout(btn_layout)

    def _schedule_audio_preview(self, *_args):
        self._audio_preview_dirty = True
        self._audio_preview_timer.start()

    def _emit_audio_preview(self):
        if not self._audio_preview_dirty:
            return
        self._audio_preview_dirty = False
        values = self.get_values()
        self.audio_preview_changed.emit(
            values.music_volume, values.app_volume, values.audio_output
        )

    def _flush_audio_preview(self):
        """Applies a pending slider change when the dialog closes."""
        self._audio_preview_timer.stop()
        self._emit_audio_preview()

    def _on_shortcut_captured(self, action_id: str, sequence: str):
        current = self.shortcut_buttons.get(action_id)
        if current is None:
            return
        previous = current.shortcut()
        for other_id, other in self.shortcut_buttons.items():
            if other_id != action_id and other.shortcut() == sequence:
                other.set_shortcut(previous or DEFAULT_SHORTCUTS.get(other_id, ""))
                break

    def _reset_shortcuts(self):
        for action_id, button in self.shortcut_buttons.items():
            button.set_shortcut(DEFAULT_SHORTCUTS.get(action_id, ""))

    def _open_map_settings(self):
        from carplay.ui.map_window import open_map_settings_dialog

        try:
            open_map_settings_dialog(self)
        except Exception as e:
            print(f"[Settings] Error abriendo ajustes de mapa: {e}")

    def _on_preset_changed(self, index: int):
        self._update_spins_enabled(index)
        _, w, h = self.presets[index]
        if w is not None and h is not None:
            self.spin_width.setValue(w)
            self.spin_height.setValue(h)

    def _update_spins_enabled(self, index: int):
        is_custom = (index == len(self.presets) - 1)
        self.spin_width.setEnabled(is_custom)
        self.spin_height.setEnabled(is_custom)

    def get_values(self):
        w = self.spin_width.value()
        h = self.spin_height.value()
        fps = self.fps_combo.currentData() or 60
        bitrate = self.bitrate_combo.currentData() or 0
        codec_val = self.codec_combo.currentData()
        if codec_val == "gpu":
            low_latency = True
            hw_accel = True
        elif codec_val == "cpu_std":
            low_latency = False
            hw_accel = False
        elif codec_val is False:
            low_latency = False
            hw_accel = False
        else:
            low_latency = True
            hw_accel = False
        resolution_percent = int(self.scale_slider.value())
        aspect_mode = self.aspect_combo.currentData() or "fit"
        wifi_channel = int(self.wifi_channel_combo.currentData() if self.wifi_channel_combo.currentData() is not None else 0)
        audio_output = str(self.audio_output_combo.currentData() or "system")
        microphone_enabled = bool(self.microphone_check.isChecked())
        microphone_input = str(
            self.microphone_input_combo.currentData() or "system"
        )
        music_volume = int(self.music_volume_slider.value())
        app_volume = int(self.app_volume_slider.value())
        shortcuts = {
            action_id: button.shortcut()
            for action_id, button in self.shortcut_buttons.items()
        }
        remote_enabled = bool(self.remote_check.isChecked())
        remote_port = sanitize_remote_port(self.remote_port_spin.value())
        remote_token = sanitize_remote_token(self.remote_token_edit.text())
        language = normalize_language(self.language_combo.currentData())
        show_fps = bool(self.show_fps_check.isChecked())
        return SettingsResult(
            w, h, fps, bitrate, low_latency, resolution_percent, aspect_mode,
            hw_accel, wifi_channel, audio_output, microphone_enabled,
            microphone_input, music_volume, app_volume, shortcuts=shortcuts,
            remote_enabled=remote_enabled, remote_port=remote_port,
            remote_token=remote_token, language=language, show_fps=show_fps,
        )


class MediaIconButton(QPushButton):
    """Button displaying an SVG icon while maintaining media state for text()."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._state_text = ""

    def setText(self, text: str):
        self._state_text = text
        super().setText("")

    def text(self) -> str:
        return self._state_text


class VideoCanvas(QWidget):
    touch_event_signal = pyqtSignal(list)

    # Mouse-move touch reports are coalesced to this rate (latest wins)
    TOUCH_MOVE_INTERVAL = 1.0 / 60.0

    def __init__(self, parent=None, aspect_mode: str = "fit"):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.current_image: Optional[QImage] = None
        self._target_rect: QRect = QRect()
        self.aspect_mode = aspect_mode  # "fill" (100% screen, no black bars) or "fit" (letterbox)
        self.mouse_pressed = False
        self.fps = 0
        self._frame_count = 0
        self._last_fps_time = time.time()
        self._last_touch_send = 0.0
        self._custom_status = False
        self.status_text = t("canvas.waiting")
        self.show_fps = True
        self._badge_font = ui_font(9)

    def set_show_fps(self, show: bool):
        self.show_fps = bool(show)
        self.update()

    def set_aspect_mode(self, mode: str):
        self.aspect_mode = mode
        self._recalc_target_rect()
        self.update()

    def _recalc_target_rect(self):
        image = self.current_image
        if image is None or image.isNull():
            self._target_rect = self.rect()
            return
        self._target_rect = fit_video_rect(
            self.width(), self.height(), image.width(), image.height(), self.aspect_mode
        )

    def contextMenuEvent(self, event):
        parent_window = self.window()
        if hasattr(parent_window, "_show_canvas_context_menu"):
            parent_window._show_canvas_context_menu(event.globalPos())
        else:
            super().contextMenuEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._recalc_target_rect()

    def update_frame(self, qimage: QImage):
        old_size = self.current_image.size() if self.current_image is not None else None
        # Keep the QImage and paint it directly: avoids a per-frame full-frame
        # QPixmap conversion on the GUI thread (major win at 60 FPS).
        self.current_image = qimage
        if old_size != self.current_image.size():
            self._recalc_target_rect()
        self._frame_count += 1
        now = time.time()
        if now - self._last_fps_time >= 1.0:
            self.fps = self._frame_count
            self._frame_count = 0
            self._last_fps_time = now
        self.update()

    def set_status(self, text: str):
        if text:
            self._custom_status = True
        self.status_text = text
        self.update()

    def retranslate(self):
        if not getattr(self, "_custom_status", False):
            self.status_text = t("canvas.waiting")
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        # Flat neutral background
        painter.fillRect(self.rect(), QColor(17, 17, 17))

        if self.current_image is not None and not self.current_image.isNull():
            # Draw the image scaled to the target rect (hardware accelerated via OpenGL)
            painter.drawImage(self._target_rect, self.current_image)

            # Small, quiet status line in the corner
            if self.show_fps:
                painter.setPen(QColor(255, 255, 255, 110))
                painter.setFont(self._badge_font)
                mode_badge = t("canvas.mode_fill") if self.aspect_mode == "fill" else t("canvas.mode_fit")
                painter.drawText(12, 22, f"{self.fps} FPS · {mode_badge}")
        else:
            self._draw_standby_screen(painter)

    def _draw_standby_screen(self, painter: QPainter):
        w, h = self.width(), self.height()

        # Preparation content fits short landscape screens (#181): the block
        # shrinks with the canvas in compact/multi-window layouts.
        card_rect = fit_card_rect(w, h, 560, 220, margin=40)
        cx, cy, card_w, card_h = card_rect.x(), card_rect.y(), card_rect.width(), card_rect.height()
        compact = card_h < 170

        painter.setPen(QColor(245, 245, 245))
        painter.setFont(ui_font(16 if compact else 18, QFont.Weight.DemiBold))
        painter.drawText(cx, cy + min(40, card_h // 5), card_w, 32, Qt.AlignmentFlag.AlignCenter, "py-bareplay")

        painter.setPen(QColor(163, 163, 163))
        painter.setFont(ui_font(11))
        painter.drawText(cx, cy + min(80, card_h // 2), card_w, 24, Qt.AlignmentFlag.AlignCenter, self.status_text)

        if compact:
            return  # short landscape screens keep title + status only

        # Thin divider and two short hints
        line_y = cy + 116
        painter.setPen(QColor(46, 46, 46))
        painter.drawLine(cx + card_w // 2 - 24, line_y, cx + card_w // 2 + 24, line_y)

        painter.setPen(QColor(115, 115, 115))
        painter.setFont(ui_font(9))
        painter.drawText(cx, line_y + 14, card_w, 18, Qt.AlignmentFlag.AlignHCenter, t("canvas.connect_usb"))
        painter.drawText(cx, line_y + 32, card_w, 18, Qt.AlignmentFlag.AlignHCenter, t("canvas.hotspot_auto"))

    def _map_to_carplay_coords(self, pos: QPointF, clamp: bool = False) -> Optional[tuple[float, float]]:
        if self.current_image is None or self.current_image.isNull():
            return pos.x(), pos.y()

        r = self._target_rect
        if r.width() <= 0 or r.height() <= 0:
            return None
        if not r.contains(pos.toPoint()):
            if not clamp:
                return None
            # Touch alignment in multi-window mode: a contact that leaves the
            # letterboxed video is clamped to its edge so the release is never
            # lost (which used to leave a stuck finger).
            x = min(max(pos.x(), r.x()), r.x() + r.width() - 1)
            y = min(max(pos.y(), r.y()), r.y() + r.height() - 1)
            pos = QPointF(x, y)

        orig_w = self.current_image.width()
        orig_h = self.current_image.height()
        norm_x = (pos.x() - r.x()) / r.width() * orig_w
        norm_y = (pos.y() - r.y()) / r.height() * orig_h
        return norm_x, norm_y

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.mouse_pressed = True
            self._last_touch_send = time.time()
            coords = self._map_to_carplay_coords(event.position())
            if coords:
                contact = TouchContact(finger_id=0, x=coords[0], y=coords[1], down=True)
                self.touch_event_signal.emit([contact])

    def mouseMoveEvent(self, event: QMouseEvent):
        if self.mouse_pressed:
            # Coalesce high-rate move events: only the newest position matters,
            # and plist+crypto+send work on the GUI thread must stay minimal.
            now = time.time()
            if now - self._last_touch_send < self.TOUCH_MOVE_INTERVAL:
                return
            self._last_touch_send = now
            coords = self._map_to_carplay_coords(event.position(), clamp=True)
            if coords:
                contact = TouchContact(finger_id=0, x=coords[0], y=coords[1], down=True)
                self.touch_event_signal.emit([contact])

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.mouse_pressed = False
            self._last_touch_send = time.time()
            # The release is always delivered (clamped), inside or outside the
            # video rect: a missing release leaves a stuck touch on the iPhone.
            coords = self._map_to_carplay_coords(event.position(), clamp=True)
            if coords:
                contact = TouchContact(finger_id=0, x=coords[0], y=coords[1], down=False)
                self.touch_event_signal.emit([contact])


class CarPlayWindow(QMainWindow):
    # Thread-safe bridge: iAP2/USB reader threads emit, widgets update on the GUI thread
    now_playing_signal = pyqtSignal(dict)

    def __init__(
        self,
        on_touch: Optional[Callable[[list], None]] = None,
        on_move: Optional[Callable[[str], None]] = None,
        on_select: Optional[Callable[[], None]] = None,
        on_back: Optional[Callable[[], None]] = None,
        on_home: Optional[Callable[[], None]] = None,
        on_siri: Optional[Callable[[], None]] = None,
        on_take_audio: Optional[Callable[[], bool]] = None,
        on_settings_applied: Optional[Callable[[int, int, int, int, bool], None]] = None,
        on_audio_output_changed: Optional[Callable[[str], None]] = None,
        on_audio_levels_changed: Optional[Callable[[int, int], None]] = None,
        on_microphone_changed: Optional[Callable[[bool, str], None]] = None,
        on_toggle_map: Optional[Callable[[], None]] = None,
        on_media_play_pause: Optional[Callable[[], None]] = None,
        on_media_next: Optional[Callable[[], None]] = None,
        on_media_prev: Optional[Callable[[], None]] = None,
        title: str = "Carview",
        width: int = 1280,
        height: int = 720,
        fps: int = 60,
        bitrate_kbps: int = 0,
        low_latency: bool = True,
        resolution_percent: int = DEFAULT_PERCENT,
        aspect_mode: str = "fit",
        hw_accel: bool = False,
        cluster_enabled: bool = False,
        show_fab: bool = True,
    ):
        super().__init__()
        self.on_touch_cb = on_touch
        self.on_move_cb = on_move
        self.on_select_cb = on_select
        self.on_back_cb = on_back
        self.on_home_cb = on_home
        self.on_siri_cb = on_siri
        self.on_take_audio_cb = on_take_audio
        self.on_settings_applied_cb = on_settings_applied
        self.on_audio_output_changed_cb = on_audio_output_changed
        self.on_audio_levels_changed_cb = on_audio_levels_changed
        self.on_microphone_changed_cb = on_microphone_changed
        self.on_toggle_map_cb = on_toggle_map
        self.on_media_play_pause_cb = on_media_play_pause
        self.on_media_next_cb = on_media_next
        self.on_media_prev_cb = on_media_prev
        self.cluster_enabled = cluster_enabled
        self.fab_enabled = bool(show_fab)
        self._shortcut_cache_source = None
        self._shortcut_cache = None
        self.current_width = width
        self.current_height = height
        self.current_fps = fps
        self.current_bitrate = bitrate_kbps
        self.current_low_latency = low_latency
        self.current_resolution_percent = sanitize_percent(resolution_percent)
        self._settings_dialog = None
        self._applying_remote = False
        self._drag_pos = None
        self.canvas = None

        self.user_cfg = load_user_settings()
        set_language(self.user_cfg.get("language", "en"))
        self.show_fps = bool(self.user_cfg.get("show_fps", True))
        self.frameless = self.user_cfg.get("frameless", False)
        self.aspect_mode = self.user_cfg.get("aspect_mode", aspect_mode)
        self.hw_accel = self.user_cfg.get("hw_accel", hw_accel)
        self._apply_window_flags()

        self.now_playing_signal.connect(self._apply_now_playing)

        self.setWindowTitle(title)
        self.resize(width, height)
        self.setMinimumSize(360, 240)
        if self.frameless:
            self.move(0, 0)

        # Central widget with 100% canvas coverage (borders and bottom bar hidden)
        central = QWidget(self)
        central.setStyleSheet("background-color: #111111;")
        self.setCentralWidget(central)

        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Video Canvas (OpenGL accelerated by default, 100% full screen stretch)
        self.canvas = VideoCanvas(self, aspect_mode=self.aspect_mode)
        self.canvas.set_show_fps(self.show_fps)
        self.canvas.touch_event_signal.connect(self._handle_touch)
        main_layout.addWidget(self.canvas, stretch=1)

        # Floating Control Panel (hidden by default, revealed via FAB)
        self.floating_panel = QFrame(self)
        self.floating_panel.setObjectName("floating_panel")
        self.floating_panel.setFrameShape(QFrame.Shape.NoFrame)
        self.floating_panel.setStyleSheet("""
            QFrame#floating_panel {
                background-color: #181818;
                border: none;
                border-radius: 6px;
            }
        """)
        panel_layout = QVBoxLayout(self.floating_panel)
        panel_layout.setContentsMargins(12, 8, 12, 10)
        panel_layout.setSpacing(6)

        # Pre-load monochrome SVG icons for the quick menu
        self._icon_play = load_svg_icon("akar-icons--play.svg", color="#ededed", size=14)
        self._icon_pause = load_svg_icon("akar-icons--pause.svg", color="#ededed", size=14)
        self._icon_fs = load_svg_icon("fluent--full-screen-maximize-16-filled.svg", size=16)
        self._icon_borders = load_svg_icon("fluent--arrow-maximize-16-filled.svg", size=14)
        self._icon_close = load_svg_icon("fluent-mdl2--chrome-close.svg", size=14)
        self._icon_min = load_svg_icon("fluent-mdl2--chrome-minimize.svg", size=14)

        # Header with window controls
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        self.lbl_panel_title = lbl_panel_title = QLabel(t("controls.title"), self.floating_panel)
        lbl_panel_title.setStyleSheet("color: #a3a3a3; font-size: 12px;")
        top_bar.addWidget(lbl_panel_title)
        top_bar.addStretch(1)

        self.btn_min = QPushButton(self.floating_panel)
        self.btn_min.setToolTip(t("controls.minimize"))
        self.btn_min.setStyleSheet(self._mini_btn_style())
        self.btn_min.setIcon(self._icon_min)
        self.btn_min.setIconSize(QSize(14, 14))
        self.btn_min.setFixedSize(26, 22)
        self.btn_min.clicked.connect(self.showMinimized)
        top_bar.addWidget(self.btn_min)

        self.btn_borders = QPushButton(self.floating_panel)
        self.btn_borders.setToolTip(t("controls.toggle_borders"))
        self.btn_borders.setStyleSheet(self._mini_btn_style())
        self.btn_borders.setIcon(self._icon_borders)
        self.btn_borders.setIconSize(QSize(14, 14))
        self.btn_borders.setFixedSize(26, 22)
        self.btn_borders.clicked.connect(self.toggle_frameless)
        top_bar.addWidget(self.btn_borders)

        self.btn_close_panel = QPushButton(self.floating_panel)
        self.btn_close_panel.setToolTip(t("controls.hide"))
        self.btn_close_panel.setStyleSheet(self._mini_btn_style())
        self.btn_close_panel.setIcon(self._icon_close)
        self.btn_close_panel.setIconSize(QSize(14, 14))
        self.btn_close_panel.setFixedSize(26, 22)
        self.btn_close_panel.clicked.connect(lambda: self.toggle_floating_controls(False))
        top_bar.addWidget(self.btn_close_panel)
        panel_layout.addLayout(top_bar)

        # Row 1: Actions
        row1 = QHBoxLayout()
        row1.setSpacing(6)

        actions = (
            ("btn_home", "", self._on_home_clicked, t("tooltip.home"), "akar-icons--home.svg"),
            ("btn_siri", "", self._on_siri_clicked, t("tooltip.siri"), "hugeicons--siri-new.svg"),
            ("btn_audio", "", self._on_audio_clicked,
             t("tooltip.audio"), "akar-icons--airplay-audio.svg"),
            ("btn_maps", "", self._on_maps_clicked,
             t("tooltip.maps"), "hugeicons--maps.svg"),
            ("btn_settings", "", self._open_settings,
             t("tooltip.settings"), "carbon--settings.svg"),
            ("btn_fs", "", self.toggle_fullscreen,
             t("tooltip.fullscreen"), "fluent--full-screen-maximize-16-filled.svg"),
        )

        for name, text, slot, tip, icon_name in actions:
            button = QPushButton(text, self.floating_panel)
            button.setStyleSheet(self._button_style())
            button.setFixedHeight(32)
            button.setIcon(load_svg_icon(icon_name, size=16))
            button.setIconSize(QSize(16, 16))
            if tip:
                button.setToolTip(tip)
            button.clicked.connect(slot)
            row1.addWidget(button, 1)
            setattr(self, name, button)

        panel_layout.addLayout(row1)

        # Row 2: Media controls & status
        row2 = QHBoxLayout()
        row2.setSpacing(6)

        self.media_container = QWidget(self.floating_panel)
        media_layout = QHBoxLayout(self.media_container)
        media_layout.setContentsMargins(0, 0, 0, 0)
        media_layout.setSpacing(6)

        self.btn_prev = QPushButton(self.media_container)
        self.btn_prev.setFixedSize(30, 28)
        self.btn_prev.setStyleSheet(self._button_style())
        self.btn_prev.setIcon(load_svg_icon("bi--skip-backward.svg", size=14))
        self.btn_prev.setIconSize(QSize(14, 14))
        self.btn_prev.clicked.connect(self._on_media_prev_clicked)
        media_layout.addWidget(self.btn_prev)

        self.btn_play_pause = MediaIconButton(self.media_container)
        self.btn_play_pause.setFixedSize(34, 28)
        self.btn_play_pause.setStyleSheet(self._button_style())
        self.btn_play_pause.setIcon(self._icon_play)
        self.btn_play_pause.setIconSize(QSize(14, 14))
        self.btn_play_pause.clicked.connect(self._on_media_play_pause_clicked)
        media_layout.addWidget(self.btn_play_pause)

        self.btn_next = QPushButton(self.media_container)
        self.btn_next.setFixedSize(30, 28)
        self.btn_next.setStyleSheet(self._button_style())
        self.btn_next.setIcon(load_svg_icon("bi--skip-forward.svg", size=14))
        self.btn_next.setIconSize(QSize(14, 14))
        self.btn_next.clicked.connect(self._on_media_next_clicked)
        media_layout.addWidget(self.btn_next)

        self.lbl_music = QLabel("", self.media_container)
        self.lbl_music.setStyleSheet("color: #a3a3a3; font-size: 12px;")
        media_layout.addWidget(self.lbl_music)

        row2.addWidget(self.media_container)
        row2.addStretch(1)

        self.lbl_status = QLabel(t("status.ready"), self.floating_panel)
        self.lbl_status.setStyleSheet("color: #737373; font-size: 11px;")
        row2.addWidget(self.lbl_status)

        panel_layout.addLayout(row2)

        # Keep nav_bar alias for backwards compatibility
        self.nav_bar = self.floating_panel
        self.floating_panel.hide()

        # Floating controls button in the bottom-right corner
        self.fab_btn = QPushButton("⚙", self)
        self.fab_btn.setFixedSize(40, 40)
        self.fab_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fab_btn.setToolTip(t("tooltip.fab"))
        self.fab_btn.setStyleSheet("""
            QPushButton {
                background-color: #1c1c1c;
                color: #d4d4d4;
                border: 1px solid #333333;
                border-radius: 20px;
                font-size: 16px;
            }
            QPushButton:hover {
                background-color: #262626;
                color: #ffffff;
                border-color: #454545;
            }
            QPushButton:pressed {
                background-color: #141414;
            }
        """)
        self.fab_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.fab_btn.customContextMenuRequested.connect(lambda pos: self._open_settings())
        self.fab_btn.clicked.connect(lambda: self.toggle_floating_controls())

        # Auto-transparency: fades out after idle time, restores on hover/use
        self.fab_opacity_effect = QGraphicsOpacityEffect(self.fab_btn)
        self.fab_opacity_effect.setOpacity(0.88)
        self.fab_btn.setGraphicsEffect(self.fab_opacity_effect)

        self.fab_anim = QPropertyAnimation(self.fab_opacity_effect, b"opacity")
        self.fab_anim.setDuration(400)
        self.fab_anim.setEasingCurve(QEasingCurve.Type.InOutQuad)

        self.fab_idle_timer = QTimer(self)
        self.fab_idle_timer.setSingleShot(True)
        self.fab_idle_timer.timeout.connect(self._fade_fab_out)
        self.fab_btn.setVisible(self.fab_enabled)
        if self.fab_enabled:
            self.fab_idle_timer.start(3500)

        self.fab_btn.installEventFilter(self)
        self._reposition_overlays()
        if self.user_cfg.get("fullscreen", False):
            self.showFullScreen()

    def _button_style(self) -> str:
        return toolbar_button_style()

    def _mini_btn_style(self) -> str:
        return mini_button_style()

    def _save_settings(self, preserve_display: bool = False):
        """Persists window/audio settings.

        ``preserve_display`` keeps the saved base video settings for live audio
        updates, so a volume slider never writes the already-scaled canvas back
        as if it were the base resolution.
        """
        if preserve_display:
            saved = load_user_settings()
            width = int(saved.get("width", self.current_width))
            height = int(saved.get("height", self.current_height))
            fps = int(saved.get("fps", self.current_fps))
            bitrate = int(saved.get("bitrate_kbps", self.current_bitrate))
            low_latency = bool(saved.get("low_latency", self.current_low_latency))
            resolution_percent = int(
                saved.get("resolution_percent", self.current_resolution_percent)
            )
            frameless = bool(saved.get("frameless", self.frameless))
            aspect_mode = str(saved.get("aspect_mode", self.aspect_mode))
            hw_accel = bool(saved.get("hw_accel", self.hw_accel))
            shortcuts = saved.get("shortcuts", dict(DEFAULT_SHORTCUTS))
            remote_enabled = bool(saved.get("remote_enabled", True))
            remote_port = saved.get("remote_port", 8765)
            remote_token = saved.get("remote_token", "")
            language = saved.get("language", "en")
        else:
            width = self.current_width
            height = self.current_height
            fps = self.current_fps
            bitrate = self.current_bitrate
            low_latency = self.current_low_latency
            resolution_percent = self.current_resolution_percent
            frameless = self.frameless
            aspect_mode = self.aspect_mode
            hw_accel = self.hw_accel
            shortcuts = self.user_cfg.get("shortcuts")
            remote_enabled = self.user_cfg.get("remote_enabled", True)
            remote_port = self.user_cfg.get("remote_port", 8765)
            remote_token = self.user_cfg.get("remote_token", "")
            language = self.user_cfg.get("language", "en")

        save_user_settings(
            width, height, fps, bitrate, low_latency, resolution_percent,
            frameless=frameless, aspect_mode=aspect_mode,
            hw_accel=hw_accel, fullscreen=self.isFullScreen(),
            wifi_ssid=self.user_cfg.get("wifi_ssid") or default_car_name(),
            wifi_password=self.user_cfg.get("wifi_password", "carplay1234"),
            wifi_channel=self.user_cfg.get("wifi_channel", 0),
            wifi_interface=self.user_cfg.get("wifi_interface", "auto"),
            auto_hotspot=self.user_cfg.get("auto_hotspot", True),
            audio_output=self.user_cfg.get("audio_output", "system"),
            microphone_enabled=self.user_cfg.get("microphone_enabled", True),
            microphone_input=self.user_cfg.get("microphone_input", "system"),
            music_volume=self.user_cfg.get("music_volume", 100),
            app_volume=self.user_cfg.get("app_volume", 100),
            iphone_bt_address=self.user_cfg.get("iphone_bt_address", ""),
            shortcuts=shortcuts,
            remote_enabled=remote_enabled,
            remote_port=remote_port,
            remote_token=remote_token,
            language=language,
            show_fps=self.user_cfg.get("show_fps", True),
        )

    def _apply_window_flags(self):
        self.setWindowFlags(window_flags(frameless=self.frameless))

    def toggle_frameless(self):
        self.frameless = not self.frameless
        self._apply_window_flags()
        self.show()
        if hasattr(self, "btn_borders"):
            self.btn_borders.setIcon(self._icon_borders)
        self._save_settings()

    def _reposition_overlays(self):
        fab_size = 40
        margin = 16
        if hasattr(self, "fab_btn"):
            self.fab_btn.setGeometry(
                self.width() - fab_size - margin,
                self.height() - fab_size - margin,
                fab_size,
                fab_size,
            )
            self.fab_btn.raise_()

        if hasattr(self, "floating_panel") and self.floating_panel.isVisible():
            self.floating_panel.adjustSize()
            hint = self.floating_panel.sizeHint()
            panel_w = min(500, max(340, hint.width(), self.width() - 32))
            panel_h = max(118, hint.height())
            panel_x = max(8, self.width() - panel_w - margin)
            panel_y = max(8, self.height() - fab_size - margin - panel_h - 10)
            self.floating_panel.setGeometry(panel_x, panel_y, panel_w, panel_h)
            self.floating_panel.raise_()

    def toggle_floating_controls(self, force: Optional[bool] = None):
        if force is False and not getattr(self.sender(), "isCheckable", lambda: False)():
            force = None
        new_state = (not self.floating_panel.isVisible()) if force is None else bool(force)
        if new_state:
            self.floating_panel.show()
            self._reposition_overlays()
            self.floating_panel.raise_()
            self.fab_btn.setText("✕")
            self._wake_fab()
            if hasattr(self, "fab_idle_timer"):
                self.fab_idle_timer.stop()
        else:
            self.floating_panel.hide()
            self.fab_btn.setText("⚙")
            if hasattr(self, "fab_idle_timer") and getattr(self, "fab_enabled", True):
                self.fab_idle_timer.start(3500)

    def toggle_controls(self, force: Optional[bool] = None):
        self.toggle_floating_controls(force)

    def _fade_fab_out(self):
        if not getattr(self, "fab_enabled", True):
            return
        if hasattr(self, "floating_panel") and self.floating_panel.isVisible():
            return
        if hasattr(self, "fab_btn") and self.fab_btn.underMouse():
            return
        if hasattr(self, "fab_anim") and hasattr(self, "fab_opacity_effect"):
            self.fab_anim.stop()
            self.fab_anim.setStartValue(self.fab_opacity_effect.opacity())
            self.fab_anim.setEndValue(0.22)
            self.fab_anim.start()

    def _wake_fab(self):
        if not getattr(self, "fab_enabled", True):
            return
        if hasattr(self, "fab_anim") and hasattr(self, "fab_opacity_effect"):
            self.fab_anim.stop()
            self.fab_anim.setStartValue(self.fab_opacity_effect.opacity())
            self.fab_anim.setEndValue(0.88)
            self.fab_anim.start()
        if hasattr(self, "fab_idle_timer") and getattr(self, "fab_enabled", True):
            if not (hasattr(self, "floating_panel") and self.floating_panel.isVisible()):
                self.fab_idle_timer.start(3500)

    def eventFilter(self, obj, event):
        if obj == getattr(self, "fab_btn", None):
            if event.type() in (QEvent.Type.Enter, QEvent.Type.HoverEnter, QEvent.Type.MouseMove):
                self._wake_fab()
            elif event.type() in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                if hasattr(self, "floating_panel") and not self.floating_panel.isVisible():
                    if hasattr(self, "fab_idle_timer"):
                        self.fab_idle_timer.start(3500)
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reposition_overlays()

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton and not self.isFullScreen():
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        self._wake_fab()
        if self._drag_pos is not None and event.buttons() == Qt.MouseButton.LeftButton and not self.isFullScreen():
            self.move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        self._drag_pos = None
        super().mouseReleaseEvent(event)

    def _handle_touch(self, contacts: list):
        if self.on_touch_cb:
            self.on_touch_cb(contacts)

    def _on_move_key(self, direction: str):
        if self.on_move_cb:
            self.on_move_cb(direction)

    def _on_select_key(self):
        if self.on_select_cb:
            self.on_select_cb()

    def _on_back_key(self):
        if self.on_back_cb:
            self.on_back_cb()

    def _on_home_clicked(self):
        if self.on_home_cb:
            self.on_home_cb()

    def _on_siri_clicked(self):
        if self.on_siri_cb:
            self.on_siri_cb()

    def _on_maps_clicked(self):
        if self.on_toggle_map_cb:
            self.on_toggle_map_cb()

    def _on_media_play_pause_clicked(self):
        if self.on_media_play_pause_cb:
            self.on_media_play_pause_cb()

    def _on_media_prev_clicked(self):
        if self.on_media_prev_cb:
            self.on_media_prev_cb()

    def _on_media_next_clicked(self):
        if self.on_media_next_cb:
            self.on_media_next_cb()

    def set_now_playing(self, data: dict):
        """Thread-safe: may be called from iAP2/USB reader threads; the widgets
        are only touched on the Qt GUI thread via a queued signal."""
        self.now_playing_signal.emit(dict(data))

    def _apply_now_playing(self, data: dict):
        title = data.get("title")
        artist = data.get("artist")
        is_playing = data.get("is_playing", False)
        if title:
            text = title + (f" — {artist}" if artist else "")
            if len(text) > 36:
                text = text[:33] + "..."
            self.lbl_music.setText(text)
            self.lbl_music.setToolTip(f"{title}\n{artist or ''}")
            self.btn_play_pause.setIcon(self._icon_pause if is_playing else self._icon_play)
            self.btn_play_pause.setText("⏸" if is_playing else "▶")
        else:
            self.lbl_music.setText("")
            self.lbl_music.setToolTip("")
            self.btn_play_pause.setIcon(self._icon_play)
            self.btn_play_pause.setText("⏯")

    def _on_audio_clicked(self):
        if self.on_take_audio_cb:
            success = self.on_take_audio_cb()
            if success:
                self.lbl_status.setText(t("status.requesting_audio"))
            else:
                self.lbl_status.setText(t("status.no_session"))

    def _open_settings(self):
        try:
            dlg = SettingsDialog(
                self.current_width,
                self.current_height,
                self.current_fps,
                self.current_bitrate,
                self.current_low_latency,
                self.current_resolution_percent,
                self.aspect_mode,
                self.hw_accel,
                int(self.user_cfg.get("wifi_channel", 0)),
                str(self.user_cfg.get("audio_output", "system")),
                bool(self.user_cfg.get("microphone_enabled", True)),
                str(self.user_cfg.get("microphone_input", "system")),
                int(self.user_cfg.get("music_volume", 100)),
                int(self.user_cfg.get("app_volume", 100)),
                current_shortcuts=self.user_cfg.get("shortcuts"),
                current_remote_enabled=bool(self.user_cfg.get("remote_enabled", True)),
                current_remote_port=sanitize_remote_port(self.user_cfg.get("remote_port", 8765)),
                current_remote_token=sanitize_remote_token(self.user_cfg.get("remote_token", "")),
                current_language=self.user_cfg.get("language", get_language()),
                current_show_fps=bool(self.user_cfg.get("show_fps", True)),
                parent=self,
            )
            self._settings_dialog = dlg
            dlg.audio_preview_changed.connect(self._apply_audio_preview)
            dlg.adjustSize()
            hint = dlg.sizeHint()
            w = max(SETTINGS_DIALOG_WIDTH, hint.width())
            h = max(420, hint.height())
            screen_geom = self.screen().availableGeometry() if self.screen() else self.geometry()
            geo = self.geometry()
            dx = max(screen_geom.left(), min(screen_geom.right() - w, geo.x() + (geo.width() - w) // 2))
            dy = max(screen_geom.top(), min(screen_geom.bottom() - h, geo.y() + (geo.height() - h) // 2))
            dlg.resize(w, h)
            dlg.move(dx, dy)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            accepted = (dlg.exec() == QDialog.DialogCode.Accepted)
        except Exception as e:
            print(f"[Settings] Error al abrir diálogo de ajustes: {e}")
            import traceback
            traceback.print_exc()
            return
        finally:
            self._settings_dialog = None

        if not accepted:
            # Cancel restores edited settings and safe areas: nothing is
            # applied and the current connection is preserved.
            return

        res = dlg.get_values()
        w, h, fps, bitrate, low_latency, percent = res[:6]
        aspect_mode = getattr(res, "aspect_mode", None) or (res[6] if len(res) > 6 else self.aspect_mode)
        hw_accel = getattr(res, "hw_accel", None) if hasattr(res, "hw_accel") else (res[7] if len(res) > 7 else self.hw_accel)

        decision = resolve_scale(w, h, percent)
        if decision.notice:
            QMessageBox.warning(self, t("settings.resolution_unsupported_title"), decision.notice)
        self.current_width = w
        self.current_height = h
        self.current_fps = fps
        self.current_bitrate = bitrate
        self.current_low_latency = low_latency
        self.current_resolution_percent = decision.saved_percent
        self.aspect_mode = aspect_mode
        self.hw_accel = hw_accel

        self.canvas.set_aspect_mode(aspect_mode)

        wifi_channel = getattr(res, "wifi_channel", 0)
        self.user_cfg["wifi_channel"] = wifi_channel
        audio_output = getattr(res, "audio_output", self.user_cfg.get("audio_output", "system"))
        self.user_cfg["audio_output"] = audio_output
        microphone_enabled = bool(
            getattr(
                res,
                "microphone_enabled",
                self.user_cfg.get("microphone_enabled", True),
            )
        )
        microphone_input = str(
            getattr(
                res,
                "microphone_input",
                self.user_cfg.get("microphone_input", "system"),
            )
            or "system"
        )
        self.user_cfg["microphone_enabled"] = microphone_enabled
        self.user_cfg["microphone_input"] = microphone_input
        music_volume = sanitize_volume(
            getattr(res, "music_volume", self.user_cfg.get("music_volume", 100))
        )
        app_volume = sanitize_volume(
            getattr(res, "app_volume", self.user_cfg.get("app_volume", 100))
        )
        self.user_cfg["music_volume"] = music_volume
        self.user_cfg["app_volume"] = app_volume
        self.user_cfg["shortcuts"] = sanitize_shortcuts(
            getattr(res, "shortcuts", self.user_cfg.get("shortcuts"))
        )
        self.user_cfg["remote_enabled"] = bool(
            getattr(res, "remote_enabled", self.user_cfg.get("remote_enabled", True))
        )
        self.user_cfg["remote_port"] = sanitize_remote_port(
            getattr(res, "remote_port", self.user_cfg.get("remote_port", 8765))
        )
        self.user_cfg["remote_token"] = sanitize_remote_token(
            getattr(res, "remote_token", self.user_cfg.get("remote_token", ""))
        )
        previous_language = get_language()
        new_language = normalize_language(
            getattr(res, "language", self.user_cfg.get("language", previous_language))
        )
        self.user_cfg["language"] = new_language
        set_language(new_language)
        self.show_fps = bool(getattr(res, "show_fps", self.user_cfg.get("show_fps", True)))
        self.user_cfg["show_fps"] = self.show_fps
        self.canvas.set_show_fps(self.show_fps)
        if new_language != previous_language:
            self.retranslate()

        self._save_settings()
        bitrate_str = f" • {bitrate // 1000}Mbps" if bitrate > 0 else ""
        self.setWindowTitle(
            f"Carview ({decision.width}x{decision.height} @ {fps}FPS{bitrate_str})"
        )
        if self.on_settings_applied_cb:
            self.on_settings_applied_cb(decision.width, decision.height, fps, bitrate, low_latency)
        if self.on_audio_output_changed_cb:
            self.on_audio_output_changed_cb(audio_output)
        if self.on_audio_levels_changed_cb:
            self.on_audio_levels_changed_cb(music_volume, app_volume)
        if self.on_microphone_changed_cb:
            self.on_microphone_changed_cb(microphone_enabled, microphone_input)
        if not decision.notice and hasattr(self, "lbl_status") and self.lbl_status is not None:
            self.lbl_status.setText(t("settings.saved"))

    REMOTE_SETTING_KEYS = frozenset({
        "width", "height", "fps", "bitrate_kbps", "low_latency",
        "resolution_percent", "frameless", "aspect_mode", "hw_accel",
        "fullscreen", "wifi_ssid", "wifi_password", "wifi_channel",
        "wifi_interface", "auto_hotspot", "iphone_bt_address",
        "audio_output", "microphone_enabled", "microphone_input",
        "music_volume", "app_volume",
    })

    AUDIO_SETTING_KEYS = frozenset({
        "music_volume", "app_volume", "audio_output",
        "microphone_enabled", "microphone_input",
    })

    def remote_settings_snapshot(self) -> dict:
        """Returns the live settings with the hotspot password redacted."""
        data = dict(self.user_cfg)
        persisted = load_user_settings()
        data.update({
            # The API exposes the saved base resolution and its scale, not the
            # already-scaled canvas size used by the renderer.
            "width": int(persisted.get("width", self.current_width)),
            "height": int(persisted.get("height", self.current_height)),
            "fps": int(persisted.get("fps", self.current_fps)),
            "bitrate_kbps": int(persisted.get("bitrate_kbps", self.current_bitrate)),
            "low_latency": bool(persisted.get("low_latency", self.current_low_latency)),
            "resolution_percent": int(
                persisted.get("resolution_percent", self.current_resolution_percent)
            ),
            "aspect_mode": str(persisted.get("aspect_mode", self.aspect_mode)),
            "hw_accel": bool(persisted.get("hw_accel", self.hw_accel)),
            "frameless": bool(persisted.get("frameless", self.frameless)),
            "fullscreen": self.isFullScreen(),
        })
        if data.get("wifi_password"):
            data["wifi_password"] = "***"
        if data.get("remote_token"):
            data["remote_token"] = "***"
        return data

    def apply_remote_audio(self, updates: dict) -> dict:
        """Applies only audio settings, without recomputing video state.

        The web panel calls this while a slider moves.  Callbacks are invoked
        only for values that changed, and the settings file is written only
        when something actually changed.
        """
        if not isinstance(updates, dict):
            raise ValueError(t("error.audio_settings_object"))
        unknown = sorted(set(updates) - self.AUDIO_SETTING_KEYS)
        if unknown:
            raise ValueError(t("error.audio_settings_unsupported", names=", ".join(unknown)))

        def as_bool(name: str, default: bool) -> bool:
            if name not in updates:
                return bool(default)
            value = updates[name]
            if isinstance(value, bool):
                return value
            if value in (0, 1):
                return bool(value)
            if isinstance(value, str) and value.strip().lower() in {
                "1", "true", "yes", "on", "si", "sí",
            }:
                return True
            if isinstance(value, str) and value.strip().lower() in {
                "0", "false", "no", "off",
            }:
                return False
            raise ValueError(t("error.bool_required", name=name))

        def as_text(name: str, default: str, limit: int = 256) -> str:
            value = updates.get(name, default)
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ValueError(t("error.text_required", name=name))
            value = value.strip()
            if len(value) > limit:
                raise ValueError(t("error.too_long", name=name))
            return value

        new_music = sanitize_volume(
            updates.get("music_volume", self.user_cfg.get("music_volume", 100))
        )
        new_app = sanitize_volume(
            updates.get("app_volume", self.user_cfg.get("app_volume", 100))
        )
        new_output = as_text(
            "audio_output", self.user_cfg.get("audio_output", "system")
        ) or "system"
        new_mic_enabled = as_bool(
            "microphone_enabled", self.user_cfg.get("microphone_enabled", True)
        )
        new_mic_input = as_text(
            "microphone_input", self.user_cfg.get("microphone_input", "system")
        ) or "system"

        old_levels = (
            int(self.user_cfg.get("music_volume", 100)),
            int(self.user_cfg.get("app_volume", 100)),
        )
        old_output = str(self.user_cfg.get("audio_output", "system"))
        old_mic = (
            bool(self.user_cfg.get("microphone_enabled", True)),
            str(self.user_cfg.get("microphone_input", "system")),
        )
        new_levels = (new_music, new_app)
        new_mic = (new_mic_enabled, new_mic_input)
        levels_changed = new_levels != old_levels
        output_changed = new_output != old_output
        mic_changed = new_mic != old_mic

        self.user_cfg.update({
            "music_volume": new_music,
            "app_volume": new_app,
            "audio_output": new_output,
            "microphone_enabled": new_mic_enabled,
            "microphone_input": new_mic_input,
        })
        if levels_changed or output_changed or mic_changed:
            self._save_settings(preserve_display=True)
        if output_changed and self.on_audio_output_changed_cb:
            self.on_audio_output_changed_cb(new_output)
        if levels_changed and self.on_audio_levels_changed_cb:
            self.on_audio_levels_changed_cb(new_music, new_app)
        if mic_changed and self.on_microphone_changed_cb:
            self.on_microphone_changed_cb(new_mic_enabled, new_mic_input)

        return {
            "music_volume": new_music,
            "app_volume": new_app,
            "audio_output": new_output,
            "microphone_enabled": new_mic_enabled,
            "microphone_input": new_mic_input,
            "restart_required": bool(mic_changed),
        }

    def apply_remote_settings(self, updates: dict) -> dict:
        """Validates and applies a partial settings object from the API.

        Video/hotspot changes are persisted for the next connection; audio
        output and the two volume levels are applied to active streams now.
        """
        if not isinstance(updates, dict):
            raise ValueError(t("error.settings_object"))
        unknown = sorted(set(updates) - self.REMOTE_SETTING_KEYS)
        if unknown:
            raise ValueError(t("error.settings_unsupported", names=", ".join(unknown)))
        # Use the persisted values as defaults for display settings.  This
        # keeps an audio-only API call from rewriting the saved base
        # resolution with the already-scaled canvas dimensions.
        persisted = load_user_settings()

        def as_int(name: str, default: int, low: int, high: int) -> int:
            try:
                value = int(updates.get(name, default))
            except (TypeError, ValueError):
                raise ValueError(t("error.int_required", name=name))
            if not low <= value <= high:
                raise ValueError(t("error.int_range", name=name, low=low, high=high))
            return value

        def as_bool(name: str, default: bool) -> bool:
            if name not in updates:
                return bool(default)
            value = updates[name]
            if isinstance(value, bool):
                return value
            if value in (0, 1):
                return bool(value)
            if isinstance(value, str) and value.strip().lower() in {
                "1", "true", "yes", "on", "si", "sí",
            }:
                return True
            if isinstance(value, str) and value.strip().lower() in {
                "0", "false", "no", "off",
            }:
                return False
            raise ValueError(t("error.bool_required", name=name))

        def as_text(name: str, default: str, limit: int = 256) -> str:
            value = updates.get(name, default)
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ValueError(t("error.text_required", name=name))
            value = value.strip()
            if len(value) > limit:
                raise ValueError(t("error.too_long", name=name))
            return value

        new_width = as_int("width", int(persisted.get("width", self.current_width)), 640, 3840)
        new_height = as_int("height", int(persisted.get("height", self.current_height)), 480, 2160)
        new_width -= new_width % 2
        new_height -= new_height % 2
        new_fps = as_int("fps", int(persisted.get("fps", self.current_fps)), 1, 120)
        new_bitrate = as_int(
            "bitrate_kbps", int(persisted.get("bitrate_kbps", self.current_bitrate)), 0, 50000
        )
        new_low_latency = as_bool(
            "low_latency", bool(persisted.get("low_latency", self.current_low_latency))
        )
        new_hw_accel = as_bool(
            "hw_accel", bool(persisted.get("hw_accel", self.hw_accel))
        )
        requested_percent = sanitize_percent(
            updates.get(
                "resolution_percent",
                persisted.get("resolution_percent", self.current_resolution_percent),
            )
        )
        aspect_mode = as_text(
            "aspect_mode", str(persisted.get("aspect_mode", self.aspect_mode)), 16
        ).lower()
        if aspect_mode not in ("fit", "fill"):
            raise ValueError(t("error.aspect_invalid"))

        new_fullscreen = as_bool("fullscreen", self.isFullScreen())
        new_frameless = as_bool(
            "frameless", bool(persisted.get("frameless", self.frameless))
        )

        new_music = sanitize_volume(
            updates.get("music_volume", self.user_cfg.get("music_volume", 100))
        )
        new_app = sanitize_volume(
            updates.get("app_volume", self.user_cfg.get("app_volume", 100))
        )
        new_audio_output = as_text(
            "audio_output", self.user_cfg.get("audio_output", "system")
        ) or "system"
        new_mic_enabled = as_bool(
            "microphone_enabled", self.user_cfg.get("microphone_enabled", True)
        )
        new_mic_input = as_text(
            "microphone_input", self.user_cfg.get("microphone_input", "system")
        ) or "system"

        new_wifi_ssid = as_text(
            "wifi_ssid", self.user_cfg.get("wifi_ssid") or default_car_name(), 32
        )
        new_wifi_password = as_text(
            "wifi_password", self.user_cfg.get("wifi_password", "carplay1234"), 63
        )
        if new_wifi_password == "***":
            new_wifi_password = self.user_cfg.get("wifi_password", "carplay1234")
        new_wifi_interface = as_text(
            "wifi_interface", self.user_cfg.get("wifi_interface", "auto"), 64
        ) or "auto"
        new_auto_hotspot = as_bool(
            "auto_hotspot", self.user_cfg.get("auto_hotspot", True)
        )
        new_iphone_bt = as_text(
            "iphone_bt_address", self.user_cfg.get("iphone_bt_address", ""), 64
        )
        new_wifi_channel = as_int(
            "wifi_channel", int(self.user_cfg.get("wifi_channel", 0)), 0, 196
        )
        if new_wifi_channel not in {
            0, 36, 40, 44, 48, 52, 56, 60, 64,
            100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
            149, 153, 157, 161, 165, 169, 173, 177,
        }:
            raise ValueError(t("error.wifi_channel_invalid"))

        old_display = (
            int(persisted.get("width", self.current_width)),
            int(persisted.get("height", self.current_height)),
            int(persisted.get("fps", self.current_fps)),
            int(persisted.get("bitrate_kbps", self.current_bitrate)),
            bool(persisted.get("low_latency", self.current_low_latency)),
            int(persisted.get("resolution_percent", self.current_resolution_percent)),
            str(persisted.get("aspect_mode", self.aspect_mode)),
            bool(persisted.get("hw_accel", self.hw_accel)),
        )
        old_wifi = (
            persisted.get("wifi_ssid"),
            persisted.get("wifi_password"),
            int(persisted.get("wifi_channel", 0)),
            persisted.get("wifi_interface"),
            bool(persisted.get("auto_hotspot", True)),
            persisted.get("iphone_bt_address", ""),
        )
        old_mic = (
            bool(persisted.get("microphone_enabled", True)),
            str(persisted.get("microphone_input", "system")),
        )

        decision = resolve_scale(new_width, new_height, requested_percent)

        self.current_width = new_width
        self.current_height = new_height
        self.current_fps = new_fps
        self.current_bitrate = new_bitrate
        self.current_low_latency = new_low_latency
        self.current_resolution_percent = decision.saved_percent
        self.aspect_mode = aspect_mode
        self.hw_accel = new_hw_accel
        self.canvas.set_aspect_mode(aspect_mode)

        self.user_cfg.update({
            "width": new_width,
            "height": new_height,
            "fps": new_fps,
            "bitrate_kbps": new_bitrate,
            "low_latency": new_low_latency,
            "resolution_percent": decision.saved_percent,
            "aspect_mode": aspect_mode,
            "hw_accel": new_hw_accel,
            "fullscreen": new_fullscreen,
            "wifi_ssid": new_wifi_ssid,
            "wifi_password": new_wifi_password,
            "wifi_channel": new_wifi_channel,
            "wifi_interface": new_wifi_interface,
            "auto_hotspot": new_auto_hotspot,
            "iphone_bt_address": new_iphone_bt,
            "audio_output": new_audio_output,
            "microphone_enabled": new_mic_enabled,
            "microphone_input": new_mic_input,
            "music_volume": new_music,
            "app_volume": new_app,
        })

        self._applying_remote = True
        try:
            if new_frameless != self.frameless:
                self.frameless = new_frameless
                self._apply_window_flags()
                self.show()
            if new_fullscreen and not self.isFullScreen():
                self.showFullScreen()
            elif not new_fullscreen and self.isFullScreen():
                self.showNormal()

            self._save_settings()
        finally:
            self._applying_remote = False
        if self.on_settings_applied_cb:
            self.on_settings_applied_cb(
                decision.width, decision.height, new_fps, new_bitrate, new_low_latency
            )
        if self.on_audio_output_changed_cb:
            self.on_audio_output_changed_cb(new_audio_output)
        if self.on_audio_levels_changed_cb:
            self.on_audio_levels_changed_cb(new_music, new_app)
        if self.on_microphone_changed_cb:
            self.on_microphone_changed_cb(new_mic_enabled, new_mic_input)

        new_wifi = (
            new_wifi_ssid, new_wifi_password, new_wifi_channel,
            new_wifi_interface, new_auto_hotspot, new_iphone_bt,
        )
        display_changed = old_display != (
            new_width, new_height, new_fps, new_bitrate, new_low_latency,
            decision.saved_percent, aspect_mode, new_hw_accel,
        )
        wifi_changed = old_wifi != new_wifi
        mic_changed = old_mic != (new_mic_enabled, new_mic_input)
        return {
            "width": decision.width,
            "height": decision.height,
            "base_width": new_width,
            "base_height": new_height,
            "resolution_percent": decision.saved_percent,
            "fps": new_fps,
            "bitrate_kbps": new_bitrate,
            "low_latency": new_low_latency,
            "hw_accel": new_hw_accel,
            "aspect_mode": aspect_mode,
            "notice": decision.notice,
            "restart_required": bool(display_changed or wifi_changed or mic_changed),
            "settings": self.remote_settings_snapshot(),
        }

    def _apply_audio_preview(self, music_volume: int, app_volume: int, audio_output: str):
        """Persist and apply audio changes while Ajustes is still open."""
        new_music = sanitize_volume(music_volume)
        new_app = sanitize_volume(app_volume)
        new_output = audio_output or "system"
        previous = (
            self.user_cfg.get("music_volume", 100),
            self.user_cfg.get("app_volume", 100),
            self.user_cfg.get("audio_output", "system"),
        )
        self.user_cfg["music_volume"] = new_music
        self.user_cfg["app_volume"] = new_app
        self.user_cfg["audio_output"] = new_output
        self._save_settings(preserve_display=True)
        if self.on_audio_output_changed_cb and new_output != previous[2]:
            self.on_audio_output_changed_cb(new_output)
        if self.on_audio_levels_changed_cb and (new_music, new_app) != previous[:2]:
            self.on_audio_levels_changed_cb(new_music, new_app)

    def _show_canvas_context_menu(self, global_pos):
        menu = QMenu(self)
        menu.setStyleSheet(MENU_STYLESHEET)
        for label, action in (
            (t("menu.settings"), self._open_settings),
            (t("menu.map_window"), self._open_map_settings_standalone),
            (None, None),
            (t("menu.fill"), lambda: self._set_aspect_mode_direct("fill")),
            (t("menu.fit"), lambda: self._set_aspect_mode_direct("fit")),
            (None, None),
            (t("menu.fullscreen"), self.toggle_fullscreen),
            (t("menu.borders"), self.toggle_frameless),
            (t("menu.controls"), lambda: self.toggle_floating_controls()),
        ):
            if label is None:
                menu.addSeparator()
            else:
                menu.addAction(label).triggered.connect(action)
        menu.exec(global_pos)

    def _set_aspect_mode_direct(self, mode: str):
        self.aspect_mode = mode
        self.canvas.set_aspect_mode(mode)
        self._save_settings()

    def _open_map_settings_standalone(self):
        from carplay.ui.map_window import open_map_settings_dialog

        try:
            open_map_settings_dialog(self, topmost=True)
        except Exception as e:
            print(f"[Settings] Error abriendo ajustes de mapa: {e}")

    def refresh_saved_settings(self):
        """Resume synchronization (#196): refreshes saved settings without
        overwriting unsaved menu edits."""
        if getattr(self, "canvas", None) is None:
            return
        if getattr(self, "_applying_remote", False):
            return
        if self._settings_dialog is not None:
            return
        saved = load_user_settings()
        self.current_width = saved["width"]
        self.current_height = saved["height"]
        self.current_fps = saved["fps"]
        self.current_bitrate = saved["bitrate_kbps"]
        self.current_low_latency = saved["low_latency"]
        self.current_resolution_percent = saved["resolution_percent"]
        self.aspect_mode = saved.get("aspect_mode", "fill")
        self.hw_accel = saved.get("hw_accel", True)
        self.user_cfg["shortcuts"] = sanitize_shortcuts(saved.get("shortcuts"))
        self.user_cfg["remote_enabled"] = bool(saved.get("remote_enabled", True))
        self.user_cfg["remote_port"] = sanitize_remote_port(saved.get("remote_port", 8765))
        self.user_cfg["remote_token"] = sanitize_remote_token(saved.get("remote_token", ""))
        self.show_fps = bool(saved.get("show_fps", True))
        self.user_cfg["show_fps"] = self.show_fps
        if getattr(self, "canvas", None) is not None:
            self.canvas.set_aspect_mode(self.aspect_mode)
            self.canvas.set_show_fps(self.show_fps)

    def changeEvent(self, event: QEvent):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.ApplicationStateChange, QEvent.Type.WindowStateChange):
            if getattr(self, "canvas", None) is not None:
                self.refresh_saved_settings()

    def update_video_frame(self, qimg: QImage):
        """Displays a QImage already converted on the decoder thread."""
        if getattr(self, "canvas", None) is not None:
            self.canvas.update_frame(qimg)

    def set_connection_status(self, text: str):
        # UI boundary: status strings come from transports/iAP2 logs, so mask
        # identifiers here instead of trusting every producer.
        text = scrub_text(text)
        if getattr(self, "canvas", None) is not None:
            self.canvas.set_status(text)
        if hasattr(self, "lbl_status") and self.lbl_status is not None:
            self.lbl_status.setText(text)

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            if hasattr(self, "btn_fs"):
                self.btn_fs.setIcon(self._icon_fs)
                self.btn_fs.setToolTip(t("tooltip.fullscreen_toggle"))
        else:
            self.showFullScreen()
            if hasattr(self, "btn_fs"):
                self.btn_fs.setIcon(self._icon_close)
                self.btn_fs.setToolTip(t("tooltip.fullscreen_exit"))
        self._save_settings()

    def _shortcut_bindings(self) -> dict:
        """Caches the key -> action map; rebuilt only when settings change."""
        source = self.user_cfg.get("shortcuts")
        snapshot = dict(source) if isinstance(source, dict) else source
        if snapshot != self._shortcut_cache_source or self._shortcut_cache is None:
            self._shortcut_cache_source = snapshot
            shortcuts = sanitize_shortcuts(source)
            bindings = {}
            for action_id, _label, _default in SHORTCUT_ACTIONS:
                bindings.setdefault(shortcuts[action_id], action_id)
            self._shortcut_cache = bindings
        return self._shortcut_cache

    def _shortcut_action_for(self, event: QKeyEvent) -> Optional[str]:
        sequence = shortcut_from_event(event)
        if not sequence:
            return None
        action = self._shortcut_bindings().get(sequence)
        if action:
            return action
        # Legacy alternates kept when no custom binding uses them.
        if sequence in ("F2", "Ctrl+,"):
            return "settings"
        return None

    def retranslate(self):
        """Refreshes all visible texts after a language change."""
        if hasattr(self, "canvas") and self.canvas is not None:
            self.canvas.retranslate()
        if hasattr(self, "lbl_panel_title"):
            self.lbl_panel_title.setText(t("controls.title"))
        if hasattr(self, "btn_min"):
            self.btn_min.setToolTip(t("controls.minimize"))
        if hasattr(self, "btn_borders"):
            self.btn_borders.setToolTip(t("controls.toggle_borders"))
        if hasattr(self, "btn_close_panel"):
            self.btn_close_panel.setToolTip(t("controls.hide"))
        for attr, key in (
            ("btn_home", "tooltip.home"),
            ("btn_siri", "tooltip.siri"),
            ("btn_audio", "tooltip.audio"),
            ("btn_maps", "tooltip.maps"),
            ("btn_settings", "tooltip.settings"),
        ):
            button = getattr(self, attr, None)
            if button is not None:
                button.setToolTip(t(key))
        if hasattr(self, "btn_fs"):
            self.btn_fs.setToolTip(
                t("tooltip.fullscreen_exit") if self.isFullScreen() else t("tooltip.fullscreen")
            )
        if hasattr(self, "fab_btn"):
            self.fab_btn.setToolTip(t("tooltip.fab"))
        try:
            from carplay.ui.map_window import retranslate_map_windows
            retranslate_map_windows()
        except Exception:
            pass
        self.update()

    def keyPressEvent(self, event: QKeyEvent):
        action = self._shortcut_action_for(event)
        if action == "fullscreen":
            self.toggle_fullscreen()
        elif action in ("up", "down", "left", "right"):
            self._on_move_key(action)
        elif action == "select":
            self._on_select_key()
        elif action == "back":
            self._on_back_key()
        elif action == "home":
            self._on_home_clicked()
        elif action == "audio":
            self._on_audio_clicked()
        elif action == "settings":
            self._open_settings()
        elif action == "maps":
            self._on_maps_clicked()
        elif action == "siri":
            self._on_siri_clicked()
        else:
            super().keyPressEvent(event)

