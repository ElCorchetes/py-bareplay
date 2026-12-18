"""
CarPlay Multiplatform Receiver - Main Application Entrypoint.
Runs on Linux (Ubuntu, Debian, Raspberry Pi OS, Arch, car head units) and Windows.
Includes native media integration (MPRIS on Linux, gracefully disabled on Windows)
and secondary cluster/map window.
"""

import sys
import os
import time
import argparse
import signal
import threading
import queue
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QTimer

from carplay.airplay.config import AirPlayConfig, AirPlayDisplayConfig, AirPlayClusterConfig, AirPlayIdentity
from carplay.airplay.resolution_scale import apply_percent
from carplay.airplay.rtsp_server import RtspServer
from carplay.session_wiring import WirelessRuntime, setup_wired, setup_wireless
from carplay.iap2.artwork import ArtworkStore
from carplay.mfi.local_mfi import LocalMfiAuthenticationClient
from carplay.mfi.remote_mfi import RemoteMfiAuthenticationClient
from carplay.mfi.selection import MfiAuthSelection, MfiSelectionError, select_mfi_authenticator
from carplay.transport.linux_wifi import CarPlayBonjourAdvertiser
from carplay.transport.ownership import TransportOwnership
from carplay.transport.mpris_server import CarPlayMprisServer, setup_session_bus_env
from carplay.transport.windows_wireless import add_windows_arguments, default_connection_mode
from carplay.utils.platform import IS_WINDOWS
from carplay.utils.redact import install_output_redaction, register_secret
from carplay.utils.log_file import install_log_file
from carplay.ui.display_window import CarPlayWindow, load_user_settings
from carplay.airplay.audio_receiver import list_output_devices
from carplay.airplay.microphone import list_input_devices
from carplay.ui.frame_bridge import FrameBridge
from carplay.ui.map_window import CarPlayMapWindow, load_map_settings
from carplay.remote_control import RemoteControlServer, UiDispatcher
from carplay.i18n import set_language, t


