"""Windows Bluetooth RFCOMM transport for Wireless CarPlay.

Linux uses BlueZ (``linux_bluetooth.py``) to publish an SDP CarPlay profile and
to connect to the iPhone. Windows has no BlueZ: once the iPhone is paired, the
Bluetooth stack already exposes the phone's own ``Wireless iAP`` service
(UUID ``00000000-deca-fade-deca-deafdecacafe``). The receiver connects to that
RFCOMM service as a client, then the existing iAP2 / MFi / wireless session
code runs unchanged over the resulting byte stream.

This module is Windows-only; importing it on another OS is harmless and every
entry point degrades to a no-op/None.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import select
import socket
import subprocess
import threading
import time
import uuid
from typing import Callable, List, Optional, Tuple

from carplay.utils.redact import redact_id

try:
    from carplay.utils.platform import IS_WINDOWS
except Exception:  # pragma: no cover - platform helper always present in-tree
    IS_WINDOWS = os.name == "nt"

CARPLAY_CLIENT_UUID = "00000000-deca-fade-deca-deafdecacafe"
CARPLAY_CLIENT_UUID_BYTES = uuid.UUID(CARPLAY_CLIENT_UUID).bytes_le
CARPLAY_CLIENT_INSTANCE_PREFIX = "bthenum\\{00000000-deca-fade-deca-deafdecacafe}"
DEFAULT_RFCOMM_CHANNELS = (1, 2, 3, 4, 5, 25)
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
_PNP_CACHE_LOCK = threading.Lock()
_PNP_CACHE: dict = {"at": 0.0, "value": None}


# ---------------------------------------------------------------------------
# Small pure helpers (unit-tested without hardware)
# ---------------------------------------------------------------------------


def normalize_bt_address(value) -> Optional[str]:
    """Returns ``AA:BB:CC:DD:EE:FF`` from common Bluetooth address formats."""
    if not value:
        return None
    digits = re.sub(r"[^0-9A-Fa-f]", "", str(value))
    if len(digits) != 12:
        return None
    digits = digits.upper()
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def bt_address_to_int(address: str) -> int:
    """Converts a Bluetooth address to the little-endian BTH_ADDR integer."""
    clean = re.sub(r"[^0-9A-Fa-f]", "", address or "")
    return int(clean, 16) if clean else 0


def parse_pnp_devices(raw: str) -> List[dict]:
    """Parses ``Get-PnpDevice | Select FriendlyName,InstanceId | ConvertTo-Json``.

    PowerShell emits a bare object for one result and an array otherwise.
    """
    if not raw or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    out: List[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("FriendlyName") or "").strip()
        instance = str(item.get("InstanceId") or "").strip()
        if instance:
            out.append({"name": name, "instance_id": instance})
    return out


def _mac_from_instance(instance_id: str) -> Optional[str]:
    """Extracts the remote device address from a BTHENUM instance id."""
    # CarPlay service: ...\7&19F7099A&0&C4C17D69700C_C00000000
    match = re.search(r"&0&([0-9A-Fa-f]{12})(?:_C[0-9A-Fa-f]+)?$", instance_id)
    if match:
        return normalize_bt_address(match.group(1))
    # Paired device: BTHENUM\DEV_C4C17D69700C\...
    match = re.search(r"\\DEV_([0-9A-Fa-f]{12})", instance_id, re.IGNORECASE)
    if match:
        return normalize_bt_address(match.group(1))
    # Bluetooth#Bluetooth<local>-<remote> container ids.
    match = re.search(r"Bluetooth[0-9A-Fa-f:]{17}-([0-9A-Fa-f:]{17})", instance_id)
    if match:
        return normalize_bt_address(match.group(1))
    return None


def select_iphone_device(
    devices: List[dict], preferred_address: Optional[str] = None
) -> Optional[Tuple[str, str, bool]]:
    """Picks the paired iPhone from PnP entries.

    Returns ``(address, name, exposes_carplay_service)``. A phone that exposes
    the CarPlay ``Wireless iAP`` service wins over a phone that is only paired.
    """
    names_by_mac = {}
    for dev in devices:
        if dev["instance_id"].upper().startswith("BTHENUM\\DEV_"):
            mac = _mac_from_instance(dev["instance_id"])
            if mac:
                names_by_mac[mac] = dev["name"] or names_by_mac.get(mac, "")

    candidates = []
    for dev in devices:
        instance = dev["instance_id"]
        is_service = instance.lower().startswith(CARPLAY_CLIENT_INSTANCE_PREFIX)
        mac = _mac_from_instance(instance)
        if not mac:
            continue
        candidates.append((mac, is_service))

    preferred = normalize_bt_address(preferred_address) if preferred_address else None
    if preferred:
        for mac, is_service in candidates:
            if mac == preferred:
                return mac, names_by_mac.get(mac, ""), is_service
        if preferred in names_by_mac:
            return preferred, names_by_mac[preferred], False

    # 1) Exposes the CarPlay client service (strongest signal).
    for mac, is_service in candidates:
        if is_service:
            return mac, names_by_mac.get(mac, ""), True

    # 2) Any paired device whose name looks like an iPhone.
    for mac, name in names_by_mac.items():
        if "iphone" in (name or "").lower():
            return mac, name, False

    # 3) A single paired device.
    if len(names_by_mac) == 1:
        mac = next(iter(names_by_mac))
        return mac, names_by_mac[mac], False
    return None


def parse_sdp_rfcomm_channel(blob: bytes) -> Optional[int]:
    """Extracts the RFCOMM channel from a raw SDP record.

    The iPhone's CarPlay record has the shape
    ``SEQUENCE { UUID L2CAP(0x0100), SEQUENCE { UUID RFCOMM(0x0003), UINT8 channel } }``.
    """
    if not blob:
        return None
    # Only accept records that declare the CarPlay client service.
    if CARPLAY_CLIENT_UUID_BYTES not in blob:
        return None
    # 35 05 = SEQUENCE len 5, 19 0003 = UUID16 RFCOMM, 08 = UINT8
    pattern = b"\x35\x05\x19\x00\x03\x08"
    idx = blob.find(pattern)
    if idx >= 0 and idx + len(pattern) < len(blob):
        return int(blob[idx + len(pattern)])
    # Some stacks encode the channel with a 16-bit length prefix (35 06 19 0003 09 00 XX).
    pattern = b"\x19\x00\x03\x09\x00"
    idx = blob.find(pattern)
    if idx >= 0 and idx + len(pattern) < len(blob):
        return int(blob[idx + len(pattern)])
    return None


# ---------------------------------------------------------------------------
# Windows API access
# ---------------------------------------------------------------------------


def _run_powershell(script: str, timeout: float = 8.0) -> str:
    if not IS_WINDOWS:
        return ""
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        if res.returncode == 0:
            return res.stdout or ""
    except Exception:
        pass
    return ""


def list_bluetooth_pnp_devices(use_cache: bool = True) -> List[dict]:
    """Returns present BTHENUM/Bluetooth PnP entries (never raises)."""
    now = time.monotonic()
    if use_cache:
        with _PNP_CACHE_LOCK:
            cached = _PNP_CACHE.get("value")
            if cached is not None and now - float(_PNP_CACHE.get("at") or 0.0) < 5.0:
                return list(cached)
    raw = _run_powershell(
        "Get-PnpDevice -PresentOnly | "
        "Where-Object { $_.InstanceId -like 'BTHENUM*' -or $_.Class -eq 'Bluetooth' } | "
        "Select-Object FriendlyName,InstanceId | ConvertTo-Json -Compress"
    )
    devices = parse_pnp_devices(raw)
    if use_cache:
        with _PNP_CACHE_LOCK:
            _PNP_CACHE["at"] = now
            _PNP_CACHE["value"] = list(devices)
    return devices


def get_local_bluetooth_mac() -> Optional[str]:
    """Local Bluetooth adapter address (works while the PAN is disconnected)."""
    raw = _run_powershell(
        "(Get-NetAdapter -Name '*Bluetooth*' -ErrorAction SilentlyContinue | "
        "Select-Object -First 1 -ExpandProperty MacAddress)"
    )
    mac = normalize_bt_address(raw)
    if mac:
        return mac
    raw = _run_powershell(
        "(Get-CimInstance Win32_NetworkAdapter | "
        "Where-Object { $_.Name -like '*Bluetooth*' } | "
        "Select-Object -First 1 -ExpandProperty MACAddress)"
    )
    return normalize_bt_address(raw)


def find_paired_iphone(preferred_address: Optional[str] = None):
    """Returns ``(address, name, exposes_carplay_service)`` or None."""
    if not IS_WINDOWS:
        return None
    return select_iphone_device(list_bluetooth_pnp_devices(), preferred_address)


# -- SDP channel from the Bluetooth registry cache --------------------------


def _registry_cached_sdp_records(address: str) -> List[bytes]:
    if not IS_WINDOWS:
        return []
    mac = re.sub(r"[^0-9A-Fa-f]", "", address or "").upper()
    if len(mac) != 12:
        return []
    try:
        import winreg
    except Exception:
        return []
    base = (
        r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices"
        rf"\{mac}"
    )
    records: List[bytes] = []
    for sub in ("CachedServices", "DynamicCachedServices"):
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base + "\\" + sub)
        except Exception:
            continue
        try:
            index = 0
            while True:
                try:
                    _name, value, _kind = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                if isinstance(value, (bytes, bytearray)) and value:
                    records.append(bytes(value))
        finally:
            try:
                key.Close()
            except Exception:
                pass
    return records


def find_rfcomm_channel(address: str) -> Optional[int]:
    """Finds the iPhone's CarPlay RFCOMM channel, if cached by Windows."""
    for blob in _registry_cached_sdp_records(address):
        channel = parse_sdp_rfcomm_channel(blob)
        if channel:
            return channel
    return None


