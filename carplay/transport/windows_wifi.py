"""Windows Wi-Fi hotspot for wireless CarPlay (Mobile Hotspot WinRT API).

Owns the AP lifetime and reports the address the iPhone must reach for AirPlay.
"""

from __future__ import annotations

import ctypes
import socket
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

# Windows' Internet Connection Sharing always numbers its private side
# 192.168.137.0/24, with the host at .1.
HOTSPOT_SUBNET_PREFIX = "192.168.137."
DEFAULT_HOTSPOT_IP = "192.168.137.1"

STATUS_STARTED = "started"
STATUS_ALREADY_ACTIVE = "already_active"
STATUS_FAILED = "failed"
STATUS_UNSUPPORTED = "unsupported"
SECURITY_WPA2 = 2


@dataclass
class WindowsHotspotResult:
    """Outcome of starting the Windows Mobile Hotspot."""

    status: str
    detail: str = ""
    ip: Optional[str] = None
    # Real channel Windows assigned to the AP (0 when it could not be read).
    channel: int = 0
    # BSSID (AP radio MAC) that iOS needs to identify the network reliably.
    bssid: Optional[bytes] = None

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_STARTED, STATUS_ALREADY_ACTIVE)


def _winrt():
    """Imports the WinRT projection lazily so Linux never pays for it."""
    from winrt.windows.networking.connectivity import NetworkInformation
    from winrt.windows.networking.networkoperators import (
        NetworkOperatorTetheringAccessPointConfiguration,
        NetworkOperatorTetheringManager,
        TetheringWiFiAuthenticationKind,
        TetheringWiFiBand,
    )

    return (
        NetworkInformation,
        NetworkOperatorTetheringManager,
        NetworkOperatorTetheringAccessPointConfiguration,
        TetheringWiFiBand,
        TetheringWiFiAuthenticationKind,
    )


def _stop_tethering(manager) -> None:
    """Stops tethering cleanly, awaiting the WinRT IAsyncOperation."""
    import asyncio

    async def _stop():
        await manager.stop_tethering_async()

    asyncio.run(_stop())


