"""Windows wireless CarPlay preparation.

Windows mirrors Linux: the host creates its own Wi-Fi hotspot (SSID, WPA2 key
and channel come from the same options/settings file), then announces the
hotspot address to iOS over Bluetooth iAP2. Linux does not use this module.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Optional

from carplay.transport.windows_wifi import (
    DEFAULT_HOTSPOT_IP,
    SECURITY_WPA2,
    STATUS_ALREADY_ACTIVE,
    WindowsHotspotManager,
)


def default_connection_mode() -> str:
    """Default connection mode for CarPlay: 'all' to monitor both wireless and USB."""
    return "all"


def add_windows_arguments(parser: argparse.ArgumentParser, saved_cfg: dict) -> None:
    """Registers the Windows-only Bluetooth options with persisted defaults."""
    parser.add_argument(
        "--iphone-bt-address",
        type=str,
        default=saved_cfg.get("iphone_bt_address") or None,
        help="Windows: Bluetooth address of the paired iPhone (default: auto-detect)",
    )


@dataclass
class WindowsWirelessSetup:
    """The parameters sent to iOS plus the AP state used for cleanup."""

    wireless_params: Optional[dict]
    blocked_reason: Optional[str]
    hotspot_ip: str = DEFAULT_HOTSPOT_IP
    started: bool = False


def prepare_windows_wireless(args: argparse.Namespace) -> WindowsWirelessSetup:
    """Starts the Windows Mobile Hotspot and builds the iAP2 wireless group.

    iOS needs the channel Windows actually assigned; announcing 0 makes it
    skip the network even when SSID and passphrase are correct.
    """
    ssid = (args.wifi_ssid or "").strip()
    password = args.wifi_password or ""
    channel = args.wifi_channel or 0
    preference = f"Canal {channel}" if channel else "5 GHz (preferida)"
    print(f"[Hotspot] Iniciando punto de acceso Wi-Fi de Windows (SSID: {ssid}, Preferencia: {preference})...")

    result = WindowsHotspotManager.start_hotspot(ssid=ssid, password=password, channel=channel)
    if not result.ok:
        print(f"[Hotspot] Aviso: no se pudo iniciar el punto de acceso: {result.detail}")
        print("          Comprueba que el adaptador Wi-Fi admite Mobile Hotspot y que hay una conexión activa que compartir.")
        return WindowsWirelessSetup(None, f"Sin punto de acceso Wi-Fi: {result.detail}")

    ip = result.ip or DEFAULT_HOTSPOT_IP
    if result.status == STATUS_ALREADY_ACTIVE:
        print("[Hotspot] Punto de acceso ya activo; reutilizando el AP existente.")
    actual_channel = int(result.channel or 0)
    # 0x5703 carries the AP BSSID (DiPlay sends endpoint.accessPointBssid).
    # With several APs on the same SSID this is what tells iOS which radio to
    # join; the 0x4301 wireless group still identifies the network by SSID.
    wireless_params = {
        "ssid": ssid,
        "passphrase": password,
        "channel": actual_channel,
        "security_type": SECURITY_WPA2,
        "ip_addresses": [ip],
        "bssid": result.bssid,
    }
    print(f"[Hotspot] ¡Punto de acceso activo! IP host: {ip}")
    if actual_channel:
        band = "2,4 GHz" if actual_channel <= 14 else "5 GHz"
        bssid = result.bssid.hex(":") if result.bssid else "no disponible"
        print(f"[Hotspot] Wi-Fi del iPhone: SSID '{ssid}' (canal real {actual_channel}, {band}, BSSID {bssid})")
    else:
        print(f"[Hotspot] Aviso: Wi-Fi '{ssid}' activo, pero Windows no reportó el canal; iOS puede no asociarse. Prueba --wifi-channel 36.")
    print(f"[Hotspot] Si el iPhone no se une solo: Ajustes > Wi-Fi > '{ssid}' > Auto-Join activado.")
    return WindowsWirelessSetup(wireless_params, None, ip, True)
