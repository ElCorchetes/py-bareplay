"""
Linux MPRIS (Media Player Remote Interfacing Specification) D-Bus Server.
Exposes Apple CarPlay music playback and metadata natively to the Linux desktop,
allowing control via playerctl, GNOME/KDE media widgets, car dashboards, and system keys.
"""

import os
import tempfile
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List
from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot, pyqtProperty, pyqtClassInfo

try:
    from PyQt6.QtDBus import QDBusAbstractAdaptor, QDBusConnection, QDBusMessage

    _QTDBUS_AVAILABLE = True
except Exception:
    # PyQt6-QtDBus is often missing on Windows wheels: media integration
    # becomes a no-op instead of an import crash (same public API).
    _QTDBUS_AVAILABLE = False

    class QDBusAbstractAdaptor(QObject):  # type: ignore[no-redef]
        def __init__(self, parent=None):
            try:
                super().__init__(parent)
            except Exception:
                pass

    QDBusConnection = None  # type: ignore[assignment]
    QDBusMessage = None  # type: ignore[assignment]


def find_session_bus_address() -> Optional[str]:
    """
    Locates the active D-Bus session bus address for the logged-in desktop user.
    Crucial on Linux when running with sudo, because sudo strips DBUS_SESSION_BUS_ADDRESS.
    """
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return os.environ["DBUS_SESSION_BUS_ADDRESS"]

    # 1. Check SUDO_UID / SUDO_USER (standard sudo execution)
    sudo_uid = os.environ.get("SUDO_UID")
    if sudo_uid and sudo_uid != "0":
        user_bus = f"/run/user/{sudo_uid}/bus"
        if os.path.exists(user_bus):
            return f"unix:path={user_bus}"

    # 2. Check /run/user/<uid>/bus for any active graphical desktop user
    if os.path.exists("/run/user"):
        try:
            for entry in sorted(os.listdir("/run/user")):
                if entry.isdigit() and entry != "0":
                    user_bus = f"/run/user/{entry}/bus"
                    if os.path.exists(user_bus):
                        return f"unix:path={user_bus}"
        except Exception:
            pass

    return None


def setup_session_bus_env() -> Optional[str]:
    """
    Configures DBUS_SESSION_BUS_ADDRESS and XDG_RUNTIME_DIR in os.environ if missing.
    Should be called before QApplication is created so Qt uses the user session bus.
    """
    bus_addr = find_session_bus_address()
    if bus_addr and "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = bus_addr

    sudo_uid = os.environ.get("SUDO_UID")
    if sudo_uid and sudo_uid != "0" and "XDG_RUNTIME_DIR" not in os.environ:
        user_runtime = f"/run/user/{sudo_uid}"
        if os.path.exists(user_runtime):
            os.environ["XDG_RUNTIME_DIR"] = user_runtime

    return bus_addr


class MprisRootAdaptor(QDBusAbstractAdaptor):
    pyqtClassInfo("D-Bus Interface", "org.mpris.MediaPlayer2")

    def __init__(self, parent: "CarPlayMprisServer"):
        super().__init__(parent)
        self.server = parent
        self.setAutoRelaySignals(True)

    @pyqtProperty(str)
    def Identity(self) -> str:
        return "CarPlay"

    @pyqtProperty(str)
    def DesktopEntry(self) -> str:
        return "carplay"

    @pyqtProperty('QStringList')
    def SupportedUriSchemes(self) -> List[str]:
        return []

    @pyqtProperty('QStringList')
    def SupportedMimeTypes(self) -> List[str]:
        return []

    @pyqtProperty(bool)
    def CanQuit(self) -> bool:
        return True

    @pyqtProperty(bool)
    def CanRaise(self) -> bool:
        return True

    @pyqtProperty(bool)
    def HasTrackList(self) -> bool:
        return False

    @pyqtSlot()
    def Raise(self):
        if self.server.on_raise:
            self.server.on_raise()

    @pyqtSlot()
    def Quit(self):
        if self.server.on_quit:
            self.server.on_quit()