class WindowsHotspotManager:
    """Starts/stops the Windows Mobile Hotspot and finds its host address."""

    @staticmethod
    def _connection_profile():
        NetworkInformation, *_ = _winrt()
        profile = NetworkInformation.get_internet_connection_profile()
        if profile is not None:
            return profile
        # No Internet is not fatal for a local CarPlay link; share any
        # connected profile the system reports instead.
        try:
            for candidate in NetworkInformation.get_connection_profiles():
                return candidate
        except Exception:
            pass
        raise RuntimeError("Windows no tiene ninguna conexión de red que compartir")

    @classmethod
    def _manager(cls):
        _, NetworkOperatorTetheringManager, *_ = _winrt()
        return NetworkOperatorTetheringManager.create_from_connection_profile(
            cls._connection_profile()
        )

    @classmethod
    def get_tethering_clients(cls) -> list[dict]:
        """Returns connected client details: [{'mac': str, 'ips': list[str]}]."""
        try:
            mgr = cls._manager()
            clients = mgr.get_tethering_clients()
            out = []
            for c in clients:
                ips = []
                for h in getattr(c, "host_names", []):
                    raw = (
                        getattr(h, "raw_name", None)
                        or getattr(h, "canonical_name", None)
                        or getattr(h, "name", None)
                    )
                    if raw:
                        ips.append(str(raw))
                mac = str(getattr(c, "mac_address", "") or "")
                out.append({"mac": mac, "ips": ips})
            return out
        except Exception:
            return []

    @staticmethod
    def get_hotspot_ip() -> Optional[str]:
        """IPv4 address assigned to the Mobile Hotspot adapter, if any."""
        try:
            import psutil

            addresses = []
            for _iface, addrs in psutil.net_if_addrs().items():
                for addr in addrs:
                    if addr.family.name == "AF_INET" and addr.address.startswith(
                        HOTSPOT_SUBNET_PREFIX
                    ):
                        addresses.append(addr.address)
            if not addresses:
                return None
            return DEFAULT_HOTSPOT_IP if DEFAULT_HOTSPOT_IP in addresses else addresses[0]
        except Exception:
            return None

    @staticmethod
    def _adapter_guids_for_ip(ip: str) -> list[str]:
        """GUIDs of the adapters that own ``ip`` (GetAdaptersAddresses)."""
        try:
            from ctypes import wintypes
        except Exception:
            return []

        class SOCKET_ADDRESS(ctypes.Structure):
            _fields_ = [
                ("lpSockaddr", ctypes.c_void_p),
                ("iSockaddrLength", ctypes.c_int),
            ]

        class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
            pass

        IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
            ("Length", wintypes.ULONG),
            ("Flags", wintypes.DWORD),
            ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
            ("Address", SOCKET_ADDRESS),
        ]

        class IP_ADAPTER_ADDRESSES(ctypes.Structure):
            pass

        IP_ADAPTER_ADDRESSES._fields_ = [
            ("Length", wintypes.ULONG),
            ("IfIndex", wintypes.DWORD),
            ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES)),
            ("AdapterName", ctypes.c_char_p),
            ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ]

        class SOCKADDR_IN(ctypes.Structure):
            _fields_ = [
                ("sin_family", ctypes.c_ushort),
                ("sin_port", ctypes.c_ushort),
                ("sin_addr", ctypes.c_ubyte * 4),
                ("sin_zero", ctypes.c_ubyte * 8),
            ]

        try:
            iphlpapi = ctypes.WinDLL("iphlpapi.dll")
            iphlpapi.GetAdaptersAddresses.argtypes = [
                wintypes.ULONG,
                wintypes.ULONG,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.ULONG),
            ]
            iphlpapi.GetAdaptersAddresses.restype = wintypes.ULONG

            size = wintypes.ULONG(15000)
            buffer = None
            for _ in range(3):
                buffer = ctypes.create_string_buffer(size.value)
                rc = iphlpapi.GetAdaptersAddresses(
                    0,  # AF_UNSPEC
                    0x100,  # GAA_FLAG_INCLUDE_ALL_INTERFACES
                    None,
                    buffer,
                    ctypes.byref(size),
                )
                if rc == 0:
                    break
                if rc != 111:  # ERROR_BUFFER_OVERFLOW
                    return []
            else:
                return []

            found: list[str] = []
            adapter = ctypes.cast(buffer, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
            while adapter:
                entry = adapter.contents
                unicast = entry.FirstUnicastAddress
                owns_ip = False
                while unicast:
                    sockaddr = unicast.contents.Address
                    if sockaddr.lpSockaddr and sockaddr.iSockaddrLength >= 16:
                        addr = ctypes.cast(
                            sockaddr.lpSockaddr, ctypes.POINTER(SOCKADDR_IN)
                        ).contents
                        if addr.sin_family == 2 and socket.inet_ntoa(
                            bytes(addr.sin_addr)
                        ) == ip:
                            owns_ip = True
                    unicast = unicast.contents.Next
                if owns_ip and entry.AdapterName:
                    found.append(entry.AdapterName.decode("ascii").strip("{}"))
                adapter = entry.Next
            return found
        except Exception:
            return []

    @staticmethod
    def _wlan_channel(guid: str) -> Optional[int]:
        """Reads the operating channel of a WLAN interface via WlanQueryInterface."""
        try:
            from ctypes import wintypes
        except Exception:
            return None

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        interface = GUID()
        parsed = uuid.UUID(guid)
        interface.Data1, interface.Data2, interface.Data3 = (
            parsed.fields[0],
            parsed.fields[1],
            parsed.fields[2],
        )
        for index, byte in enumerate(parsed.bytes[8:]):
            interface.Data4[index] = byte

        handle = wintypes.HANDLE()
        negotiated = wintypes.DWORD()
        wlanapi = None
        try:
            wlanapi = ctypes.WinDLL("wlanapi.dll")
            wlanapi.WlanOpenHandle.argtypes = [
                wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.HANDLE),
            ]
            wlanapi.WlanOpenHandle.restype = wintypes.DWORD
            if (
                wlanapi.WlanOpenHandle(
                    2, None, ctypes.byref(negotiated), ctypes.byref(handle)
                )
                != 0
            ):
                return None

            size = wintypes.DWORD()
            data = ctypes.c_void_p()
            value_type = wintypes.DWORD()
            wlanapi.WlanQueryInterface.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(GUID),
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(wintypes.DWORD),
            ]
            wlanapi.WlanQueryInterface.restype = wintypes.DWORD
            # 8 = wlan_intf_opcode_channel_number
            rc = wlanapi.WlanQueryInterface(
                handle,
                ctypes.byref(interface),
                8,
                None,
                ctypes.byref(size),
                ctypes.byref(data),
                ctypes.byref(value_type),
            )
            if rc != 0 or size.value < 4:
                return None
            try:
                channel = ctypes.cast(data, ctypes.POINTER(wintypes.ULONG)).contents.value
                return channel if 0 < channel < 200 else None
            finally:
                wlanapi.WlanFreeMemory.argtypes = [ctypes.c_void_p]
                wlanapi.WlanFreeMemory(data)
        except Exception:
            return None
        finally:
            if wlanapi is not None and handle:
                wlanapi.WlanCloseHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
                wlanapi.WlanCloseHandle(handle, None)

    @classmethod
    def get_ap_channel(cls, ip: Optional[str] = None) -> Optional[int]:
        """Returns the channel of the AP that owns ``ip``, if Windows exposes it."""
        for guid in cls._adapter_guids_for_ip(ip or DEFAULT_HOTSPOT_IP):
            channel = cls._wlan_channel(guid)
            if channel:
                return channel
        return None

    @staticmethod
    def get_hotspot_bssid(ip: Optional[str] = None) -> Optional[bytes]:
        """MAC of the AP interface; Windows uses it as the BSSID."""
        try:
            import psutil

            wanted = ip or DEFAULT_HOTSPOT_IP
            for _iface, addrs in psutil.net_if_addrs().items():
                if not any(
                    addr.family.name == "AF_INET" and addr.address == wanted
                    for addr in addrs
                ):
                    continue
                for addr in addrs:
                    if getattr(addr.family, "name", "") not in (
                        "AF_LINK",
                        "AF_PACKET",
                    ):
                        continue
                    digits = addr.address.replace("-", "").replace(":", "")
                    if len(digits) == 12:
                        return bytes.fromhex(digits)
            return None
        except Exception:
            return None

    @staticmethod
    def _wait_for(probe, timeout_s: float, sleep, fallback=None):
        """Polls `probe` every 0.5 s until it returns a value or the deadline passes."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            value = probe()
            if value:
                return value
            sleep(0.5)
        return probe() or fallback

    @classmethod
    def _wait_for_channel(cls, ip: str, timeout_s: float, sleep) -> int:
        return cls._wait_for(lambda: cls.get_ap_channel(ip), timeout_s, sleep, 0)

    @classmethod
    def _wait_for_bssid(cls, ip: str, timeout_s: float, sleep):
        return cls._wait_for(lambda: cls.get_hotspot_bssid(ip), timeout_s, sleep)

    @classmethod
    def _wait_for_ip(cls, timeout_s: float, ip_provider, sleep):
        return cls._wait_for(ip_provider, timeout_s, sleep)

    @classmethod
    def _configure_and_start(cls, manager, ssid: str, password: str, band) -> str:
        """(Re)configures the AP and returns an error string, or '' on success."""
        NetworkOperatorTetheringAccessPointConfiguration = _winrt()[2]
        config = NetworkOperatorTetheringAccessPointConfiguration()
        config.ssid = ssid
        config.passphrase = password
        config.band = band
        # The iAP2 Wi-Fi group tells iOS this is a WPA2 network (security=2).
        # Windows 11 can default the soft AP to WPA3/transition mode, which
        # makes iOS ignore the credentials and refuse to auto-join.
        try:
            config.authentication_kind = _winrt()[4].WPA2
        except Exception:
            pass

        import asyncio

        async def run():
            await manager.configure_access_point_async(config)
            return await manager.start_tethering_async()

        result = asyncio.run(run())
        if result.status.name not in ("SUCCESS", "ALREADY_ON"):
            return getattr(result, "additional_error_message", "") or result.status.name
        return ""

    @classmethod
    def start_hotspot(
        cls,
        ssid: str,
        password: str,
        channel: int = 0,
        *,
        timeout_s: float = 15.0,
        manager=None,
        ip_provider: Optional[Callable[[], Optional[str]]] = None,
        sleep: Callable[[float], None] = time.sleep,
        settle_s: float = 3.0,
        force_restart: bool = False,
        prefer_5ghz: bool = True,
    ) -> WindowsHotspotResult:
        """Starts a WPA2 AP and waits until ICS gives it its IPv4 address.

        Windows may report the tethering operation as successful before ICS
        finishes; a stop/start cycle then publishes 192.168.137.1. This is
        exactly what the Mobile Hotspot settings UI does on first use.

        Wireless CarPlay uses 5 GHz, so the AP asks for that band by default
        (the WinRT API only exposes a band, not a channel). If the adapter's
        soft AP cannot do 5 GHz, one automatic fallback keeps the AP usable.
        """
        ssid = (ssid or "").strip()
        if not ssid:
            return WindowsHotspotResult(STATUS_FAILED, "SSID del hotspot vacío")
        if not 8 <= len(password or "") <= 63:
            return WindowsHotspotResult(
                STATUS_FAILED, "La clave WPA2 debe tener entre 8 y 63 caracteres"
            )

        try:
            if manager is None:
                manager = cls._manager()
            TetheringWiFiBand = _winrt()[3]
            if channel <= 0:
                # Wireless CarPlay is a 5 GHz feature. The WinRT API exposes
                # the band but not the channel; Windows picks the channel.
                band = (
                    TetheringWiFiBand.FIVE_GIGAHERTZ
                    if prefer_5ghz
                    else TetheringWiFiBand.AUTO
                )
            elif channel <= 14:
                band = TetheringWiFiBand.TWO_POINT_FOUR_GIGAHERTZ
            else:
                band = TetheringWiFiBand.FIVE_GIGAHERTZ
            ip_provider = ip_provider or cls.get_hotspot_ip
        except Exception as e:
            return WindowsHotspotResult(STATUS_UNSUPPORTED, str(e))

        try:
            # Reading the AP config can fail while Windows is transitioning;
            # treat that as "needs (re)configuration" instead of giving up.
            try:
                current = manager.get_current_access_point_configuration()
                # Keep a running AP with the same credentials, whatever band it
                # chose: restarting it on every launch is what left the phone
                # without a network for several seconds.
                same_config = (
                    current.ssid == ssid and current.passphrase == password
                )
                # WPA3-only would reject the WPA2 credentials sent in 0x5703;
                # WPA3 transition mode still accepts WPA2 and is safe to reuse.
                wpa3_only = int(getattr(current, "authentication_kind", 0) or 0) == 2
            except Exception:
                same_config = False
                wpa3_only = False
            state_on = getattr(manager.tethering_operational_state, "name", "") == "ON"
            if state_on and same_config and not wpa3_only and not force_restart:
                ip = ip_provider()
                if ip:
                    return WindowsHotspotResult(
                        STATUS_ALREADY_ACTIVE,
                        "AP ya activo",
                        ip=ip,
                        channel=cls._wait_for_channel(ip, 5.0, sleep),
                        bssid=cls._wait_for_bssid(ip, 5.0, sleep),
                    )

            if state_on:
                # A previous AP (other SSID, or this one without ICS, or forced restart)
                # must be stopped so Windows reconfigures the radio and DHCP cleanly.
                _stop_tethering(manager)
                sleep(1.0)

            try:
                error = cls._configure_and_start(manager, ssid, password, band)
            except Exception as exc:
                error = str(exc)
            if error and band == TetheringWiFiBand.FIVE_GIGAHERTZ:
                # Many Soft AP drivers report 5 GHz but cannot host it. One
                # fallback keeps the AP usable instead of failing the session.
                print(
                    "[Hotspot] La banda de 5 GHz no está disponible en este "
                    f"adaptador ({error}); reintentando en banda automática..."
                )
                try:
                    if getattr(manager.tethering_operational_state, "name", "") == "ON":
                        _stop_tethering(manager)
                        sleep(1.0)
                except Exception:
                    pass
                band = TetheringWiFiBand.AUTO
                error = cls._configure_and_start(manager, ssid, password, band)
            if error:
                return WindowsHotspotResult(STATUS_FAILED, error)

            ip = cls._wait_for_ip(timeout_s, ip_provider, sleep)
            if not ip and getattr(manager.tethering_operational_state, "name", "") == "ON":
                # ICS never published an address on the first start.
                _stop_tethering(manager)
                sleep(1.0)
                error = cls._configure_and_start(manager, ssid, password, band)
                if error:
                    return WindowsHotspotResult(STATUS_FAILED, error)
                ip = cls._wait_for_ip(timeout_s, ip_provider, sleep)
        except Exception as e:
            return WindowsHotspotResult(STATUS_FAILED, str(e))

        if not ip:
            return WindowsHotspotResult(
                STATUS_FAILED,
                "Windows activó el AP pero no asignó la IP del hotspot (192.168.137.1)",
            )
        channel = cls._wait_for_channel(ip, 10.0, sleep)
        if channel <= 0:
            # A freshly started SoftAP can report ON/IP before WLAN AutoConfig
            # publishes the operating channel. One clean restart (not an app
            # restart) is what makes the beacon visible on affected drivers.
            print(
                "[Hotspot] Windows no reportó el canal del AP; reiniciando el "
                "punto de acceso una vez..."
            )
            try:
                _stop_tethering(manager)
                sleep(1.0)
                error = cls._configure_and_start(manager, ssid, password, band)
                if not error:
                    ip = cls._wait_for_ip(timeout_s, ip_provider, sleep) or ip
                    channel = cls._wait_for_channel(ip, 10.0, sleep)
            except Exception:
                pass
        # A freshly started SoftAP can report ON/IP before the radio is
        # beaconing. Give WLAN AutoConfig a moment and re-read the values the
        # iPhone will use; reusing an already-active AP skips this delay.
        if settle_s > 0:
            sleep(settle_s)
            channel = cls.get_ap_channel(ip) or channel
        bssid = cls._wait_for_bssid(ip, 5.0, sleep)
        return WindowsHotspotResult(
            STATUS_STARTED,
            "AP iniciado",
            ip=ip,
            channel=channel,
            bssid=bssid,
        )

    @classmethod
    def restart_hotspot(
        cls,
        ssid: str,
        password: str,
        channel: int = 0,
        *,
        timeout_s: float = 15.0,
        manager=None,
        ip_provider: Optional[Callable[[], Optional[str]]] = None,
        sleep: Callable[[float], None] = time.sleep,
        settle_s: float = 2.0,
    ) -> WindowsHotspotResult:
        """Restarts the Mobile Hotspot cleanly in-process."""
        try:
            if manager is None:
                manager = cls._manager()
            if getattr(manager.tethering_operational_state, "name", "") == "ON":
                _stop_tethering(manager)
                sleep(1.5)
        except Exception:
            pass

        return cls.start_hotspot(
            ssid=ssid,
            password=password,
            channel=channel,
            timeout_s=timeout_s,
            manager=manager,
            ip_provider=ip_provider,
            sleep=sleep,
            settle_s=settle_s,
            force_restart=True,
        )

    @classmethod
    def stop_hotspot(cls, manager=None) -> None:
        """Stops the AP; safe to call when it was not started by us."""
        try:
            if manager is None:
                manager = cls._manager()
            if getattr(manager.tethering_operational_state, "name", "") == "ON":
                _stop_tethering(manager)
        except Exception:
            pass
