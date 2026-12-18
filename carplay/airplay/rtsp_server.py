"""
Apple CarPlay RTSP Protocol Server and Event Channel.
Coordinates pairing, capabilities exchange, stream setup, and real-time HID touch forwarding.
"""

import socket
import select
import threading
import time
import plistlib
from typing import Dict, Optional, Callable, List
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.crypto.control_cipher import ControlCipher
from carplay.airplay.config import AirPlayConfig, AirPlayIdentity
from carplay.airplay.info_plist import AirPlayInfoPlist
from carplay.airplay.pair_setup import PairSetup
from carplay.airplay.pair_verify import PairVerify
from carplay.airplay.mfi_sap import MfiSapAuthSetup
from carplay.airplay.hid import AirPlayHid, TouchContact
from carplay.airplay.screen_receiver import ScreenReceiver
from carplay.airplay.audio_receiver import AudioReceiver
from carplay.airplay.microphone import (
    SYSTEM_INPUT,
    MicrophoneSender,
    input_format_for,
    wants_microphone,
)
from carplay.airplay.timing import NtpClock, ntp_now_plist_int
from carplay.mfi.authenticator import MfiAuthenticator
from carplay.utils.json_store import read_json_dict, write_json
from carplay.utils.paths import data_path


class RtspServer:
    def __init__(
        self,
        config: AirPlayConfig,
        identity: AirPlayIdentity,
        mfi: MfiAuthenticator,
        on_video_frame: Callable,
        on_map_frame: Optional[Callable] = None,
        on_session_active: Optional[Callable[[], None]] = None,
        on_session_ended: Optional[Callable[[], None]] = None,
        on_client_connected: Optional[Callable[[], None]] = None,
    ):
        self.config = config
        self.identity = identity
        self.mfi = mfi
        self.on_video_frame = on_video_frame
        self.on_map_frame = on_map_frame
        self.on_session_active = on_session_active
        self.on_session_ended = on_session_ended
        self.on_client_connected = on_client_connected

        self.pairings_file = data_path("pairings.json")
        self.pairings_store: Dict[str, bytes] = self._load_pairings()
        self.running = False
        self.server_socket: Optional[socket.socket] = None

        # Active stream receivers
        self.screen_receiver: Optional[ScreenReceiver] = None
        self.map_receiver: Optional[ScreenReceiver] = None
        self.audio_receivers: List[AudioReceiver] = []
        self.microphone_senders: List[MicrophoneSender] = []

        # Event channel (for sending touch/button HID reports)
        self.event_server: Optional[socket.socket] = None
        self.event_socket: Optional[socket.socket] = None
        self.event_cipher: Optional[ControlCipher] = None
        self.event_cseq = 0
        self.event_lock = threading.Lock()
        self._touch_down = False
        self._last_touch_log = 0.0

        # Timing and keepalive
        self.ntp_clock: Optional[NtpClock] = None
        self.keepalive_sock: Optional[socket.socket] = None
        self.negotiated_features: set = set()

        # Session generation token: a stale connection handler must never tear
        # down the state of a newer session after a reconnect.
        self._session_lock = threading.Lock()
        self._session_gen = 0

        self._thread: Optional[threading.Thread] = None

    def _load_pairings(self) -> Dict[str, bytes]:
        try:
            return {k: bytes.fromhex(v) for k, v in read_json_dict(self.pairings_file).items()}
        except (TypeError, ValueError):
            return {}

    def _save_pairings(self):
        write_json(self.pairings_file, {k: v.hex() for k, v in self.pairings_store.items()})

    def start(self, host: str = "::") -> int:
        """Starts the RTSP server on the configured port."""
        self.server_sockets = []

        # 1. Bind IPv4 socket (guaranteed to accept 10.42.0.1 incoming connections on Linux/Windows)
        try:
            sock_v4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock_v4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock_v4.bind(("0.0.0.0", self.config.port))
            sock_v4.listen(5)
            self.server_sockets.append(sock_v4)
            print(f"[RTSP] Servidor escuchando en IPv4 0.0.0.0:{self.config.port}")
        except Exception as e_v4:
            print(f"[RTSP] Aviso bind IPv4: {e_v4}")

        # 2. Bind IPv6 socket (for link-local / dual-stack)
        try:
            sock_v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            sock_v6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock_v6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            except Exception:
                pass
            sock_v6.bind((host, self.config.port))
            sock_v6.listen(5)
            self.server_sockets.append(sock_v6)
            print(f"[RTSP] Servidor escuchando en IPv6 [{host}]:{self.config.port}")
        except Exception as e_v6:
            print(f"[RTSP] Aviso bind IPv6 [{host}]: {e_v6}")

        if not self.server_sockets:
            raise RuntimeError(f"No se pudo enlazar el servidor RTSP en el puerto {self.config.port}")

        self.server_socket = self.server_sockets[0]
        self.running = True

        self._thread = threading.Thread(target=self._run_accept_loop, daemon=True, name="CarPlay-RTSPServer")
        self._thread.start()
        return self.server_socket.getsockname()[1]

    def _teardown_session_state(self):
        """Stops all stream receivers and sockets of the current session (idempotent)."""
        if self.screen_receiver:
            try:
                self.screen_receiver.stop()
            except Exception:
                pass
            self.screen_receiver = None
        if self.map_receiver:
            try:
                self.map_receiver.stop()
            except Exception:
                pass
            self.map_receiver = None
        for ar in self.audio_receivers:
            try:
                ar.stop()
            except Exception:
                pass
        self.audio_receivers.clear()
        self._stop_microphones(set())
        with self.event_lock:
            if self.event_socket:
                try:
                    self.event_socket.close()
                except Exception:
                    pass
                self.event_socket = None
            self.event_cipher = None
        if self.event_server:
            try:
                self.event_server.close()
            except Exception:
                pass
            self.event_server = None
        if self.ntp_clock:
            try:
                self.ntp_clock.close()
            except Exception:
                pass
            self.ntp_clock = None
        if self.keepalive_sock:
            try:
                self.keepalive_sock.close()
            except Exception:
                pass
            self.keepalive_sock = None

    def stop(self):
        self.running = False
        with self._session_lock:
            self._session_gen += 1  # invalidate any live connection handler
        self._teardown_session_state()
        for s in getattr(self, "server_sockets", []):
            try:
                s.close()
            except Exception:
                pass
        self.server_sockets = []
        if self.server_socket:
            try:
                self.server_socket.close()
            except Exception:
                pass
            self.server_socket = None

    def send_touch(self, contacts: List[TouchContact]) -> bool:
        """
        Sends touch screen coordinates to the connected iPhone via the encrypted event socket.
        Coordinates are scaled to the screen resolution.
        """
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                return False

            scaled = []
            w = self.config.display.width_pixels
            h = self.config.display.height_pixels
            for c in contacts:
                # If coords are 0..1 normalized, scale to pixels
                x = c.x * w if c.x <= 1.0 else c.x
                y = c.y * h if c.y <= 1.0 else c.y
                scaled.append(TouchContact(c.finger_id, x, y, c.down))

            report = AirPlayHid.build_touch_report(scaled)
            cmd = {
                "type": "hidSendReport",
                "uuid": hex(AirPlayHid.TOUCH_HID_UID)[2:],
                "hidReport": report,
            }
            sent = self._send_event_command_locked(cmd)

            # Diagnostic only: log press/release plus one drag sample every
            # 500 ms, so a real mouse click/drag is verifiable without
            # flooding the console at 60 Hz.
            down = any(c.down for c in scaled)
            now = time.monotonic()
            if down != self._touch_down or now - self._last_touch_log >= 0.5:
                self._touch_down = down
                self._last_touch_log = now
                first = scaled[0] if scaled else None
                if first is not None:
                    print(
                        f"[RTSP-Event] Touch {'down' if down else 'up'} "
                        f"x={first.x:.0f} y={first.y:.0f} sent={sent}"
                    )
            return sent

    def send_home_button(self) -> bool:
        """Simulates CarPlay Home button press."""
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                return False
            self._send_event_command_locked(
                self._hid_command(AirPlayHid.KNOB_HID_UID, AirPlayHid.build_knob_report(home=True))
            )
            return self._send_event_command_locked(
                self._hid_command(AirPlayHid.KNOB_HID_UID, AirPlayHid.build_knob_report(home=False))
            )

    def send_siri(self) -> bool:
        """Triggers Siri voice assistant."""
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                return False
            cmd1 = {"type": "requestSiri", "params": {"siriAction": 2}}
            cmd2 = {"type": "requestSiri", "params": {"siriAction": 3}}
            self._send_event_command_locked(cmd1)
            return self._send_event_command_locked(cmd2)

    def _send_knob_state(
        self,
        *,
        select: bool = False,
        back: bool = False,
        wheel: int = 0,
    ) -> bool:
        """Sends one knob state and its release/reset report."""
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                return False
            self._send_event_command_locked(
                self._hid_command(
                    AirPlayHid.KNOB_HID_UID,
                    AirPlayHid.build_knob_report(
                        select=select, back=back, wheel=wheel
                    ),
                )
            )
            return self._send_event_command_locked(
                self._hid_command(
                    AirPlayHid.KNOB_HID_UID,
                    AirPlayHid.build_knob_report(select=False, back=False),
                )
            )

    def send_knob_select(self) -> bool:
        """Selects the focused CarPlay control."""
        return self._send_knob_state(select=True)

    def send_back(self) -> bool:
        """Sends the CarPlay Back button."""
        return self._send_knob_state(back=True)

    # DiPlay's CarPlayRemoteKeys maps a D-pad to CarPlay's rotary knob: up and
    # left are negative wheel deltas, down and right positive.  CarPlay's
    # non-touch focus model is rotary-first, so this is the native movement
    # path; touchscreen input remains a separate HID channel.
    _DIRECTION_WHEELS = {
        "up": -1,
        "left": -1,
        "down": 1,
        "right": 1,
    }

    def send_direction(self, direction: str, steps: int = 1) -> bool:
        """Moves CarPlay focus with rotary wheel steps."""
        delta = self._DIRECTION_WHEELS.get(str(direction).strip().lower())
        if delta is None:
            return False
        try:
            repetitions = max(1, min(10, int(steps)))
        except (TypeError, ValueError):
            repetitions = 1
        sent = True
        for _ in range(repetitions):
            sent = self._send_knob_state(wheel=delta) and sent
        return sent

    def send_force_keyframe(self, uuid: Optional[str] = None) -> bool:
        """Requests an immediate IDR keyframe from the iPhone video encoder."""
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                print("[RTSP-Event] [!] forceKeyFrame ignorado: canal de eventos no conectado.")
                return False
            if uuid:
                print(f"[RTSP-Event] Solicitando IDR KeyFrame para display {uuid}...")
                cmd = {"type": "forceKeyFrame", "params": {"uuid": uuid}}
            else:
                print("[RTSP-Event] Solicitando IDR KeyFrame (forceKeyFrame) al iPhone...")
                cmd = {"type": "forceKeyFrame"}
            return self._send_event_command_locked(cmd)

    def _send_media_key(self, index: int) -> bool:
        """Sends HID media key report to control music playback on iPhone."""
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                print("[RTSP-Event] [!] Tecla multimedia ignorada: canal de eventos no conectado.")
                return False
            self._send_event_command_locked(
                self._hid_command(AirPlayHid.MEDIA_HID_UID, AirPlayHid.build_media_report(index))
            )
            return self._send_event_command_locked(
                self._hid_command(AirPlayHid.MEDIA_HID_UID, AirPlayHid.build_media_report(0))
            )

    @staticmethod
    def _hid_command(uid: int, report: bytes) -> dict:
        """Event-channel HID report command."""
        return {"type": "hidSendReport", "uuid": hex(uid)[2:], "hidReport": report}

    def send_media_play(self) -> bool:
        """Plays current music on iPhone."""
        return self._send_media_key(1)

    def send_media_pause(self) -> bool:
        """Pauses music on iPhone."""
        return self._send_media_key(2)

    def send_media_play_pause(self) -> bool:
        """Toggles music play/pause on iPhone."""
        return self._send_media_key(3)

    def send_media_next(self) -> bool:
        """Skips to next track on iPhone."""
        return self._send_media_key(4)

    def send_media_previous(self) -> bool:
        """Goes to previous track on iPhone."""
        return self._send_media_key(5)

    def _take_resource(self, resource_id: int, label: str) -> bool:
        """Requests ownership of one CarPlay resource (Main Screen=1, Main Audio=2)."""
        with self.event_lock:
            if not self.event_socket or not self.event_cipher:
                return False
            print(f"[RTSP-Event] Solicitando {label} (resourceID: {resource_id})...")
            cmd = {
                "type": "changeModes",
                "params": {
                    "resources": [
                        {
                            "resourceID": resource_id,
                            "transferType": 1,  # Take
                            "transferPriority": 100,
                        }
                    ]
                },
            }
            return self._send_event_command_locked(cmd)

    def take_audio_resource(self) -> bool:
        """Requests ownership of the CarPlay Main Audio resource."""
        return self._take_resource(2, "recurso de audio")

    def take_screen_resource(self) -> bool:
        """Requests ownership of the CarPlay Screen resource."""
        return self._take_resource(1, "recurso de pantalla")

    def _send_event_command_locked(self, command_dict: dict) -> bool:
        try:
            body = plistlib.dumps(command_dict, fmt=plistlib.FMT_BINARY)
            header = (
                f"POST /command RTSP/1.0\r\n"
                f"CSeq: {self.event_cseq}\r\n"
                f"Content-Type: application/x-apple-binary-plist\r\n"
                f"Content-Length: {len(body)}\r\n\r\n"
            ).encode("ascii")
            self.event_cseq += 1

            encrypted = self.event_cipher.encrypt(header + body)
            self.event_socket.sendall(encrypted)
            return True
        except Exception as e:
            print(f"[RTSP-Event] Error enviando comando {command_dict.get('type')}: {e}")
            # Fail fast from now on: drop the dead socket so UI threads (touch
            # events) never block again on sends to a wedged channel.
            try:
                self.event_socket.close()
            except Exception:
                pass
            self.event_socket = None
            self.event_cipher = None
            return False

    def _run_accept_loop(self):
        while self.running:
            try:
                socks = [s for s in getattr(self, "server_sockets", []) if s is not None]
                if not socks:
                    if self.server_socket:
                        socks = [self.server_socket]
                    else:
                        break
                r, _, _ = select.select(socks, [], [], 0.5)
                for s in r:
                    try:
                        client, addr = s.accept()
                        print(f"[RTSP] ¡Conexión entrante aceptada desde {addr}!")
                        handler_thread = threading.Thread(
                            target=self._handle_client_connection,
                            args=(client, addr),
                            daemon=True,
                            name=f"CarPlay-Client-{addr}",
                        )
                        handler_thread.start()
                    except Exception as err:
                        if self.running:
                            print(f"[RTSP] Error en accept(): {err}")
            except Exception:
                if not self.running:
                    break

    def _stream_activity(self) -> bool:
        """True if any media stream is still receiving data (session considered alive)."""
        now = time.time()
        for receiver in (self.screen_receiver, self.map_receiver):
            if receiver is not None and now - receiver.last_frame_time < 15.0:
                return True
        for ar in self.audio_receivers:
            if now - ar.last_packet_time < 15.0:
                return True
        return False

    def _handle_client_connection(self, sock: socket.socket, addr):
        # Register as the active session; any previous handler becomes stale and
        # must not touch shared state when it finally exits.
        with self._session_lock:
            self._session_gen += 1
            gen = self._session_gen
            self._teardown_session_state()

        if self.on_client_connected:
            self.on_client_connected()

        pair_setup = PairSetup(self.identity, self.pairings_store)
        pair_verify = PairVerify(self.identity, self.pairings_store)
        cipher: Optional[ControlCipher] = None

        read_buf = bytearray()
        plain_buf = bytearray()
        try:
            sock.settimeout(15.0)
            while self.running:
                try:
                    data = sock.recv(16384)
                except (socket.timeout, TimeoutError):
                    # No control traffic for a while: only give up if no media
                    # is flowing either (dead phone / vanished network).
                    if not self._stream_activity():
                        print(f"[RTSP] Conexión {addr} inactiva sin streams activos; liberando sesión.")
                        break
                    continue
                if not data:
                    break
                read_buf.extend(data)

                # Process buffer
                while read_buf:
                    prev_len = len(read_buf)
                    plain = b""
                    if cipher:
                        # Control channel is encrypted
                        plain, rest = cipher.decrypt(bytes(read_buf))
                        # Always keep unconsumed bytes (e.g. empty-plaintext ping
                        # frames must never eat the messages that follow them).
                        read_buf = bytearray(rest)
                        if plain:
                            plain_buf.extend(plain)
                    else:
                        plain_buf.extend(read_buf)
                        read_buf.clear()

                    requests, remaining = self._parse_rtsp_messages_plaintext(bytes(plain_buf))
                    plain_buf = bytearray(remaining)

                    for req in requests:
                        method = req.get("method", "")
                        path = req.get("path", "")
                        cseq = req.get("headers", {}).get("cseq", "?")
                        print(f"[RTSP] RX ({addr}): {method} {path} (CSeq: {cseq})")

                        resp_bytes = self._dispatch_request(req, pair_setup, pair_verify, addr)
                        if resp_bytes:
                            to_send = cipher.encrypt(resp_bytes) if cipher else resp_bytes
                            sock.sendall(to_send)
                            print(f"[RTSP] TX ({addr}): Respuesta a {method} ({len(to_send)} bytes)")

                            # If pair-setup completed, persist new pairing
                            if pair_setup.complete:
                                self._save_pairings()

                            # If pair-verify just completed, enable cipher for following requests!
                            if cipher is None and pair_verify.verified:
                                print(f"[RTSP] Pair-Verify completado con éxito para {addr}! Activando cifrado de control...")
                                cipher = pair_verify.create_cipher()

                    if cipher and not plain and len(read_buf) == prev_len:
                        # Incomplete encrypted frame: wait for more bytes instead of spinning.
                        break

        except Exception as e:
            print(f"[RTSP] Fin de conexión ({addr}): {e}")
        finally:
            try:
                sock.close()
            except Exception:
                pass
            with self._session_lock:
                stale = gen != self._session_gen
            if not stale:
                self._teardown_session_state()
                if self.on_session_ended:
                    self.on_session_ended()

    def _dispatch_request(self, req: dict, pair_setup: PairSetup, pair_verify: PairVerify, addr: tuple) -> bytes:
        method = req["method"]
        path = req["path"].lower()
        cseq = req["headers"].get("cseq", "0")
        body = req["body"]

        resp_headers = {"CSeq": cseq, "Server": "AirTunes/366.0"}
        resp_body = b""
        status_code = 200
        status_msg = "OK"

        if method == "OPTIONS":
            resp_headers["Public"] = "SETUP, RECORD, TEARDOWN, OPTIONS, GET_PARAMETER, SET_PARAMETER, POST, GET"

        elif path.endswith("/pair-setup"):
            resp_headers["Content-Type"] = "application/pairing+tlv8"
            resp_body = pair_setup.handle(body)

        elif path.endswith("/pair-verify"):
            resp_headers["Content-Type"] = "application/pairing+tlv8"
            resp_body = pair_verify.handle(body)

        elif path.endswith("/auth-setup"):
            auth_res = MfiSapAuthSetup.handle(body, self.mfi)
            if auth_res:
                resp_headers["Content-Type"] = "application/octet-stream"
                resp_body = auth_res
            else:
                status_code = 400
                status_msg = "Bad Request"

        elif path.endswith("/info"):
            resp_headers["Content-Type"] = "application/x-apple-binary-plist"
            resp_body = AirPlayInfoPlist.build(self.config, negotiated_features=self.negotiated_features)

        elif method == "SETUP":
            resp_headers["Content-Type"] = "application/x-apple-binary-plist"
            resp_body = self._handle_setup(body, pair_verify.shared_secret, addr)

        elif method == "RECORD":
            print(f"[RTSP] Sesión CarPlay en modo RECORD ({len(body)} bytes). Headers: {req.get('headers')}")
            if body:
                try:
                    rec_dict = plistlib.loads(body)
                    print(f"[RTSP] RECORD payload: {rec_dict}")
                except Exception:
                    pass
            if self.on_session_active:
                self.on_session_active()

        elif method == "TEARDOWN":
            print(f"[RTSP] TEARDOWN recibido ({len(body)} bytes). Headers: {req.get('headers')}")
            td_dict = {}
            if body:
                try:
                    td_dict = plistlib.loads(body)
                    print(f"[RTSP] TEARDOWN payload: {td_dict}")
                except Exception:
                    print(f"[RTSP] TEARDOWN raw body: {body.hex()}")
            # A TEARDOWN may list specific stream types (e.g. only alert audio
            # 101). Never kill unrelated streams because of it.
            td_types = set()
            for s in td_dict.get("streams") or []:
                if isinstance(s, dict) and "type" in s:
                    td_types.add(s.get("type"))
            self._teardown_streams(td_types)

        elif method == "POST" and path.endswith("/command"):
            print(f"[RTSP] POST /command recibido ({len(body)} bytes)")
            if body:
                try:
                    cmd_dict = plistlib.loads(body)
                    print(f"[RTSP] Command payload: {cmd_dict}")
                except Exception:
                    pass

        elif method == "POST" and path.endswith("/feedback"):
            # iOS asks for the playback position of each active audio stream.
            # Answering with a position counted at the wrong rate makes Siri,
            # calls and navigation prompts run ahead of the audio (#473/#644).
            try:
                fb = plistlib.loads(body) if body else {}
            except Exception:
                fb = {}
            fb_body = self._audio_feedback_response()
            if fb_body is not None:
                resp_headers["Content-Type"] = "application/x-apple-binary-plist"
                resp_body = fb_body
                try:
                    fb_streams = plistlib.loads(fb_body).get("streams", [])
                    print(f"[RTSP] /feedback respuesta: {fb_streams}")
                except Exception:
                    pass
            try:
                recv_pos = {ar.stream_type: (ar.packet_counter, round(ar.position_seconds, 3)) for ar in self.audio_receivers}
            except Exception:
                recv_pos = {}
            print(f"[RTSP] POST /feedback recibido ({len(body)} bytes) fb={fb} audio={recv_pos}")

        # Build RTSP response
        resp_headers["Content-Length"] = str(len(resp_body))
        hdr_str = f"RTSP/1.0 {status_code} {status_msg}\r\n"
        for k, v in resp_headers.items():
            hdr_str += f"{k}: {v}\r\n"
        hdr_str += "\r\n"

        return hdr_str.encode("ascii") + resp_body

    def _audio_feedback_response(self) -> Optional[bytes]:
        """Builds the /feedback plist for every active audio stream.

        An empty session keeps the protocol's empty 200 response; each active
        receiver reports type, RTP clock rate and, once its first packet has
        arrived, the streamConnectionID plus the sample currently playing.
        """
        if not self.audio_receivers:
            return None
        try:
            now_ns = time.monotonic_ns()
            ntp = ntp_now_plist_int()
            streams = [
                ar.feedback_entry(ntp, now_ns) for ar in self.audio_receivers
            ]
            if not streams:
                return None
            return plistlib.dumps({"streams": streams}, fmt=plistlib.FMT_BINARY)
        except Exception as e:
            print(f"[RTSP] No se pudo construir /feedback: {e}")
            return None

    def _handle_setup(self, body: bytes, shared_secret: Optional[bytes], client_addr: tuple) -> bytes:
        dict_body = {}
        try:
            dict_body = plistlib.loads(body)
        except Exception:
            pass

        streams = dict_body.get("streams", [])
        if not streams:
            # Phase 1 setup: timing and event port
            event_port = self._open_event_server(shared_secret)
            peer_timing_port = dict_body.get("timingPort", 0)
            timing_port = self._open_timing(peer_timing_port, client_addr)

            proposed_features = dict_body.get("features", [])
            enabled_features = ["iAPChannel", "viewAreas"]
            cluster = getattr(self.config, "cluster", None)
            if cluster and getattr(cluster, "enabled", False):
                if "altScreen" in proposed_features:
                    enabled_features.append("altScreen")
                    print("[RTSP] Cluster secundario negociado con éxito ('altScreen' activo).")
                else:
                    print("[RTSP] Aviso: iPhone no propuso 'altScreen' en SETUP Fase 1; cluster de mapas desactivado para esta sesión.")
            self.negotiated_features = set(enabled_features)

            resp = {
                "timingPort": timing_port,
                "eventPort": event_port,
                "enabledFeatures": enabled_features,
            }
            if dict_body.get("keepAliveLowPower") in (True, 1):
                resp["keepAlivePort"] = self._open_keepalive()

            print(f"[RTSP] SETUP Fase 1 respondido: timingPort={timing_port}, eventPort={event_port}, enabledFeatures={resp['enabledFeatures']}")
            return plistlib.dumps(resp, fmt=plistlib.FMT_BINARY)

        # Phase 2 setup: media streams
        resp_streams = []
        for s in streams:
            stype = s.get("type")
            conn_id_raw = s.get("streamConnectionID", 0)
            conn_id = str(conn_id_raw & 0xFFFFFFFFFFFFFFFF) if isinstance(conn_id_raw, int) and conn_id_raw < 0 else str(conn_id_raw)

            if stype == 110:  # Main Screen
                key = AirPlayCrypto.hkdf_sha512(
                    shared_secret or b"\x00" * 32,
                    f"DataStream-Salt{conn_id}".encode("ascii"),
                    b"DataStream-Output-Encryption-Key",
                    32,
                )
                low_lat = getattr(self.config.display, "low_latency", True)
                hw_acc = getattr(self.config.display, "hw_accel", True)
                self.screen_receiver = ScreenReceiver(
                    key,
                    self.on_video_frame,
                    on_need_keyframe=self.send_force_keyframe,
                    on_stalled=self.take_screen_resource,
                    low_latency=low_lat,
                    enable_hw_accel=hw_acc,
                    name="main",
                )
                sport = self.screen_receiver.start()
                resp_streams.append({"type": 110, "dataPort": sport})
                print(f"[RTSP] SETUP Fase 2: Stream de pantalla (110) asignado en TCP dataPort={sport} (conn_id={conn_id})")

            elif stype == 111:  # Alt / Cluster Screen (Maps)
                key = AirPlayCrypto.hkdf_sha512(
                    shared_secret or b"\x00" * 32,
                    f"DataStream-Salt{conn_id}".encode("ascii"),
                    b"DataStream-Output-Encryption-Key",
                    32,
                )
                map_cb = self.on_map_frame or self.on_video_frame
                hw_acc = getattr(self.config.display, "hw_accel", True)
                self.map_receiver = ScreenReceiver(
                    key,
                    map_cb,
                    on_need_keyframe=lambda: self.send_force_keyframe(uuid=AirPlayInfoPlist.ALT_DISPLAY_UUID),
                    on_stalled=None,
                    low_latency=True,
                    enable_hw_accel=hw_acc,
                    name="map",
                )
                sport = self.map_receiver.start()
                resp_streams.append({"type": 111, "dataPort": sport})
                print(f"[RTSP] SETUP Fase 2: Stream de mapas (111) asignado en TCP dataPort={sport} (conn_id={conn_id})")

            elif stype in [100, 101, 102]:  # Audio
                print(f"[RTSP] SETUP audio stream: {s}")
                key = AirPlayCrypto.hkdf_sha512(
                    shared_secret or b"\x00" * 32,
                    f"DataStream-Salt{conn_id}".encode("ascii"),
                    b"DataStream-Output-Encryption-Key",
                    32,
                )
                # DiPlay 0.2.13 (#295) + 0.2.19 (#644): clock each stream at
                # its own rate so 16 kHz calls/Siri/nav never play 3x fast.
                # The negotiated audioFormat is authoritative (a 16 kHz mono
                # Siri prompt played as 48 kHz stereo is heard as static).
                audio_type = s.get("audioType") or s.get("audio-type")
                audio_format = int(s.get("audioFormat") or 0)
                # The SETUP audioFormat is authoritative on every platform.
                # Type 101 alone suggests 16 kHz mono, but wireless voice
                # streams (Siri, navigation, app sounds) commonly negotiate
                # 24 or 48 kHz PCM/Opus. Playing those at 16 kHz is heard as
                # slow, distorted audio while the 48 kHz media stream is fine.
                rate, channels = AudioReceiver.params_for_setup(
                    audio_format, stype, audio_type
                )
                ar = AudioReceiver(
                    key, stream_type=stype, sample_rate=rate, channels=channels,
                    audio_format=audio_format,
                    stream_connection_id=conn_id_raw if isinstance(conn_id_raw, int) else 0,
                    playout_latency_ms=int(s.get("audioLatencyMs") or 0),
                    output_device=getattr(self.config, "audio_output", "system"),
                    audio_type=audio_type,
                    music_volume=getattr(self.config, "music_volume", 100),
                    app_volume=getattr(self.config, "app_volume", 100),
                )
                dport, cport = ar.start()
                self.audio_receivers.append(ar)
                stream_entry = {"type": stype, "dataPort": dport, "controlPort": cport}
                if conn_id_raw:
                    stream_entry["streamConnectionID"] = conn_id_raw
                resp_streams.append(stream_entry)
                # The phone announces the uplink port in this same SETUP
                # stream; capture only starts for a voice stream (or an app
                # stream that explicitly asked for input).
                self._maybe_start_microphone(
                    s, stype, audio_type, audio_format, conn_id,
                    shared_secret, client_addr,
                )
                print(f"[RTSP] SETUP Fase 2: Stream de audio ({stype}/{audio_type or '-'}, {ar.codec}, format=0x{audio_format:X}) asignado dataPort={dport} controlPort={cport} @ {rate}Hz x{channels}")

        return plistlib.dumps({"streams": resp_streams}, fmt=plistlib.FMT_BINARY)

    def _teardown_streams(self, stream_types: set):
        """Stops only the stream types requested by the phone.
        An empty set means a full teardown (stop everything)."""
        stop_all = not stream_types
        print(f"[RTSP] Deteniendo streams: {sorted(stream_types) if stream_types else 'todos'}")

        if stop_all or 110 in stream_types:
            if self.screen_receiver:
                try:
                    self.screen_receiver.stop()
                except Exception:
                    pass
                self.screen_receiver = None
        if stop_all or 111 in stream_types:
            if self.map_receiver:
                try:
                    self.map_receiver.stop()
                except Exception:
                    pass
                self.map_receiver = None

        remaining = []
        for ar in self.audio_receivers:
            if stop_all or ar.stream_type in stream_types:
                try:
                    ar.stop()
                except Exception:
                    pass
            else:
                remaining.append(ar)
        self.audio_receivers = remaining
        self._stop_microphones(stream_types)

    def _stop_microphones(self, stream_types: set):
        """Stops microphone uplinks for the given stream types (empty = all)."""
        stop_all = not stream_types
        remaining = []
        for sender in self.microphone_senders:
            if stop_all or sender.stream_type in stream_types:
                try:
                    sender.stop()
                except Exception:
                    pass
            else:
                remaining.append(sender)
        self.microphone_senders = remaining

    def update_microphone_settings(self, enabled: bool, input_device: str):
        """Applies a settings change; disabling also stops the live uplink."""
        self.config.microphone = bool(enabled)
        self.config.microphone_input = input_device or SYSTEM_INPUT
        if not self.config.microphone:
            self._stop_microphones(set())

    def update_audio_output(self, name: str):
        """Switches the output of every active receiver without a reconnect."""
        self.config.audio_output = name or "system"
        for ar in self.audio_receivers:
            try:
                ar.set_output_device(self.config.audio_output)
            except Exception:
                pass
        print(f"[Settings] Salida de audio en vivo: {self.config.audio_output}")

    def update_audio_levels(self, music_volume: int, app_volume: int):
        """Applies separate music/app gains to current and future streams."""
        self.config.music_volume = max(0, min(100, int(music_volume)))
        self.config.app_volume = max(0, min(100, int(app_volume)))
        for ar in self.audio_receivers:
            try:
                ar.set_audio_levels(
                    self.config.music_volume, self.config.app_volume
                )
            except Exception:
                pass
        print(
            "[Settings] Volúmenes: música "
            f"{self.config.music_volume}% / apps y voz {self.config.app_volume}%"
        )

    def _maybe_start_microphone(
        self,
        stream: dict,
        stream_type: int,
        audio_type,
        audio_format: int,
        conn_id: str,
        shared_secret: Optional[bytes],
        client_addr: tuple,
    ) -> Optional[MicrophoneSender]:
        """Starts the uplink when this SETUP stream asks for microphone audio.

        The key is the CarPlay ``DataStream-Input-Encryption-Key`` derived from
        the same connection salt as the downlink; the destination is the
        ``dataPort`` the phone sent in the SETUP stream (its listening port).
        """
        if stream_type != 100 or not getattr(self.config, "microphone", False):
            return None
        if not wants_microphone(audio_type, stream):
            return None
        try:
            port = int(stream.get("dataPort") or 0)
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535 or not shared_secret or not client_addr:
            return None

        fmt = input_format_for(audio_format, audio_type)
        if fmt is None:
            print(
                "[Microphone] El iPhone pidió un formato de entrada no soportado "
                f"(0x{int(audio_format or 0):X}); micrófono desactivado para este stream."
            )
            return None

        input_key = AirPlayCrypto.hkdf_sha512(
            shared_secret,
            f"DataStream-Salt{conn_id}".encode("ascii"),
            b"DataStream-Input-Encryption-Key",
            32,
        )
        host = str(client_addr[0])
        try:
            scope_id = int(client_addr[3]) if len(client_addr) >= 4 else 0
        except (TypeError, ValueError):
            scope_id = 0

        sender = MicrophoneSender(
            input_key,
            host,
            port,
            fmt,
            payload_type=stream_type,
            input_device=getattr(self.config, "microphone_input", SYSTEM_INPUT),
            scope_id=scope_id,
        )
        # A repeated SETUP for the same type replaces the previous uplink.
        self._stop_microphones({stream_type})
        if not sender.start():
            return None
        self.microphone_senders.append(sender)
        return sender

    def _open_timing(self, peer_timing_port: int, client_addr: tuple) -> int:
        if not self.ntp_clock:
            self.ntp_clock = NtpClock()
            timing_port = self.ntp_clock.listen()
        else:
            timing_port = self.ntp_clock.port

        if peer_timing_port > 0:
            if len(client_addr) >= 4:
                peer_dest = (client_addr[0], peer_timing_port, 0, client_addr[3])
            else:
                peer_dest = (client_addr[0], peer_timing_port)
            self.ntp_clock.start_sync(peer_dest)
        return timing_port

    def _open_keepalive(self) -> int:
        if self.keepalive_sock:
            try:
                self.keepalive_sock.close()
            except Exception:
                pass
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            sock.bind(("::", 0))
        except Exception:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))

        self.keepalive_sock = sock
        port = sock.getsockname()[1]

        def _drain_keepalive():
            buf = bytearray(512)
            while self.running and self.keepalive_sock:
                try:
                    self.keepalive_sock.recvfrom_into(buf)
                except Exception:
                    break

        threading.Thread(target=_drain_keepalive, daemon=True, name="CarPlay-KeepAlive").start()
        print(f"[RTSP] KeepAlive socket escuchando en puerto UDP {port}")
        return port

    def _open_event_server(self, shared_secret: Optional[bytes] = None) -> int:
        if self.event_server:
            try:
                self.event_server.close()
            except Exception:
                pass
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            sock.bind(("::", 0))
        except Exception:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))

        sock.listen(5)
        self.event_server = sock
        event_port = sock.getsockname()[1]
        print(f"[RTSP] Canal de eventos preparado y escuchando en puerto {event_port}")

        if shared_secret:
            threading.Thread(
                target=self._run_event_accept_and_read,
                args=(shared_secret,),
                daemon=True,
                name="CarPlay-EventAccept",
            ).start()

        return event_port

    def _run_event_accept_and_read(self, shared_secret: bytes):
        """Accept loop for the event channel: the iPhone may drop and re-open it
        without re-running RTSP SETUP, so keep accepting while the server lives."""
        write_key = AirPlayCrypto.hkdf_sha512(shared_secret, b"Events-Salt", b"Events-Write-Encryption-Key", 32)
        read_key = AirPlayCrypto.hkdf_sha512(shared_secret, b"Events-Salt", b"Events-Read-Encryption-Key", 32)

        while self.running:
            server = self.event_server
            if not server:
                return
            try:
                server.settimeout(1.0)
                try:
                    sock, addr = server.accept()
                except (socket.timeout, TimeoutError):
                    continue
                if self.event_server is not server:
                    # Superseded by a newer SETUP; drop the stale connection.
                    try:
                        sock.close()
                    except Exception:
                        pass
                    return
            except Exception as e:
                if self.running and self.event_server is server:
                    print(f"[RTSP-Event] Accept del canal de eventos finalizado: {e}")
                    return
                return

            print(f"[RTSP-Event] ¡Canal de eventos conectado desde {addr}!")
            sock.settimeout(1.0)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            with self.event_lock:
                if self.event_socket:
                    try:
                        self.event_socket.close()
                    except Exception:
                        pass
                self.event_socket = sock
                self.event_cipher = ControlCipher(read_key, write_key)

            self._read_event_connection(sock)

    def _read_event_connection(self, sock: socket.socket):
        """Reads iPhone events/commands and replies RTSP/1.0 200 OK until the
        connection dies, then releases the socket so senders fail fast."""
        read_buf = bytearray()
        plain_buf = bytearray()
        try:
            while self.running and self.event_socket is sock:
                try:
                    data = sock.recv(4096)
                except (socket.timeout, TimeoutError):
                    continue
                if not data:
                    break
                read_buf.extend(data)
                try:
                    plain, rest = self.event_cipher.decrypt(bytes(read_buf))
                except Exception as e:
                    print(f"[RTSP-Event] Error descifrando canal de eventos: {e}")
                    break
                read_buf = bytearray(rest)
                if plain:
                    plain_buf.extend(plain)
                    requests, rest_plain = self._parse_rtsp_messages_plaintext(bytes(plain_buf))
                    plain_buf = bytearray(rest_plain)
                    for req in requests:
                        m = req.get("method", "")
                        p = req.get("path", "")
                        if m.startswith("RTSP/") or m.startswith("HTTP/"):
                            # This is an iPhone response to our POST /command (e.g. 200 OK for forceKeyFrame), do not reply
                            continue
                        cseq = req.get("headers", {}).get("cseq", "0")
                        print(f"[RTSP-Event] RX: {m} {p} (CSeq: {cseq})")
                        resp = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nServer: AirTunes/366.0\r\nContent-Length: 0\r\n\r\n".encode("ascii")
                        with self.event_lock:
                            if self.event_socket is not sock:
                                break
                            enc_resp = self.event_cipher.encrypt(resp)
                            sock.sendall(enc_resp)
        except Exception as e:
            if self.running:
                print(f"[RTSP-Event] Canal de eventos cerrado: {e}")
        finally:
            with self.event_lock:
                if self.event_socket is sock:
                    self.event_socket = None
                    self.event_cipher = None
            try:
                sock.close()
            except Exception:
                pass
            if self.running:
                print("[RTSP-Event] Canal de eventos liberado; listo para reconexión del iPhone.")

    @staticmethod
    def _parse_rtsp_messages_plaintext(buffer: bytes):
        messages = []
        offset = 0
        while True:
            hdr_end = buffer.find(b"\r\n\r\n", offset)
            if hdr_end == -1:
                break

            hdr_bytes = buffer[offset:hdr_end].decode("latin-1")
            lines = hdr_bytes.split("\r\n")
            first_line = lines[0].split(" ")
            if len(first_line) < 2:
                break

            method = first_line[0]
            path = first_line[1]

            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_length = int(headers.get("content-length", "0"))
            body_start = hdr_end + 4
            body_end = body_start + content_length

            if len(buffer) < body_end:
                break

            body = buffer[body_start:body_end]
            messages.append({"method": method, "path": path, "headers": headers, "body": body})
            offset = body_end

        return messages, buffer[offset:]