class MprisPlayerAdaptor(QDBusAbstractAdaptor):
    pyqtClassInfo("D-Bus Interface", "org.mpris.MediaPlayer2.Player")

    def __init__(self, parent: "CarPlayMprisServer"):
        super().__init__(parent)
        self.server = parent
        self.setAutoRelaySignals(True)

    @pyqtProperty(str)
    def PlaybackStatus(self) -> str:
        return self.server.playback_status

    @pyqtProperty(str)
    def LoopStatus(self) -> str:
        return "None"

    @pyqtProperty(float)
    def Rate(self) -> float:
        return 1.0

    @pyqtProperty(bool)
    def Shuffle(self) -> bool:
        return False

    @pyqtProperty('QVariantMap')
    def Metadata(self) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "mpris:trackid": "/org/mpris/MediaPlayer2/Track/1",
        }
        if self.server.title:
            meta["xesam:title"] = self.server.title
        if self.server.artist:
            meta["xesam:artist"] = [self.server.artist]
        if self.server.album:
            meta["xesam:album"] = self.server.album
        if self.server.art_url:
            meta["mpris:artUrl"] = self.server.art_url
        return meta

    @pyqtProperty(float)
    def Volume(self) -> float:
        return 1.0

    @pyqtProperty(int)
    def Position(self) -> int:
        return int(self.server.elapsed_ms * 1000)

    @pyqtProperty(float)
    def MinimumRate(self) -> float:
        return 1.0

    @pyqtProperty(float)
    def MaximumRate(self) -> float:
        return 1.0

    @pyqtProperty(bool)
    def CanGoNext(self) -> bool:
        return True

    @pyqtProperty(bool)
    def CanGoPrevious(self) -> bool:
        return True

    @pyqtProperty(bool)
    def CanPlay(self) -> bool:
        return True

    @pyqtProperty(bool)
    def CanPause(self) -> bool:
        return True

    @pyqtProperty(bool)
    def CanSeek(self) -> bool:
        return False

    @pyqtProperty(bool)
    def CanControl(self) -> bool:
        return True

    @pyqtSlot()
    def Next(self):
        if self.server.on_next:
            self.server.on_next()

    @pyqtSlot()
    def Previous(self):
        if self.server.on_previous:
            self.server.on_previous()

    @pyqtSlot()
    def Pause(self):
        if self.server.on_pause:
            self.server.on_pause()

    @pyqtSlot()
    def PlayPause(self):
        if self.server.on_play_pause:
            self.server.on_play_pause()

    @pyqtSlot()
    def Stop(self):
        if self.server.on_pause:
            self.server.on_pause()

    @pyqtSlot()
    def Play(self):
        if self.server.on_play:
            self.server.on_play()


