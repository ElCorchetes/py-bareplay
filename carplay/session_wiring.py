"""Wireless and wired iAP2 session wiring (hotspot, Bluetooth, USB, tokens).

``main.py`` only builds the UI and RTSP server and calls these entry points.
"""

import threading
import time
from typing import Callable, List, Optional

from carplay.iap2.session import Iap2SessionManager
from carplay.transport.linux_usb import LinuxUsbTransport, LockdownCarKitClient
from carplay.transport.linux_wifi import HotspotClientMonitor, LinuxHotspotManager
from carplay.transport.usb_monitor import UsbMonitorWorker
from carplay.utils.platform import IS_LINUX, IS_WINDOWS
from carplay.utils.redact import redact_id
from carplay.i18n import t


def _start_prober(bonjour, targets: Callable[[], List[str]], attempts: int, name: str) -> None:

    def loop():
        for _ in range(attempts):
            time.sleep(1.0)
            if bonjour:
                for target in targets():
                    bonjour.trigger_probe_all(target)

    threading.Thread(target=loop, daemon=True, name=name).start()


def _new_session(send_raw, *, mfi, airplay_config, identity, mode, device_identifier,
                 on_status, on_ready, on_now_playing, on_artwork, **kwargs):
    return Iap2SessionManager(
        send_raw_func=send_raw, mfi=mfi, airplay_config=airplay_config, identity=identity,
        transport_mode=mode, device_identifier=device_identifier, on_carplay_ready=on_ready,
        on_status=on_status, on_now_playing=on_now_playing, on_artwork=on_artwork, **kwargs,
    )


class WirelessRuntime:

    def __init__(self):
        self.bt_server = None
        self.hotspot_monitor = None
        self.hotspot_started = False

    def close(self) -> None:
        for stoppable in (self.hotspot_monitor, self.bt_server):
            if stoppable:
                try:
                    stoppable.stop()
                except Exception:
                    pass
        if self.hotspot_started:
            try:
                if IS_WINDOWS:
                    # Keep the AP alive so the iPhone stays associated across
                    # an app restart and the next launch reuses it.
                    print("[Shutdown] Hotspot Wi-Fi se mantiene activo; Windows lo reutilizará en el próximo arranque.")
                else:
                    LinuxHotspotManager.stop_hotspot()
            except Exception:
                pass


def _start_linux_hotspot(args, on_status):
    iface = LinuxHotspotManager.find_wifi_interface(args.wifi_iface)
    preference = f"Canal {args.wifi_channel}" if args.wifi_channel else "auto / multibanda"
    print(f"[Hotspot] Iniciando punto de acceso Wi-Fi automático en '{iface}' "
          f"(SSID: {args.wifi_ssid}, Preferencia: {preference})...")
    on_status(t("status.starting_hotspot", ssid=args.wifi_ssid))
    result = LinuxHotspotManager.start_hotspot(
        ssid=args.wifi_ssid, password=args.wifi_password, iface=iface, channel=args.wifi_channel
    )
    discovered_ip = LinuxHotspotManager.get_interface_ipv4(iface)
    if not (result.ok or (discovered_ip and not discovered_ip.startswith("169.254."))):
        print(f"[Hotspot] Aviso: el inicio del hotspot devolvió estado '{result.status}': {result.detail}")
        return "10.42.0.1", 0, None, iface, False
    channel = LinuxHotspotManager.get_interface_channel(iface) or getattr(result, "channel", 0)
    bssid = LinuxHotspotManager.get_interface_mac(iface)
    ip = discovered_ip or "10.42.0.1"
    print(f"[Hotspot] ¡Punto de acceso activo en {iface}! IP host: {ip} "
          f"(Canal {channel if channel > 0 else 'auto'}, BSSID: {bssid or 'auto'})")
    return ip, channel, bssid, iface, True