def parse_arguments(saved_cfg=None):
    if saved_cfg is None:
        saved_cfg = load_user_settings()
    parser = argparse.ArgumentParser(description="Apple CarPlay Multiplatform Receiver for Linux and Windows")
    # Windows has no wired CarPlay transport (Apple's driver owns the iPhone's
    # USB configuration), so its usable path is Bluetooth + Wi-Fi.
    parser.add_argument("--mode", choices=["wifi", "usb", "all"], default=default_connection_mode(), help="Connection mode")
    parser.add_argument("--port", type=int, default=7000, help="AirPlay RTSP port (default: 7000)")
    parser.add_argument("--width", type=int, default=saved_cfg["width"], help=f"Display width in pixels (default: {saved_cfg['width']})")
    parser.add_argument("--height", type=int, default=saved_cfg["height"], help=f"Display height in pixels (default: {saved_cfg['height']})")
    parser.add_argument("--fps", type=int, default=saved_cfg["fps"], help=f"Display target FPS (default: {saved_cfg['fps']})")
    parser.add_argument("--mfi-dir", type=str, default=None, help="Directory with identity.pk8 and certificate.p7b (explicit local selection; default: auto)")
    parser.add_argument("--mfi-remote", type=str, default=None, help="Remote MFi API server URL (external/USB-CH341 style auth; local files never override it)")
    from carplay.utils.paths import default_car_name
    default_name = default_car_name()
    parser.add_argument("--device-name", type=str, default=default_name, help=f"Advertised accessory name (default: {default_name})")
    parser.add_argument("--iphone-ip", type=str, default=None, help="iPhone IP address for direct reverse activation probe")
    parser.add_argument("--cluster-map", action="store_true", default=False, help="Enable secondary instrument cluster map window (stream 111, experimental)")
    parser.add_argument("--no-cluster-map", action="store_true", default=False, help="Disable secondary instrument cluster map stream")
    parser.add_argument("--wifi-ssid", type=str, default=saved_cfg.get("wifi_ssid", default_name), help=f"Hotspot Wi-Fi SSID (default: {default_name})")
    parser.add_argument("--wifi-password", type=str, default=saved_cfg.get("wifi_password", "carplay1234"), help="Hotspot Wi-Fi password (default: carplay1234)")
    def parse_wifi_channel(val) -> int:
        s = str(val).strip().lower()
        if s in ("auto", "0", "any"):
            return 0
        try:
            ch = int(s)
            if 0 < ch <= 14:
                print(f"[Hotspot] Aviso: El canal {ch} es de 2.4 GHz y CarPlay inalámbrico requiere exclusivamente 5 GHz. Cambiando a Automático (5 GHz).")
                return 0
            return ch
        except ValueError:
            return 0

    parser.add_argument("--wifi-channel", type=parse_wifi_channel, default=saved_cfg.get("wifi_channel", 0), help="Hotspot Wi-Fi channel 5 GHz (e.g. auto, 48, 149, 100, 44, 40, 36; default: auto)")
    parser.add_argument("--wifi-iface", type=str, default=saved_cfg.get("wifi_interface", "auto"), help="Hotspot Wi-Fi interface (default: auto)")
    parser.add_argument("--no-auto-hotspot", action="store_true", default=not saved_cfg.get("auto_hotspot", True), help="Disable automatic hotspot startup (Linux nmcli / Windows Mobile Hotspot)")
    saved_control_port = saved_cfg.get("remote_port", 8765)
    try:
        saved_control_port = int(saved_control_port)
    except (TypeError, ValueError):
        saved_control_port = 8765
    if not 1 <= saved_control_port <= 65535:
        saved_control_port = 8765
    env_control_port = os.environ.get("CARPLAY_CONTROL_PORT", "").strip()
    try:
        default_control_port = int(env_control_port) if env_control_port else saved_control_port
    except ValueError:
        default_control_port = saved_control_port
    default_control_token = (
        os.environ.get("CARPLAY_CONTROL_TOKEN")
        or str(saved_cfg.get("remote_token", "") or "")
    )
    parser.add_argument(
        "--control-host", type=str,
        default=os.environ.get("CARPLAY_CONTROL_HOST", "127.0.0.1"),
        help="Remote control bind address (default: 127.0.0.1; use 0.0.0.0 for LAN)",
    )
    parser.add_argument(
        "--control-port", type=int,
        default=default_control_port,
        help=f"Remote control HTTP port (default: {default_control_port})",
    )
    parser.add_argument(
        "--control-token", type=str,
        default=default_control_token,
        help="Token required by the remote control API (required outside loopback)",
    )
    parser.add_argument(
        "--control", action=argparse.BooleanOptionalAction,
        dest="control_enabled",
        default=bool(saved_cfg.get("remote_enabled", True)),
        help="Enable or disable the remote control panel on startup (--control / --no-control)",
    )
    parser.add_argument(
        "--no-fab", "--no-settings-button",
        dest="no_fab", action="store_true",
        help="Oculta el botón flotante de ajustes (rueda) en la ventana principal",
    )
    add_windows_arguments(parser, saved_cfg)
    return parser.parse_args()