class CarPlayMprisServer(QObject):
    """
    Manages the D-Bus connection for the MPRIS MediaPlayer2 interface.
    Gracefully handles environments without D-Bus.
    """

    SERVICE_NAME = "org.mpris.MediaPlayer2.carplay"
    OBJECT_PATH = "/org/mpris/MediaPlayer2"

    # Queues metadata updates onto the Qt main thread (safe from any thread)
    _now_playing_update = pyqtSignal(dict)
    _artwork_update = pyqtSignal(object)

    def __init__(
        self,
        on_play: Optional[Callable[[], None]] = None,
        on_pause: Optional[Callable[[], None]] = None,
        on_play_pause: Optional[Callable[[], None]] = None,
        on_next: Optional[Callable[[], None]] = None,
        on_previous: Optional[Callable[[], None]] = None,
        on_raise: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self.on_play = on_play
        self.on_pause = on_pause
        self.on_play_pause = on_play_pause
        self.on_next = on_next
        self.on_previous = on_previous
        self.on_raise = on_raise
        self.on_quit = on_quit

        self.title: Optional[str] = None
        self.artist: Optional[str] = None
        self.album: Optional[str] = None
        self.playback_status: str = "Stopped"
        self.elapsed_ms: int = 0
        self.art_url: Optional[str] = None
        self._art_bytes: Optional[bytes] = None

        self.bus: Optional[QDBusConnection] = None
        self.registered = False

        self._root_adaptor = MprisRootAdaptor(self)
        self._player_adaptor = MprisPlayerAdaptor(self)
        self._now_playing_update.connect(self._apply_now_playing)
        self._artwork_update.connect(self._apply_artwork)

    def start(self):
        """Connects to D-Bus session bus and exports MPRIS player."""
        if not _QTDBUS_AVAILABLE or QDBusConnection is None:
            print("[MPRIS] QtDBus no disponible en esta plataforma (típico en Windows). Integración desactivada.")
            return
        try:
            from carplay.utils.platform import IS_WINDOWS as _IS_WIN
        except Exception:
            import os as _os
            import sys as _sys
            _IS_WIN = _os.name == "nt" or (getattr(_sys, "platform", "") or "").lower() in ("win32", "msys", "cygwin")
        if _IS_WIN:
            print("[MPRIS] D-Bus/MPRIS es específico de Linux; en Windows la integración está desactivada.")
            return
        try:
            bus_addr = setup_session_bus_env()
            bus = QDBusConnection.sessionBus()
            if not bus.isConnected() and bus_addr:
                bus = QDBusConnection.connectToBus(bus_addr, "carplay_mpris_session")

            if not bus.isConnected():
                print("[MPRIS] Bus D-Bus de sesión no disponible. Modo sin MPRIS activo.")
                return

            self.bus = bus
            if not bus.registerService(self.SERVICE_NAME):
                print(f"[MPRIS] No se pudo registrar el nombre de servicio {self.SERVICE_NAME} (¿otra instancia en ejecución?)")
                return

            if not bus.registerObject(self.OBJECT_PATH, self, QDBusConnection.RegisterOption.ExportAdaptors):
                print(f"[MPRIS] No se pudo registrar el objeto D-Bus en {self.OBJECT_PATH}")
                return

            self.registered = True
            print(f"[MPRIS] [✓] Servicio de reproductor nativo Linux activo en {self.SERVICE_NAME}")
        except Exception as e:
            print(f"[MPRIS] Aviso: no se pudo iniciar el servicio ({e}). Modo sin MPRIS activo.")

    def update_now_playing(self, data: Dict[str, Any]):
        """
        Updates metadata and playback status and emits PropertiesChanged signal on D-Bus.
        Thread-safe: the update is queued onto the Qt main thread (D-Bus must not
        be touched from iAP2/USB reader threads).
        """
        self._now_playing_update.emit(dict(data))

    def update_artwork(self, image: Optional[bytes]):
        """Updates the cover art shown to the desktop.

        None means the neutral placeholder (no valid artwork): the previous
        image is cleared, matching DiPlay's confirmed-failure behavior.
        Thread-safe: queued onto the Qt main thread."""
        self._artwork_update.emit(None if image is None else bytes(image))

    def _apply_artwork(self, image: Optional[bytes]):
        self._art_bytes = image
        self.art_url = self._write_art_file(image) if image else None
        if not self.bus or not self.registered:
            return
        try:
            changed_props: Dict[str, Any] = {"Metadata": self._player_adaptor.Metadata}
            msg = QDBusMessage.createSignal(
                self.OBJECT_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
            )
            msg.setArguments(["org.mpris.MediaPlayer2.Player", changed_props, []])
            self.bus.send(msg)
        except Exception as e:
            print(f"[MPRIS] Error emitiendo artwork: {e}")

    @staticmethod
    def _write_art_file(image: Optional[bytes]) -> Optional[str]:
        """Writes artwork to a stable temp file and returns its file:// URL."""
        if not image:
            return None
        try:
            ext = "png" if image.startswith(b"\x89PNG") else "jpg"
            path = os.path.join(tempfile.gettempdir(), f"carplay_artwork.{ext}")
            with open(path, "wb") as f:
                f.write(image)
            # as_uri() emits the platform-correct form (file:///C:/... on
            # Windows, file:///tmp/... on Linux) instead of string surgery.
            return Path(path).as_uri()
        except Exception:
            return None

    def _apply_now_playing(self, data: Dict[str, Any]):
        self.title = data.get("title")
        self.artist = data.get("artist")
        self.album = data.get("album")
        self.playback_status = data.get("playback_status", "Stopped")
        self.elapsed_ms = data.get("elapsed_ms", 0)

        if not self.bus or not self.registered:
            return

        try:
            # Emit PropertiesChanged signal for org.mpris.MediaPlayer2.Player
            changed_props: Dict[str, Any] = {
                "PlaybackStatus": self.playback_status,
                "Metadata": self._player_adaptor.Metadata,
            }
            msg = QDBusMessage.createSignal(
                self.OBJECT_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
            )
            msg.setArguments(["org.mpris.MediaPlayer2.Player", changed_props, []])
            self.bus.send(msg)
            if self.title:
                print(f"[MPRIS] Canción sincronizada con Linux: {self.title} — {self.artist or 'Desconocido'} [{self.playback_status}]")
        except Exception as e:
            print(f"[MPRIS] Error emitiendo PropertiesChanged: {e}")

    def stop(self):
        if self.bus and self.registered:
            try:
                self.bus.unregisterObject(self.OBJECT_PATH)
                self.bus.unregisterService(self.SERVICE_NAME)
            except Exception:
                pass
            self.registered = False