def setup_wireless(args, *, identity, airplay_config, mfi, sessions, ownership,
                   artwork_store, artwork_session, bonjour, start_bonjour, on_status,
                   on_now_playing, on_artwork) -> WirelessRuntime:
    runtime = WirelessRuntime()
    if IS_WINDOWS:
        from carplay.transport.windows_bluetooth import (
            WindowsBluetoothRfcommServer,
            get_local_bluetooth_mac as get_windows_bluetooth_mac,
        )

        local_bt_mac = get_windows_bluetooth_mac() or identity.device_id
    else:
        from carplay.transport.linux_bluetooth import LinuxBluetoothRfcommServer

        local_bt_mac = LinuxBluetoothRfcommServer.get_local_bluetooth_mac() or identity.device_id
    print(f"[Bluetooth] Dirección MAC Bluetooth local: {redact_id(local_bt_mac)}")

    hotspot_ip, channel, bssid, iface, started = "10.42.0.1", 0, None, "wlan0", False
    device_identifier = local_bt_mac or identity.device_id
    wireless_params = None
    wireless_error = None

    if IS_LINUX and not args.no_auto_hotspot:
        try:
            hotspot_ip, channel, bssid, iface, started = _start_linux_hotspot(args, on_status)
            if started:
                device_identifier = bssid or device_identifier
                airplay_config.device_id = device_identifier
                airplay_config.bt_mac = local_bt_mac
                if bonjour:
                    bonjour.config.device_id = device_identifier
                    bonjour.register_interface_ip(hotspot_ip)

                def on_station_joined(client_ip: str):
                    print(f"[Hotspot] iPhone detectado en la red Wi-Fi ({client_ip}). Enviando sondas AirPlay...")
                    if bonjour:
                        bonjour.trigger_probe_all(client_ip)

                runtime.hotspot_monitor = HotspotClientMonitor(
                    iface=iface, on_client_joined=on_station_joined, poll_interval=0.5
                )
                runtime.hotspot_monitor.start()
        except Exception as error:
            print(f"[Hotspot] Error configurando punto de acceso: {error}")

    elif IS_WINDOWS and not args.no_auto_hotspot:
        from carplay.transport.windows_wireless import prepare_windows_wireless

        setup = prepare_windows_wireless(args)
        wireless_params, wireless_error = setup.wireless_params, setup.blocked_reason
        hotspot_ip, started = setup.hotspot_ip, setup.started
        device_identifier = local_bt_mac
        airplay_config.device_id = airplay_config.bt_mac = local_bt_mac
        if bonjour:
            bonjour.config.device_id = device_identifier
            start_bonjour(hotspot_ip) if started else start_bonjour()

    runtime.hotspot_started = started
    if not IS_WINDOWS:
        wireless_params = {
            "ssid": args.wifi_ssid, "passphrase": args.wifi_password, "channel": channel,
            "security_type": 2, "ip_addresses": [hotspot_ip], "bssid": None,  # WPA2-PSK
        }

    def handle_bt_stream(send_raw, register_reader):
        if wireless_error:
            print(f"[Bluetooth] {wireless_error}: iOS no puede abrir AirPlay.")
            on_status(wireless_error)
            return
        if not wireless_params or not wireless_params.get("ssid"):
            print("[Bluetooth] Sin SSID Wi-Fi: iOS no puede abrir AirPlay y la sesión se cancela.")
            on_status(t("status.no_hotspot"))
            return
        print("[Bluetooth] iPhone conectado. Iniciando orquestador iAP2 inalámbrico...")
        on_status(t("status.bt_negotiating"))
        token = object()
        if not ownership.acquire("wireless", token):
            print("[Bluetooth] Ya hay un transporte activo — la sesión Bluetooth no lo cambia.")
            return
        artwork_session["token"] = artwork_store.new_session()

        def on_wireless_ready():
            if IS_WINDOWS:
                targets = ["192.168.137.2", "192.168.137.3", "192.168.137.4"]
                if args.iphone_ip:
                    targets.insert(0, args.iphone_ip)

                def windows_targets():
                    try:
                        from carplay.transport.windows_wifi import WindowsHotspotManager

                        for client in WindowsHotspotManager.get_tethering_clients():
                            targets.extend(ip for ip in client.get("ips", []) if ip and ip not in targets)
                    except Exception:
                        pass
                    return targets

                _start_prober(bonjour, windows_targets, 12, "CarPlay-WinProber")
            else:
                _start_prober(bonjour, lambda: ["10.42.0.2", "10.42.0.3", "10.42.0.4"], 8, "CarPlay-Prober")

        manager = _new_session(
            send_raw, mfi=mfi, airplay_config=airplay_config, identity=identity,
            mode="wireless", device_identifier=device_identifier, on_status=on_status,
            on_ready=on_wireless_ready, on_now_playing=on_now_playing, on_artwork=on_artwork,
            wireless_params=wireless_params, bluetooth_mac=local_bt_mac,
            wifi_ssid=wireless_params.get("ssid"),
        )
        manager._ownership_token = token
        sessions.append(manager)
        register_reader(manager.feed_bytes)
        manager.start()

    try:
        if IS_WINDOWS:
            runtime.bt_server = WindowsBluetoothRfcommServer(
                on_duplex_stream=handle_bt_stream, device_name=args.device_name,
                iphone_address=args.iphone_bt_address,
            )
        else:
            runtime.bt_server = LinuxBluetoothRfcommServer(
                on_duplex_stream=handle_bt_stream, device_name=args.device_name
            )
        runtime.bt_server.start()
    except Exception as error:
        print(f"[Bluetooth] Aviso Bluetooth: {error}")
    return runtime