def main():
    # Single choke point: every print (this module, transports, diagnostics)
    # is scrubbed of device identifiers and registered secrets.
    install_output_redaction()
    install_log_file()

    if sys.platform == "win32" or os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
            sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass

    # Setup D-Bus environment for MPRIS before QApplication is initialized
    # (supports sudo on Linux; harmless no-op on Windows).
    try:
        setup_session_bus_env()
    except Exception as e:
        print(f"[MPRIS] Aviso: entorno D-Bus no disponible ({e}).")

    saved_cfg = load_user_settings()
    set_language(saved_cfg.get("language", "en"))
    args = parse_arguments(saved_cfg)
    # The hotspot passphrase is functional on disk but must never be echoed in
    # an error/status message.
    register_secret(args.wifi_password)
    if args.control_token:
        register_secret(args.control_token)

    print("=" * 60)
    print(" Apple CarPlay Multiplatform Receiver (Linux / Windows)")
    print("=" * 60)

    # 1. Setup MFi Authenticator (Local software ECDSA or external/USB-CH341).
    # The configured selection is authoritative (#194): local runtime files
    # never silently override the external path, and an explicit local
    # selection that fails is an error instead of a silent synthetic fallback.
    if args.mfi_remote:
        mfi_selection = MfiAuthSelection.REMOTE
        mfi_local_dir = None
    elif args.mfi_dir:
        mfi_selection = MfiAuthSelection.LOCAL
        mfi_local_dir = args.mfi_dir
    else:
        mfi_selection = MfiAuthSelection.AUTO
        candidate_mfi_dirs = [
            "./offline-mfi",
            os.path.join(os.path.dirname(__file__), "carplay", "offline-mfi"),
            os.path.join(os.path.dirname(__file__), "offline-mfi"),
        ]
        mfi_local_dir = next((d for d in candidate_mfi_dirs if os.path.isdir(d)), None)

    try:
        mfi_client, mfi_note = select_mfi_authenticator(
            mfi_selection,
            local_dir=mfi_local_dir,
            remote_url=args.mfi_remote,
            local_loader=LocalMfiAuthenticationClient.load_from_dir,
            remote_factory=RemoteMfiAuthenticationClient,
            synthetic_factory=LocalMfiAuthenticationClient.generate_synthetic,
        )
        print(f"[MFi] {mfi_note}")
    except MfiSelectionError as e:
        print(f"[MFi] [!] {e}")
        sys.exit(2)

    # 2. Setup AirPlay identity & configuration
    identity = AirPlayIdentity.load_or_create()
    # Custom resolution scale (30..160 integer percent, #179/#230) applies to
    # the base resolution; the negotiated canvas keeps even dimensions.
    base_w, base_h = apply_percent(
        args.width, args.height, saved_cfg.get("resolution_percent", 100)
    )
    disp_config = AirPlayDisplayConfig(
        width_pixels=base_w,
        height_pixels=base_h,
        fps=args.fps,
        bitrate_kbps=saved_cfg.get("bitrate_kbps", 0),
        low_latency=saved_cfg.get("low_latency", True),
        hw_accel=saved_cfg.get("hw_accel", True),
    )
    # Cluster/alt-screen map stream is enabled by default; --no-cluster-map disables it.
    cluster_enabled = not args.no_cluster_map
    map_cfg = load_map_settings()
    cluster_w = map_cfg.get("stream_width", 1600)
    cluster_h = map_cfg.get("stream_height", 600)
    cluster_config = AirPlayClusterConfig(
        enabled=cluster_enabled,
        width_pixels=cluster_w,
        height_pixels=cluster_h,
        fps=30,
        url="maps:/car/instrumentcluster/map",
    )
    airplay_config = AirPlayConfig(
        device_name=args.device_name,
        device_id=identity.device_id,
        bt_mac=identity.device_id,
        port=args.port,
        display=disp_config,
        cluster=cluster_config,
        audio_output=saved_cfg.get("audio_output", "system"),
        microphone=saved_cfg.get("microphone_enabled", True),
        microphone_input=saved_cfg.get("microphone_input", "system"),
        music_volume=saved_cfg.get("music_volume", 100),
        app_volume=saved_cfg.get("app_volume", 100),
    )

    # 3. Setup Qt Application and Frame Bridges
    app = QApplication(sys.argv)
    bridge = FrameBridge()
    map_bridge = FrameBridge()

    # Pre-warm audio devices in background thread so opening Settings UI is instantaneous
    threading.Thread(
        target=lambda: (list_output_devices(), list_input_devices()),
        daemon=True,
        name="CarPlay-PrewarmAudio",
    ).start()

    # 4. Callback dispatchers
    active_iap2_sessions = []
    # One active transport at a time: bridge attachment (#194) may start a
    # transport only when none is active — it can never switch the active one.
    transport_ownership = TransportOwnership()

    def on_rtsp_client_connected():
        for s in active_iap2_sessions:
            s.rtsp_connected = True

    def on_video_frame(av_frame):
        bridge.push_frame(av_frame)

    def on_map_frame(av_frame):
        map_bridge.push_frame(av_frame)

    last_wake_ts = 0.0

    def on_session_active():
        nonlocal last_wake_ts
        print("[CarPlay] Session ACTIVE! Streaming CarPlay interface.")
        bridge.status_changed.emit(t("status.connected"))

        # Avoid stacking wake threads on repeated RECORD requests
        now = time.time()
        if now - last_wake_ts < 10.0:
            return
        last_wake_ts = now

        def _wake_dashboard_and_audio():
            try:
                time.sleep(0.5)
                rtsp_server.send_home_button()
                time.sleep(0.3)
                rtsp_server.take_audio_resource()
                time.sleep(0.2)
                rtsp_server.take_screen_resource()
            except Exception as e:
                print(f"[CarPlay] Aviso en secuencia de activación: {e}")
        threading.Thread(target=_wake_dashboard_and_audio, daemon=True, name="CarPlay-WakeHomeAudio").start()

    def on_session_ended():
        print("[CarPlay] Session Ended.")
        bridge.status_changed.emit(t("status.waiting_iphone"))
        for s in active_iap2_sessions:
            s.rtsp_connected = False
            # A bridge/session ending releases its transport claim.
            transport_ownership.release(getattr(s, "_ownership_token", None))
            try:
                s.stop()
            except Exception:
                pass
        # Drop stopped sessions so repeated reconnects never leak managers
        active_iap2_sessions.clear()
        # Session end invalidates song-card timers and clears artwork (#215/#228).
        map_window.song_card.invalidate()
        artwork_store.end_session()
        mpris_server.update_artwork(None)

    # 5. Initialize RTSP server with map stream support
    rtsp_server = RtspServer(
        config=airplay_config,
        identity=identity,
        mfi=mfi_client,
        on_video_frame=on_video_frame,
        on_map_frame=on_map_frame,
        on_session_active=on_session_active,
        on_session_ended=on_session_ended,
        on_client_connected=on_rtsp_client_connected,
    )

    actual_port = rtsp_server.start()
    print(f"[RTSP] Server running on port {actual_port}")

    # 6. Start Bonjour / mDNS advertiser
    def on_iphone_detected(host, port):
        print(f"[Bonjour] iPhone detectado en {host}:{port}. Solicitando sesión CarPlay...")
        bridge.status_changed.emit(t("status.iphone_detected", host=host))

    bonjour = CarPlayBonjourAdvertiser(airplay_config, identity, on_iphone_found=on_iphone_detected)

    def start_bonjour(ip_address=None):
        try:
            bonjour.start(ip_address)
            if args.iphone_ip:
                print(f"[Bonjour] Enviando sonda de activación directa a {args.iphone_ip}...")
                threading.Thread(target=bonjour.trigger_probe_all, args=(args.iphone_ip,), daemon=True).start()
        except Exception as e:
            print(f"[Bonjour] Advert warning: {e}")

    # On Windows the AP address is the only address the iPhone can reach.
    # Publishing on the upstream LAN first leaves CarPlay advertised on the
    # home network, where iOS can discover it without ever joining our AP.
    bonjour_deferred = bool(
        IS_WINDOWS and args.mode in ["wifi", "all"] and not args.no_auto_hotspot
    )
    if not bonjour_deferred:
        start_bonjour()

    # 7. Create Extra Map Window (always available; toggle with the M key)
    def raise_main_window():
        window.showNormal()
        window.raise_()
        window.activateWindow()

    map_window = CarPlayMapWindow(on_raise_main=raise_main_window)

    def on_map_frame_received():
        qimg = map_bridge.pop_frame()
        if qimg is not None:
            map_window.update_map_frame(qimg)

    map_bridge.frame_ready.connect(on_map_frame_received)
    bridge.status_changed.connect(map_window.set_status)

    def toggle_map_window():
        if map_window.isVisible():
            map_window.hide()
        else:
            map_window.show()
            map_window.raise_()
            map_window.activateWindow()

    # 8. Setup native media-player service (MPRIS on Linux; no-op on Windows)
    mpris_server = CarPlayMprisServer(
        on_play=rtsp_server.send_media_play,
        on_pause=rtsp_server.send_media_pause,
        on_play_pause=rtsp_server.send_media_play_pause,
        on_next=rtsp_server.send_media_next,
        on_previous=rtsp_server.send_media_previous,
        on_raise=raise_main_window,
        on_quit=lambda: app.quit(),
    )
    mpris_server.start()

    # Artwork continuity (#228): retained while its replacement is pending,
    # confirmed failures clear the stale image, unrelated transfers never do.
    artwork_store = ArtworkStore()
    artwork_session = {"token": artwork_store.new_session()}

    def on_artwork(transfer_id: int, image):
        artwork_store.deliver(artwork_session["token"], transfer_id, image)
        mpris_server.update_artwork(artwork_store.image)

    def on_now_playing_changed(data: dict):
        mpris_server.update_now_playing(data)
        window.set_now_playing(data)
        # Announced artwork transfer id marks the pending replacement (#228).
        artwork_store.set_expected(
            artwork_session["token"], data.get("artwork_transfer_id")
        )
        mpris_server.update_artwork(artwork_store.image)
        # Dashboard song card (#215): shown only when it changes; stale timers
        # can never clear or recreate newer content (generation guarded).
        title = data.get("title")
        if title:
            map_window.song_card.show_song(title, data.get("artist"))
        else:
            map_window.song_card.invalidate()

    # 9. Bluetooth RFCOMM server and Wi-Fi hotspot for Wireless CarPlay
    wireless = WirelessRuntime()
    if args.mode in ["wifi", "all"]:
        wireless = setup_wireless(
            args,
            identity=identity,
            airplay_config=airplay_config,
            mfi=mfi_client,
            sessions=active_iap2_sessions,
            ownership=transport_ownership,
            artwork_store=artwork_store,
            artwork_session=artwork_session,
            bonjour=bonjour,
            start_bonjour=start_bonjour,
            on_status=bridge.status_changed.emit,
            on_now_playing=on_now_playing_changed,
            on_artwork=on_artwork,
        )

    def on_settings_applied(new_w: int, new_h: int, new_fps: int, new_bitrate: int, new_low_latency: bool, *extra_args):
        print(f"[Settings] Ajustes aplicados: {new_w}x{new_h} @ {new_fps}FPS (Bitrate: {new_bitrate} kbps, Low-Latency: {new_low_latency})")
        # Settings and safe areas move together (#191); cancel applies neither.
        airplay_config.display.apply_resolution(new_w, new_h)
        airplay_config.display.fps = new_fps
        airplay_config.display.bitrate_kbps = new_bitrate
        airplay_config.display.low_latency = new_low_latency
        if len(extra_args) >= 2:
            airplay_config.display.hw_accel = bool(extra_args[1])
        # Settings changes invalidate stale song-card timers (#215).
        map_window.song_card.invalidate()

    def on_audio_output_changed(name: str):
        airplay_config.audio_output = name or "system"
        rtsp_server.update_audio_output(airplay_config.audio_output)

    def on_audio_levels_changed(music_volume: int, app_volume: int):
        airplay_config.music_volume = max(0, min(100, int(music_volume)))
        airplay_config.app_volume = max(0, min(100, int(app_volume)))
        rtsp_server.update_audio_levels(
            airplay_config.music_volume, airplay_config.app_volume
        )

    def on_microphone_changed(enabled: bool, input_device: str):
        airplay_config.microphone = bool(enabled)
        airplay_config.microphone_input = input_device or "system"
        rtsp_server.update_microphone_settings(
            airplay_config.microphone, airplay_config.microphone_input
        )
        state = "enabled" if airplay_config.microphone else "disabled"
        print(
            f"[Settings] Microphone {state}: "
            f"{airplay_config.microphone_input}"
        )

    # Directional controls are serialized on one worker: a swipe consists of
    # several encrypted HID reports, and two interleaved drags would look like
    # a broken gesture to the iPhone.
    movement_queue: queue.Queue = queue.Queue(maxsize=8)

    def movement_worker():
        while True:
            item = movement_queue.get()
            if item is None:
                break
            direction, steps = item
            try:
                rtsp_server.send_direction(direction, steps)
            except Exception as exc:
                print(f"[Control] Error de movimiento {direction}: {exc}")

    threading.Thread(
        target=movement_worker, daemon=True, name="CarPlay-Movement"
    ).start()

    def queue_move(direction: str, steps: int = 1) -> bool:
        """Queues a swipe when a live CarPlay event channel exists."""
        if not (rtsp_server.event_socket and rtsp_server.event_cipher):
            return False
        try:
            movement_queue.put_nowait((direction, max(1, min(10, int(steps)))))
        except (queue.Full, TypeError, ValueError):
            return False
        return True

    # 10. Create & Show UI Window
    window = CarPlayWindow(
        on_touch=rtsp_server.send_touch,
        on_move=queue_move,
        on_select=rtsp_server.send_knob_select,
        on_back=rtsp_server.send_back,
        on_home=rtsp_server.send_home_button,
        on_siri=rtsp_server.send_siri,
        on_take_audio=rtsp_server.take_audio_resource,
        on_settings_applied=on_settings_applied,
        on_audio_output_changed=on_audio_output_changed,
        on_audio_levels_changed=on_audio_levels_changed,
        on_microphone_changed=on_microphone_changed,
        on_toggle_map=toggle_map_window,
        on_media_play_pause=rtsp_server.send_media_play_pause,
        on_media_next=rtsp_server.send_media_next,
        on_media_prev=rtsp_server.send_media_previous,
        title=f"{args.device_name} ({base_w}x{base_h} @ {args.fps}FPS)",
        width=base_w,
        height=base_h,
        fps=args.fps,
        bitrate_kbps=saved_cfg.get("bitrate_kbps", 0),
        low_latency=saved_cfg.get("low_latency", True),
        aspect_mode=saved_cfg.get("aspect_mode", "fill"),
        hw_accel=saved_cfg.get("hw_accel", True),
        cluster_enabled=cluster_enabled,
        show_fab=not args.no_fab,
    )

    def on_frame_received():
        qimg = bridge.pop_frame()
        if qimg is not None:
            window.update_video_frame(qimg)

    bridge.frame_ready.connect(on_frame_received)
    bridge.status_changed.connect(window.set_connection_status)

    # 11. Decoupled USB monitoring and carkit iAP2 control
    wired = setup_wired(
        args,
        identity=identity,
        airplay_config=airplay_config,
        mfi=mfi_client,
        sessions=active_iap2_sessions,
        ownership=transport_ownership,
        artwork_store=artwork_store,
        artwork_session=artwork_session,
        bonjour=bonjour,
        on_status=bridge.status_changed.emit,
        on_now_playing=on_now_playing_changed,
        on_artwork=on_artwork,
    )

    window.show()

    # 12. Remote control API (HTTP/JSON, no extra dependency)
    control_bridge = UiDispatcher()
    control_server = None
    cleanup_done = False

    def cleanup():
        nonlocal cleanup_done
        if cleanup_done:
            return
        cleanup_done = True
        print("\n[Shutdown] Stopping services...")
        if control_server is not None:
            control_server.stop()
        try:
            movement_queue.put_nowait(None)
        except queue.Full:
            pass
        wired.close()
        mpris_server.stop()
        map_window.close()
        bonjour.stop()
        wireless.close()
        rtsp_server.stop()

    restarting = False

    def restart_app():
        nonlocal restarting
        if restarting:
            return
        restarting = True
        print("[Control] Reiniciando la aplicación...")
        cleanup()
        sys.stdout.flush()
        sys.stderr.flush()
        if getattr(sys, "frozen", False):
            argv = [sys.executable] + sys.argv[1:]
        else:
            argv = [sys.executable] + sys.argv
        try:
            os.execv(sys.executable, argv)
        except Exception as exc:
            print(f"[Control] No se pudo reiniciar: {exc}")
            app.quit()

    def request_restart():
        # Let the HTTP 202 reach the caller before services are stopped.
        control_bridge.post(lambda: QTimer.singleShot(250, restart_app))

    def control_status():
        cfg = load_user_settings()
        return {
            "connected": bool(rtsp_server.event_socket and rtsp_server.event_cipher),
            "audio": {
                "music_volume": cfg.get("music_volume", 100),
                "app_volume": cfg.get("app_volume", 100),
                "audio_output": cfg.get("audio_output", "system"),
            },
            "display": {
                "width": cfg.get("width", 1280),
                "height": cfg.get("height", 720),
                "fps": cfg.get("fps", 60),
                "resolution_percent": cfg.get("resolution_percent", 100),
            },
        }

    def control_get_settings():
        return control_bridge.call(window.remote_settings_snapshot)

    def control_update_settings(payload: dict):
        result = control_bridge.call(lambda: window.apply_remote_settings(payload))
        # apply_remote_settings calls on_settings_applied too; this second
        # assignment keeps hw_accel and the scaled canvas dimensions in sync
        # with the API response even if a callback is replaced.
        airplay_config.display.apply_resolution(result["width"], result["height"])
        airplay_config.display.fps = int(result["fps"])
        airplay_config.display.bitrate_kbps = int(result["bitrate_kbps"])
        airplay_config.display.low_latency = bool(result["low_latency"])
        airplay_config.display.hw_accel = bool(result["hw_accel"])
        return result

    def control_update_audio(payload: dict):
        # Audio-only changes skip the video-resolution path entirely.
        return control_bridge.call(lambda: window.apply_remote_audio(payload))

    def control_media(action: str) -> bool:
        actions = {
            "play": rtsp_server.send_media_play,
            "pause": rtsp_server.send_media_pause,
            "play_pause": rtsp_server.send_media_play_pause,
            "toggle": rtsp_server.send_media_play_pause,
            "next": rtsp_server.send_media_next,
            "previous": rtsp_server.send_media_previous,
            "prev": rtsp_server.send_media_previous,
        }
        callback = actions.get(str(action).strip().lower())
        if callback is None:
            raise ValueError(t("error.media_action"))
        return bool(callback())

    def control_input(action: str, steps: int = 1) -> bool:
        action = str(action).strip().lower()
        if action in ("up", "down", "left", "right"):
            return queue_move(action, steps)
        if action == "select":
            return rtsp_server.send_knob_select()
        if action == "back":
            return rtsp_server.send_back()
        if action == "home":
            return rtsp_server.send_home_button()
        if action == "siri":
            return rtsp_server.send_siri()
        raise ValueError(t("error.input_action"))

    if args.control_enabled:
        control_server = RemoteControlServer(
            host=args.control_host,
            port=args.control_port,
            token=args.control_token,
            get_status=control_status,
            get_settings=control_get_settings,
            update_settings=control_update_settings,
            update_audio=control_update_audio,
            media=control_media,
            input=control_input,
            restart=request_restart,
        )
        control_server.start()
    else:
        print("[Control] Panel web desactivado en ajustes.")

    signal.signal(signal.SIGINT, lambda *_: (cleanup(), os._exit(0)))
    app.aboutToQuit.connect(cleanup)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
