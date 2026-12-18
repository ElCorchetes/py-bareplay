"""
AirPlay configuration and identity classes.
"""

from typing import Optional
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.utils.json_store import read_json_dict, write_json
from carplay.utils.paths import data_path, default_car_name


def _volume_percent(value, default: int = 100) -> int:
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return default


class AirPlayInsets:
    def __init__(self, top: int = 0, bottom: int = 0, left: int = 0, right: int = 0):
        self.top = top
        self.bottom = bottom
        self.left = left
        self.right = right


class AirPlayDisplayConfig:
    def __init__(
        self,
        width_pixels: int = 1280,
        height_pixels: int = 720,
        fps: int = 60,
        bitrate_kbps: int = 0,
        low_latency: bool = True,
        hw_accel: bool = True,
        width_physical_mm: Optional[int] = None,
        height_physical_mm: Optional[int] = None,
        view_area: Optional[AirPlayInsets] = None,
        safe_area: Optional[AirPlayInsets] = None,
    ):
        self.width_pixels = width_pixels
        self.height_pixels = height_pixels
        self.fps = fps
        self.bitrate_kbps = bitrate_kbps
        self.low_latency = low_latency
        self.hw_accel = hw_accel
        self.width_physical_mm = width_physical_mm or 200
        self.height_physical_mm = height_physical_mm or int(self.width_physical_mm * height_pixels / width_pixels)
        self.view_area = view_area or AirPlayInsets()
        self.safe_area = safe_area or AirPlayInsets()

    def apply_resolution(self, width_pixels: int, height_pixels: int):
        """Applies a new canvas keeping derived physical size and safe areas
        consistent (DiPlay 0.2.12, #191: edited settings and safe areas move
        together — cancel restores both because neither is touched until the
        settings are applied)."""
        width_pixels = int(width_pixels)
        height_pixels = int(height_pixels)
        if width_pixels <= 0 or height_pixels <= 0:
            raise ValueError("pixels must be positive")
        self.width_pixels = width_pixels
        self.height_pixels = height_pixels
        self.height_physical_mm = max(
            1, int(self.width_physical_mm * height_pixels / width_pixels)
        )
        for insets in (self.view_area, self.safe_area):
            insets.top = max(0, min(insets.top, height_pixels // 2))
            insets.bottom = max(0, min(insets.bottom, height_pixels // 2))
            insets.left = max(0, min(insets.left, width_pixels // 2))
            insets.right = max(0, min(insets.right, width_pixels // 2))


class AirPlayIdentity:
    """Long-term accessory identity for Ed25519 pairing."""

    def __init__(self, pairing_id: str, private_key: bytes, public_key: bytes):
        self.pairing_id = pairing_id
        self.private_key = private_key
        self.public_key = public_key

    @property
    def public_key_hex(self) -> str:
        return self.public_key.hex()

    @property
    def device_id(self) -> str:
        """Derives a stable locally-administered MAC address from the public key, matching DiPlay/CarPlay."""
        import hashlib
        digest = hashlib.sha256(self.public_key).digest()[:6]
        mac_bytes = bytearray(digest)
        mac_bytes[0] = (mac_bytes[0] & 0xFC) | 0x02
        return ":".join(f"{b:02X}" for b in mac_bytes)

    @classmethod
    def generate(cls, pairing_id: Optional[str] = None) -> "AirPlayIdentity":
        import uuid
        if not pairing_id:
            pairing_id = str(uuid.uuid4())
        priv, pub = AirPlayCrypto.ed25519_generate()
        return cls(pairing_id, priv, pub)

    @classmethod
    def load_or_create(cls, filepath: Optional[str] = None) -> "AirPlayIdentity":
        """Loads persistent identity so public key and pairing ID do not change between launches."""
        path = filepath or data_path("identity.json")
        data = read_json_dict(path)
        try:
            if data:
                return cls(
                    pairing_id=data["pairing_id"],
                    private_key=bytes.fromhex(data["private_key"]),
                    public_key=bytes.fromhex(data["public_key"]),
                )
        except (KeyError, TypeError, ValueError):
            pass

        ident = cls.generate()
        write_json(path, {
            "pairing_id": ident.pairing_id,
            "private_key": ident.private_key.hex(),
            "public_key": ident.public_key.hex(),
        })
        return ident


class AirPlayClusterConfig:
    """CarPlay's secondary instrument-cluster map screen (stream type 111)."""

    def __init__(
        self,
        enabled: bool = True,
        width_pixels: int = 1600,
        height_pixels: int = 600,
        fps: int = 30,
        url: str = "maps:/car/instrumentcluster/map",
    ):
        self.enabled = enabled
        self.width_pixels = width_pixels
        self.height_pixels = height_pixels
        self.fps = fps
        self.url = url


class AirPlayConfig:
    def __init__(
        self,
        device_name: str = default_car_name(),
        device_id: str = "00:11:22:33:44:55",
        bt_mac: str = "00:11:22:33:44:55",
        model: str = "LinuxCarPlay",
        manufacturer: str = "OpenCarPlay",
        source_version: str = "366.0",
        port: int = 7000,
        display: Optional[AirPlayDisplayConfig] = None,
        cluster: Optional[AirPlayClusterConfig] = None,
        entertainment_sample_rate: int = 48000,
        microphone: bool = True,
        microphone_input: str = "system",
        disable_audio_output: bool = False,
        audio_output: str = "system",
        music_volume: int = 100,
        app_volume: int = 100,
    ):
        self.device_name = device_name
        self.device_id = device_id
        self.bt_mac = bt_mac
        self.model = model
        self.manufacturer = manufacturer
        self.source_version = source_version
        self.port = port
        self.display = display or AirPlayDisplayConfig()
        self.cluster = cluster if cluster is not None else AirPlayClusterConfig()
        self.entertainment_sample_rate = entertainment_sample_rate
        self.microphone = microphone
        self.microphone_input = microphone_input or "system"
        self.audio_output = audio_output or "system"
        self.music_volume = _volume_percent(music_volume)
        self.app_volume = _volume_percent(app_volume)
        self.disable_audio_output = disable_audio_output