class WiredRuntime:

    def __init__(self, *, identity, airplay_config, mfi, sessions, ownership,
                 artwork_store, artwork_session, bonjour, on_status,
                 on_now_playing, on_artwork):
        self.identity, self.airplay_config, self.mfi = identity, airplay_config, mfi
        self.sessions, self.ownership = sessions, ownership
        self.artwork_store, self.artwork_session = artwork_store, artwork_session
        self.bonjour, self.on_status = bonjour, on_status
        self.on_now_playing, self.on_artwork = on_now_playing, on_artwork
        self.worker: Optional[UsbMonitorWorker] = None
        self.session: Optional[Iap2SessionManager] = None
        self.socket = None

    def close(self) -> None:
        if self.worker:
            self.worker.stop()
        self._close_socket()
        self._stop_session()

    def _close_socket(self):
        if self.socket:
            try:
                self.socket.close()
            except Exception:
                pass
            self.socket = None

    def _stop_session(self):
        if not self.session:
            return
        self.ownership.release(getattr(self.session, "_ownership_token", None))
        try:
            self.session.stop()
        except Exception:
            pass
        if self.session in self.sessions:
            self.sessions.remove(self.session)
        self.session = None

    def _on_device_disconnected(self):
        self._close_socket()
        self._stop_session()

    def connect(self, iface_name: str, local_ip: str) -> None:
        if not self.worker or self.worker.carkit_connecting or self.worker.carkit_active:
            return
        token = object()
        if not self.ownership.acquire("wired", token):
            print("[USB] Puente USB NCM ignorado: ya hay un transporte activo (no se cambia).")
            return
        self.worker.carkit_connecting = True
        try:
            ipv6_addrs = LinuxUsbTransport.ensure_interface_ipv6(iface_name)
            iface_mac = LinuxUsbTransport.get_interface_mac(iface_name) or self.identity.device_id
            print(f"[USB] Direcciones IPv6 Link-Local para CarPlay por cable: {ipv6_addrs}")
            self.on_status(t("status.opening_carkit"))
            opened = LockdownCarKitClient.open_carkit_session()
            if not opened:
                print("[USB] No se pudo abrir la sesión carkit aún. Reintentando...")
                self.ownership.release(token)
                return

            carkit_sock, udid = opened
            self.socket = carkit_sock
            print(f"[USB] ¡Canal com.apple.carkit.service abierto con éxito (UDID: {redact_id(udid)})!")
            self.on_status(t("status.usb_iap2"))
            send_lock = threading.Lock()

            def send_raw_usb(data: bytes):
                try:
                    with send_lock:
                        carkit_sock.sendall(data)
                except Exception as error:
                    print(f"[USB-iAP2] Error enviando bytes: {error}")

            if self.session in self.sessions:
                self.sessions.remove(self.session)

            def on_usb_carplay_ready():
                if self.bonjour and local_ip and local_ip.startswith("172.20.10."):
                    _start_prober(self.bonjour, lambda: ["172.20.10.1"], 4, "CarPlay-WireProbe")

            self.artwork_session["token"] = self.artwork_store.new_session()
            manager = _new_session(
                send_raw_usb, mfi=self.mfi, airplay_config=self.airplay_config,
                identity=self.identity, mode="wired", device_identifier=iface_mac,
                on_status=self.on_status, on_ready=on_usb_carplay_ready,
                on_now_playing=self.on_now_playing, on_artwork=self.on_artwork,
                carplay_usb_interface_number=3,
                wired_addresses=[address for address in ipv6_addrs if ":" in address],
                wireless_params=None,
            )
            manager._ownership_token = token
            self.sessions.append(manager)
            self.session = manager
            self.worker.carkit_active = True  # synchronous: the worker re-emits every 2 s
            threading.Thread(
                target=self._reader_loop, args=(manager, carkit_sock, token),
                daemon=True, name="CarPlay-CarkitReader",
            ).start()
            manager.start()
        except Exception as error:
            print(f"[USB-CarKit] Error al inicializar sesión carkit: {error}")
            self.ownership.release(token)
        finally:
            self.worker.carkit_connecting = False

    def _reader_loop(self, manager, sock, token):
        print("[USB-iAP2] Hilo lector de iAP2 iniciado.")
        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                manager.feed_bytes(chunk)
            except Exception as error:
                print(f"[USB-iAP2] Fin de lectura: {error}")
                break
        if self.worker:
            self.worker.carkit_active = False
        print("[USB-iAP2] Canal de control carkit cerrado.")
        try:
            sock.close()
        except Exception:
            pass
        try:
            manager.stop()
        except Exception:
            pass
        self.ownership.release(token)


def setup_wired(args, **context) -> WiredRuntime:
    runtime = WiredRuntime(**context)
    if IS_WINDOWS and args.mode == "usb":
        print("[USB] CarPlay por USB no está soportado en Windows; usa Bluetooth + Wi-Fi.")
    if args.mode in ("usb", "all") and not IS_WINDOWS:
        worker = UsbMonitorWorker()
        runtime.worker = worker
        worker.status_text.connect(context["on_status"])
        worker.carkit_needed.connect(
            lambda iface, ip: threading.Thread(
                target=runtime.connect, args=(iface, ip), daemon=True, name="CarPlay-UsbConnect"
            ).start()
        )
        worker.disconnected.connect(runtime._on_device_disconnected)
        if runtime.bonjour:
            worker.ip_discovered.connect(runtime.bonjour.register_interface_ip)
        worker.start()
    return runtime