# -- RFCOMM client -----------------------------------------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SOCKADDR_BTH(ctypes.Structure):
    """Windows ``SOCKADDR_BTH`` (packed, 30 bytes on x86/x64)."""

    _pack_ = 1
    _fields_ = [
        ("addressFamily", ctypes.c_ushort),
        ("btAddr", ctypes.c_ulonglong),
        ("serviceClassId", _GUID),
        ("port", ctypes.c_ulong),
    ]


AF_BTH = 32
BTHPROTO_RFCOMM = 3


def _ws2():
    if not IS_WINDOWS:
        return None
    try:
        ws2_32 = ctypes.WinDLL("ws2_32", use_last_error=True)
    except Exception:
        return None
    ws2_32.WSASocketW.restype = ctypes.c_void_p
    ws2_32.WSASocketW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    ws2_32.connect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    ws2_32.closesocket.argtypes = [ctypes.c_void_p]
    return ws2_32


def connect_rfcomm(address: str, channel: int, timeout: float = 5.0) -> socket.socket:
    """Opens a Windows RFCOMM connection to ``address:channel``.

    Python's socket module does not expose ``AF_BTH`` on Windows, so the
    connect is performed through Winsock and the resulting SOCKET is wrapped
    in a normal Python socket object for the rest of the app.
    """
    ws2_32 = _ws2()
    if ws2_32 is None:
        raise OSError("Bluetooth RFCOMM is only available on Windows")
    target = normalize_bt_address(address)
    if not target:
        raise ValueError(f"Invalid Bluetooth address: {address!r}")
    handle = ws2_32.WSASocketW(AF_BTH, socket.SOCK_STREAM, BTHPROTO_RFCOMM, None, 0, 0)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "WSASocket(AF_BTH) failed")
    sockaddr = SOCKADDR_BTH()
    sockaddr.addressFamily = AF_BTH
    sockaddr.btAddr = bt_address_to_int(target)
    sockaddr.port = int(channel)
    rc = ws2_32.connect(handle, ctypes.byref(sockaddr), ctypes.sizeof(sockaddr))
    if rc != 0:
        err = ctypes.get_last_error()
        ws2_32.closesocket(handle)
        raise OSError(err, f"RFCOMM connect to {target} channel {channel} failed")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM, fileno=int(handle))
    sock.settimeout(timeout)
    return sock


class WindowsRfcommStream:
    """Serialises RFCOMM reads/writes on one select-driven worker thread.

    A blocking ``recv`` on a Windows RFCOMM socket stalls a concurrent
    ``sendall`` (observed on Windows 11 + iPhone). Reads therefore wait in
    ``select`` and both directions take the same lock, so a send never races
    an outstanding blocking read.
    """

    def __init__(self, sock: socket.socket, on_close: Optional[Callable[[], None]] = None):
        self.sock = sock
        self.on_close = on_close
        self._lock = threading.Lock()
        self._callback: Optional[Callable[[bytes], None]] = None
        self._closed = False
        self._thread: Optional[threading.Thread] = None
        try:
            self.sock.settimeout(None)
        except Exception:
            pass

    def start(self, callback: Callable[[bytes], None]):
        self._callback = callback
        self._thread = threading.Thread(
            target=self._io_loop, daemon=True, name="CarPlay-WinBTRFCOMM"
        )
        self._thread.start()

    def _io_loop(self):
        while not self._closed:
            try:
                readable, _, _ = select.select([self.sock], [], [], 0.1)
            except Exception:
                break
            if not readable:
                continue
            with self._lock:
                if self._closed:
                    break
                try:
                    chunk = self.sock.recv(4096)
                except OSError:
                    break
            if not chunk:
                break
            callback = self._callback
            if callback:
                try:
                    callback(chunk)
                except Exception:
                    pass
        self.close()

    def send(self, data: bytes):
        if self._closed:
            raise OSError("RFCOMM stream closed")
        with self._lock:
            if self._closed:
                raise OSError("RFCOMM stream closed")
            self.sock.sendall(data)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.sock.close()
        except Exception:
            pass
        callback = self.on_close
        if callback:
            try:
                callback()
            except Exception:
                pass


class WindowsBluetoothRfcommServer:
    """Connects to the paired iPhone's Wireless iAP RFCOMM service.

    Exposes the same ``on_duplex_stream(send_func, register_reader)`` contract
    as ``LinuxBluetoothRfcommServer`` so the wireless iAP2 orchestration in
    ``main.py`` is shared.
    """

    def __init__(
        self,
        on_duplex_stream: Callable[[Callable[[bytes], None], Callable], None],
        device_name: str = "CarPlay Windows",
        iphone_address: Optional[str] = None,
    ):
        self.on_duplex_stream = on_duplex_stream
        self.device_name = device_name
        self.iphone_address = normalize_bt_address(iphone_address) if iphone_address else None
        self.running = False
        self._stream: Optional[WindowsRfcommStream] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._warned_missing_phone = False

    @property
    def is_connected(self) -> bool:
        stream = self._stream
        return bool(stream and not stream._closed)

    def start(self):
        if not IS_WINDOWS:
            print("[Bluetooth] Windows RFCOMM no disponible en esta plataforma.")
            return
        self.running = True
        self._thread = threading.Thread(
            target=self._connector_loop, daemon=True, name="CarPlay-WinBTConnector"
        )
        self._thread.start()
        print("[Bluetooth] Buscando un iPhone emparejado con el servicio 'Wireless iAP'...")

    def stop(self):
        self.running = False
        stream = self._stream
        if stream:
            stream.close()
        self._stream = None

    def _find_target(self):
        return find_paired_iphone(self.iphone_address)

    def _connector_loop(self):
        backoff = 1.0
        while self.running:
            if not self.is_connected:
                try:
                    target = self._find_target()
                except Exception as exc:
                    print(f"[Bluetooth] Aviso buscando el iPhone: {exc}")
                    target = None
                if target:
                    address, name, has_service = target
                    if not has_service:
                        if not self._warned_missing_phone:
                            print(
                                "[Bluetooth] El iPhone está emparejado, pero Windows no ve su "
                                "servicio CarPlay. Empareja de nuevo el iPhone (Ajustes > Bluetooth) "
                                "para que aparezca 'Wireless iAP'."
                            )
                            self._warned_missing_phone = True
                    else:
                        if self._connect(address, name):
                            backoff = 1.0
                            continue
                else:
                    if not self._warned_missing_phone:
                        print(
                            "[Bluetooth] No hay iPhone emparejado. Empareja el iPhone en "
                            "Configuración de Windows > Bluetooth y dispositivos."
                        )
                        self._warned_missing_phone = True
            time.sleep(backoff)
            backoff = min(4.0, backoff + 0.5)

    def _connect(self, address: str, name: str) -> bool:
        channel = find_rfcomm_channel(address)
        channels = []
        if channel:
            channels.append(channel)
        channels.extend(c for c in DEFAULT_RFCOMM_CHANNELS if c not in channels)
        for ch in channels:
            if not self.running or self.is_connected:
                return False
            try:
                sock = connect_rfcomm(address, ch, timeout=5.0)
            except OSError as exc:
                # 10048/10049 while the phone still holds the previous RFCOMM
                # session: retry later instead of hammering every channel.
                if getattr(exc, "errno", None) in (10048, 10049, 10060, 10061):
                    return False
                continue
            except Exception:
                continue
            print(
                f"[Bluetooth] Conectado al iPhone '{name}' "
                f"({redact_id(address)}) por RFCOMM canal {ch}."
            )
            self._handle(sock, name, address)
            return True
        return False

    def _handle(self, sock: socket.socket, name: str, address: str):
        stream = WindowsRfcommStream(sock)
        with self._lock:
            self._stream = stream

        def on_close():
            with self._lock:
                if self._stream is stream:
                    self._stream = None
            print(f"[Bluetooth] Canal RFCOMM cerrado con {name or redact_id(address)}.")

        stream.on_close = on_close

        def send_func(data: bytes):
            stream.send(data)

        def register_reader(callback: Callable[[bytes], None]):
            stream.start(callback)

        self.on_duplex_stream(send_func, register_reader)
