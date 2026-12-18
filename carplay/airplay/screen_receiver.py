"""
CarPlay Screen Stream Receiver and H.264 Video Decoder.
Receives encrypted TCP H.264 video streams from the iPhone, decrypts them with ChaCha20-Poly1305,
converts AVCC length prefixes to Annex B, and decodes frames using PyAV (FFmpeg).
"""

import socket
import struct
import sys
import threading
import time
from typing import Callable, Optional
import av
from carplay.crypto.airplay_crypto import AirPlayCrypto


def _is_raspberry_pi_5() -> bool:
    """True on the Raspberry Pi 5 family (BCM2712).

    The Pi 5 kept hardware HEVC decode but removed the H.264 block that the
    Pi 4 exposed through V4L2 M2M, so h264_v4l2m2m always fails with EINVAL
    (there is no H.264 device to run on). CPU multi-thread is the correct path.
    """
    hints = ("raspberry pi 5", "raspberry pi 500", "compute module 5", "bcm2712")
    for path in (
        "/proc/device-tree/compatible",
        "/proc/device-tree/model",
        "/sys/firmware/devicetree/base/compatible",
        "/sys/firmware/devicetree/base/model",
    ):
        try:
            with open(path, "rb") as handle:
                text = handle.read(512).replace(b"\x00", b" ").decode("ascii", "ignore").lower()
        except OSError:
            continue
        if any(hint in text for hint in hints):
            return True
    return False


class ScreenReceiver:
    HEADER_LEN = 128
    OPCODE_FRAME = 0
    OPCODE_CONFIG = 1

    def __init__(
        self,
        key: bytes,
        on_frame_decoded: Callable[[av.VideoFrame], None],
        on_need_keyframe: Optional[Callable[[], None]] = None,
        on_stalled: Optional[Callable[[], None]] = None,
        low_latency: bool = True,
        enable_hw_accel: bool = False,
        name: str = "screen",
    ):
        self.tag = f"[ScreenReceiver:{name}]"
        self.key = key
        self.on_frame_decoded = on_frame_decoded
        self.on_need_keyframe = on_need_keyframe
        self.on_stalled = on_stalled
        self.low_latency = low_latency
        self.enable_hw_accel = enable_hw_accel
        self._using_hw_accel = False
        self.decoder_name = "Inicializando..."
        self._hw_probe_failed = False
        self._hw_probe_avcc: Optional[bytes] = None
        self._lacks_h264_hw: Optional[bool] = None
        self._rpi5_notice_logged = False
        self._last_decoder_reset = 0.0
        self._healthy_ticks = 0

        self.server_socket: Optional[socket.socket] = None
        self.client_socket: Optional[socket.socket] = None
        self.running = False
        self.port = 0
        self.frame_counter = 0
        # Decoder lifecycle: every codec_context replacement goes through
        # _rebuild_decoder(), which also arms _needs_headers; that flag is
        # cleared once a frame decodes. first_frame_rendered only separates
        # "never started" from "stalled" for the watchdog, and survives
        # reconnects so the last picture stays on screen (DiPlay #669).
        self.first_frame_rendered = False
        self.sps_pps_annex_b: bytes = b""
        self.last_frame_time = time.time()
        self.stall_count = 0
        self._auth_failures = 0
        self._last_avcc: bytes = b""
        # DiPlay 0.2.16 (#496): measured FPS over the current window.
        self._fps_count = 0
        self._fps_start = time.monotonic()
        self.fps_measured = 0.0
        self.last_decoded_frame_time = time.time()
        self._consecutive_undecoded = 0
        self._rebuild_decoder()

        self._thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None

    def _create_codec_context(self):
        """Probes for GPU hardware decoders if enabled, falling back to multi-core software."""
        if not getattr(self, "enable_hw_accel", False):
            return self._create_software_codec_context()

        if self._lacks_h264_hw is None:
            self._lacks_h264_hw = _is_raspberry_pi_5()
        if self._lacks_h264_hw:
            if not self._rpi5_notice_logged:
                print(
                    f"{self.tag} [i] Raspberry Pi 5 (BCM2712) no tiene decodificador H.264 "
                    "por hardware (solo HEVC). Usando decodificador CPU multi-hilo."
                )
                self._rpi5_notice_logged = True
            return self._create_software_codec_context()

        # A failed probe is cached until the codec configuration changes, so
        # decoder rebuilds during recovery do not re-probe missing devices.
        if self._hw_probe_failed and self._hw_probe_avcc == self._last_avcc:
            return self._create_software_codec_context()

        failed_attempts = []

        # 1. Probe native hardware device contexts (VAAPI, DRM, CUDA, D3D11VA, etc.) via PyAV HWAccel
        try:
            from av.codec.hwaccel import HWAccel, hwdevices_available
            avail_devs = set(hwdevices_available())
            if sys.platform.startswith("linux"):
                dev_order = ["vaapi", "cuda", "vdpau", "qsv"]
            elif sys.platform == "win32":
                dev_order = ["d3d11va", "d3d12va", "cuda", "dxva2", "qsv", "amf"]
            elif sys.platform == "darwin":
                dev_order = ["videotoolbox", "cuda"]
            else:
                dev_order = list(avail_devs)

            for dev in dev_order:
                if dev in avail_devs:
                    try:
                        hw = HWAccel(dev, allow_software_fallback=True)
                        ctx = av.CodecContext.create("h264", "r", hwaccel=hw)
                        try:
                            ctx.options = {"flags": "low_delay"}
                        except Exception:
                            pass
                        # extradata must be in place before open(): FFmpeg
                        # copies it during avcodec_open2 and silently ignores
                        # later assignments on an open HW context.
                        self._apply_extradata(ctx)
                        ctx.open()
                        self._using_hw_accel = True
                        self.decoder_name = f"GPU ({dev.upper()})"
                        print(f"{self.tag} Decodificador H.264 acelerado por hardware GPU activo: {self.decoder_name}")
                        return ctx
                    except Exception as e:
                        failed_attempts.append(f"{dev}: {e}")
        except Exception as e:
            failed_attempts.append(f"hwaccel_api: {e}")

        # 2. Probe standalone hardware wrapper decoders (V4L2 M2M for RPi/SBCs, Rockchip MPP, Cuvid, QSV)
        standalone_candidates = ["h264_v4l2m2m", "h264_rkmpp", "h264_cuvid", "h264_qsv"]
        for name in standalone_candidates:
            if name in getattr(av, "codecs_available", ()):
                try:
                    ctx = av.CodecContext.create(name, "r")
                    try:
                        ctx.options = {"flags": "low_delay"}
                    except Exception:
                        pass
                    self._apply_extradata(ctx)
                    ctx.open()
                    self._using_hw_accel = True
                    self.decoder_name = f"GPU ({name})"
                    print(f"{self.tag} Decodificador H.264 acelerado por hardware GPU activo: {name}")
                    return ctx
                except Exception as e:
                    failed_attempts.append(f"{name}: {e}")

        # If none succeeded, clearly diagnose why hardware acceleration could not start
        diag = "; ".join(failed_attempts) if failed_attempts else "sin dispositivos compatibles en PyAV/FFmpeg"
        self._hw_probe_failed = True
        self._hw_probe_avcc = self._last_avcc
        print(f"{self.tag} [!] No se pudo activar aceleración GPU ({diag}). Usando decodificador CPU multi-hilo como respaldo.")
        return self._create_software_codec_context()

    def _apply_extradata(self, ctx) -> None:
        """Applies the last avcC record *before* the codec is opened."""
        if not self._last_avcc:
            return
        try:
            ctx.extradata = self._last_avcc
        except Exception as e:
            print(f"{self.tag} Aviso aplicando extradata: {e}")

    def _create_software_codec_context(self):
        """Creates high-performance multi-threaded software H.264 decoder (60 FPS baseline)."""
        self._using_hw_accel = False
        self.decoder_name = "CPU (Multi-hilo 60 FPS)"
        ctx = av.CodecContext.create("h264", "r")
        try:
            # Multi-core decoding. `flags=low_delay` is a decoder option;
            # fflags/tune are encoder/container options and only produced
            # UnusedOptionWarning noise.
            ctx.thread_count = 0
            if self.low_latency:
                ctx.options = {"flags": "low_delay"}
        except Exception:
            pass
        self._apply_extradata(ctx)
        try:
            ctx.open()
        except Exception as e:
            # A malformed avcC must not prevent decoding from in-band SPS/PPS.
            print(f"{self.tag} Aviso abriendo decodificador CPU: {e}")
            try:
                ctx.extradata = b""
                ctx.open()
            except Exception:
                pass
        return ctx

    def _rebuild_decoder(self, software_only: bool = False) -> None:
        """Replaces the H.264 decoder; the only place codec_context changes.

        `software_only` is for a GPU decoder that failed mid-stream; the new
        context still gets the stored avcC before open(). While no frame has
        decoded yet, _needs_headers keeps the stored SPS/PPS prepended in-band.
        """
        if software_only:
            self.codec_context = self._create_software_codec_context()
        else:
            self.codec_context = self._create_codec_context()
        self._needs_headers = bool(self.sps_pps_annex_b)

    def start(self, host: str = "::") -> int:
        """Binds TCP socket on available port and starts listening in background."""
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            sock.bind((host, 0))
        except Exception:
            # Fallback to IPv4
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", 0))

        sock.listen(1)
        self.server_socket = sock
        self.port = sock.getsockname()[1]
        self.running = True

        self._thread = threading.Thread(target=self._run_server, daemon=True, name="CarPlay-ScreenReceiver")
        self._thread.start()
        # Single continuous keyframe & stall recovery watchdog (survives reconnects)
        self._watchdog_thread = threading.Thread(
            target=self._run_watchdog,
            daemon=True,
            name="CarPlay-VideoWatchdog",
        )
        self._watchdog_thread.start()
        return self.port

    def stop(self):
        self.running = False
        if self.client_socket:
            try:
                self.client_socket.close()
            except Exception:
                pass
        if self.server_socket:
            try:
                self.server_socket.close()
            except Exception:
                pass

    def _run_server(self):
        """Accept loop: the iPhone may drop and re-open the video data channel
        without re-running RTSP SETUP. Accept every reconnect while running."""
        while self.running:
            try:
                self.server_socket.settimeout(1.0)
                try:
                    client, addr = self.server_socket.accept()
                except (socket.timeout, TimeoutError):
                    continue
                print(f"{self.tag} ¡Canal de vídeo TCP conectado desde {addr}!")
                self.client_socket = client
                # Optimize TCP socket for high-throughput, low-latency video streaming
                try:
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass
                client.settimeout(4.0)

                self._prepare_for_new_client()
                self._handle_client(client)
                try:
                    client.close()
                except Exception:
                    pass
                if self.client_socket is client:
                    self.client_socket = None
                if self.running:
                    print(f"{self.tag} Canal de vídeo cerrado; reactivando escucha para reconexión del iPhone...")
            except Exception as e:
                if self.running:
                    print(f"{self.tag} Error en canal de vídeo: {e}")
                    time.sleep(0.5)

    def _prepare_for_new_client(self):
        """Reset per-connection decode state and request a fresh keyframe."""
        self.last_frame_time = time.time()
        self.last_decoded_frame_time = time.time()
        self._consecutive_undecoded = 0
        self.stall_count = 0
        self._auth_failures = 0
        self._rebuild_decoder()
        if self.on_need_keyframe:
            self.on_need_keyframe()

    def reset_decoder(self):
        """Resets the H.264 decoder to await the next IDR keyframe.

        Keeps the TCP channel and the encryption counter intact: the iPhone
        does NOT spontaneously re-open the video socket after we close it
        (observed in real logs: close -> accept loops forever with no
        reconnect), so recovery must happen on the live socket."""
        try:
            self._last_decoder_reset = time.monotonic()
            self._rebuild_decoder()
            self._auth_failures = 0
        except Exception as e:
            print(f"{self.tag} Aviso reseteando decodificador: {e}")

    def _run_watchdog(self):
        """Continuous watchdog: rebuilds a stuck decoder and requests keyframes.

        Network silence and a live network with a stuck decoder are separate
        failure modes. Rebuilding only when the socket went silent meant that,
        while frames kept arriving but decoded nothing, the watchdog requested
        IDR keyframes forever without ever recovering (the frozen screen seen
        in real logs).
        """
        while self.running:
            time.sleep(1.0)
            if not self.running:
                break
            now = time.time()
            if not self.first_frame_rendered:
                if self.on_need_keyframe:
                    self.on_need_keyframe()
                continue

            elapsed_net = now - self.last_frame_time
            elapsed_decode = now - getattr(self, "last_decoded_frame_time", self.last_frame_time)
            now_mono = time.monotonic()
            since_reset = (
                now_mono - self._last_decoder_reset if self._last_decoder_reset else None
            )

            if elapsed_decode <= 1.0 and elapsed_net <= 2.0:
                # Sustained healthy decoding clears the stall escalation; a
                # single isolated frame every few seconds does not.
                self._healthy_ticks += 1
                if self._healthy_ticks >= 4:
                    self.stall_count = 0
            else:
                self._healthy_ticks = 0

            if elapsed_net > 5.0:
                self.stall_count += 1
                if since_reset is None or since_reset >= 2.0:
                    self.reset_decoder()
                if self.on_need_keyframe:
                    print(f"{self.tag} Vídeo inactivo hace {elapsed_net:.1f}s — solicitando recuperación (forceKeyFrame #{self.stall_count})...")
                    try:
                        delivered = self.on_need_keyframe()
                    except Exception:
                        delivered = True
                    if delivered is False and self.stall_count % 5 == 1:
                        print(f"{self.tag} [!] Sin canal de eventos: el iPhone cerró la sesión o el TEARDOWN la terminó; esperando reconexión (no es un stall recuperable).")
                if self.stall_count >= 3:
                    if self.on_stalled and (self.stall_count - 3) % 6 == 0:
                        print(f"{self.tag} Re-solicitando recurso de pantalla (takeScreenResource) para reactivar flujo...")
                        try:
                            self.on_stalled()
                        except Exception:
                            pass
                if self.stall_count >= 30:
                    self.stall_count = 0
            elif elapsed_net < 3.0 and elapsed_decode > 2.0:
                # Network active, but decoder produces no frames: the decoder
                # itself is stuck (missing IDR / bad reference state). Rebuild
                # it and request an IDR so the next keyframe decodes on a
                # clean context.
                self.stall_count += 1
                rebuilt = False
                if since_reset is None or since_reset >= 1.5:
                    self.reset_decoder()
                    rebuilt = True
                if self.on_need_keyframe:
                    accion = "reconstruyendo decodificador y " if rebuilt else ""
                    print(f"{self.tag} Flujo de vídeo activo pero sin fotogramas decodificados hace {elapsed_decode:.1f}s — {accion}solicitando IDR KeyFrame #{self.stall_count}...")
                    try:
                        self.on_need_keyframe()
                    except Exception:
                        pass
                if self.stall_count >= 3:
                    if self.on_stalled and (self.stall_count - 3) % 4 == 0:
                        print(f"{self.tag} Re-solicitando recurso de pantalla (takeScreenResource) para reactivar flujo...")
                        try:
                            self.on_stalled()
                        except Exception:
                            pass
                if self.stall_count >= 30:
                    self.stall_count = 0

    def _read_exact(self, sock: socket.socket, count: int) -> Optional[bytes]:
        if count == 0:
            return b""
        buf = bytearray()
        while len(buf) < count and self.running:
            try:
                chunk = sock.recv(count - len(buf))
                if not chunk:
                    return None
                buf.extend(chunk)
            except socket.timeout:
                continue
            except Exception:
                return None
        return bytes(buf)

    def _handle_client(self, sock: socket.socket):
        print(f"{self.tag} Escuchando paquetes H.264 del iPhone...")
        while self.running:
            header = self._read_exact(sock, self.HEADER_LEN)
            if header is None:
                print(f"{self.tag} Fin de conexión del canal de vídeo (EOF/Socket cerrado)")
                break

            body_size = struct.unpack_from("<I", header, 0)[0]
            if body_size > 8 * 1024 * 1024:  # 8MB safety bound
                print(f"{self.tag} Tamaño de paquete anómalo ({body_size} bytes)")
                break

            body = self._read_exact(sock, body_size)
            if body is None:
                print(f"{self.tag} Incompleto: no se pudieron leer {body_size} bytes")
                break

            opcode = header[4]
            if opcode == self.OPCODE_FRAME:
                if body_size > 0:
                    self._handle_video_frame(header, body)
            elif opcode == self.OPCODE_CONFIG:
                if body_size > 0:
                    self._handle_video_config(body)
            elif opcode == 2:
                # Video channel heartbeat / sync marker from iPhone, ignore silently
                pass
            else:
                print(f"{self.tag} Mensaje de vídeo (opcode={opcode}, size={body_size})")

    def _try_open_frame(self, body: bytes, header: bytes, counter: int):
        nonce = AirPlayCrypto.nonce64(counter)
        try:
            return AirPlayCrypto.chacha_open(self.key, nonce, body, aad=header)
        except Exception:
            return None

    def _handle_video_frame(self, header: bytes, body: bytes):
        self.last_frame_time = time.time()

        if len(body) >= 16:
            plaintext = self._try_open_frame(body, header, self.frame_counter)
            if plaintext is None:
                # Nonce counter may have desynced (e.g. the video channel was
                # re-opened mid-stream). Probe a small window plus stream-restart
                # counters before giving up on this frame.
                for delta in range(1, 5):
                    plaintext = self._try_open_frame(body, header, self.frame_counter + delta)
                    if plaintext is not None:
                        print(f"{self.tag} Contador de fotogramas resincronizado ({self.frame_counter} -> {self.frame_counter + delta})")
                        self.frame_counter += delta
                        break
                else:
                    for restart in (0, 1):
                        plaintext = self._try_open_frame(body, header, restart)
                        if plaintext is not None:
                            print(f"{self.tag} Contador de fotogramas reiniciado a {restart} (stream reiniciado por el iPhone)")
                            self.frame_counter = restart
                            break
            self.frame_counter += 1
            if plaintext is None:
                self._auth_failures += 1
                if self._auth_failures <= 3 or self._auth_failures % 50 == 0:
                    print(f"{self.tag} [!] Fallo desencriptando fotograma #{self.frame_counter} (intento #{self._auth_failures})")
                if self.on_need_keyframe and self._auth_failures in (3, 10, 30):
                    self.on_need_keyframe()
                return
            self._auth_failures = 0
            if self.frame_counter == 1:
                print(f"{self.tag} ¡Primer paquete H.264 recibido y desencriptado con éxito ({len(plaintext)} bytes)!")
            elif self.frame_counter < 6:
                print(f"{self.tag} Fotograma #{self.frame_counter} recibido ({len(plaintext)} bytes)")
            elif self.frame_counter % 60 == 0:
                print(f"{self.tag} Vídeo activo: fotograma #{self.frame_counter} ({len(plaintext)} bytes)")
        else:
            plaintext = body

        annex_b_data = self.length_prefixed_to_annex_b(plaintext)
        if self._needs_headers:
            # Inject the stored SPS/PPS until this decoder has seen them.
            if not (b"\x00\x00\x00\x01\x67" in annex_b_data or b"\x00\x00\x00\x01\x27" in annex_b_data):
                annex_b_data = self.sps_pps_annex_b + annex_b_data

        decoded_frames = []
        failed = False
        try:
            decoded_frames = self._decode_annex_b(annex_b_data)
        except Exception as e:
            failed = True
            if getattr(self, "_using_hw_accel", False):
                print(f"{self.tag} Fallo en decodificador GPU ({e}) — cambiando a decodificador CPU multi-hilo...")
                self._rebuild_decoder(software_only=True)
                # Retry the same payload in software instead of dropping the
                # frame and freezing until a keyframe arrives.
                try:
                    decoded_frames = self._decode_annex_b(annex_b_data)
                except Exception as retry_error:
                    print(f"{self.tag} Aviso decodificando H.264: {retry_error}")
            else:
                print(f"{self.tag} Aviso decodificando H.264: {e}")

        if decoded_frames:
            self._needs_headers = False
            now_decoded = time.time()
            previous_decode = self.last_decoded_frame_time
            self.last_decoded_frame_time = now_decoded
            # Clear stall escalation only if decoding was already healthy; an
            # isolated keyframe after a 2-3 s freeze must keep escalating.
            if now_decoded - previous_decode <= 1.5:
                self.stall_count = 0
            self._consecutive_undecoded = 0
        else:
            self._consecutive_undecoded += 1
            if self._consecutive_undecoded in (5, 15, 30, 60):
                if self.on_need_keyframe:
                    self.on_need_keyframe()
            if failed and self.on_need_keyframe:
                self.on_need_keyframe()

        for frame in decoded_frames:
            if not self.first_frame_rendered:
                self.first_frame_rendered = True
                print(f"{self.tag} ¡Primer fotograma decodificado y renderizado en pantalla ({frame.width}x{frame.height}) [{self.decoder_name}]!")
            self._fps_count += 1
            now_mono = time.monotonic()
            if now_mono - self._fps_start >= 5.0:
                self.fps_measured = self._fps_count / max(0.001, now_mono - self._fps_start)
                print(f"{self.tag} FPS medidos: {self.fps_measured:.1f} ({self.decoder_name})")
                self._fps_count = 0
                self._fps_start = now_mono
            self.on_frame_decoded(frame)

    def _decode_annex_b(self, data: bytes):
        """Feeds one decrypted Annex-B frame to the active decoder."""
        # Bind the context locally: reset_decoder() may swap it from the
        # watchdog thread while this frame is in flight. Parsing and decoding
        # with the same context keeps that harmless.
        context = self.codec_context
        frames = []
        for packet in context.parse(data):
            frames.extend(context.decode(packet))
        return frames

    def _handle_video_config(self, body: bytes):
        try:
            print(f"{self.tag} Configuración de códec de vídeo recibida ({len(body)} bytes)")
            avcc = None
            for tag in [b"avcC", b"hvcC"]:
                idx = body.find(tag)
                if idx != -1:
                    avcc = body[idx + 4:]
                    break
            if avcc is None:
                avcc = body

            self.sps_pps_annex_b = self.avcc_to_annex_b(avcc)
            if self.sps_pps_annex_b:
                print(f"{self.tag} Parámetros SPS/PPS extraídos ({len(self.sps_pps_annex_b)} bytes Annex-B)")

            if avcc == self._last_avcc and self.codec_context is not None:
                # Same configuration received again: do not destroy active decoder mid-stream
                return
            self._last_avcc = avcc
            self._rebuild_decoder()
            if self.on_need_keyframe:
                self.on_need_keyframe()
        except Exception as e:
            print(f"{self.tag} Aviso configurando extradata: {e}")

    @staticmethod
    def avcc_to_annex_b(avcc: bytes) -> bytes:
        """Parses AVCDecoderConfigurationRecord and extracts SPS and PPS as Annex B NAL units."""
        if len(avcc) < 7:
            return b""
        try:
            if avcc[0] != 1:
                return b""
            annex_b = bytearray()
            offset = 5
            num_sps = avcc[offset] & 0x1F
            offset += 1
            for _ in range(num_sps):
                if offset + 2 > len(avcc):
                    break
                sps_len = struct.unpack_from(">H", avcc, offset)[0]
                offset += 2
                if offset + sps_len > len(avcc):
                    break
                annex_b.extend(b"\x00\x00\x00\x01")
                annex_b.extend(avcc[offset : offset + sps_len])
                offset += sps_len

            if offset < len(avcc):
                num_pps = avcc[offset]
                offset += 1
                for _ in range(num_pps):
                    if offset + 2 > len(avcc):
                        break
                    pps_len = struct.unpack_from(">H", avcc, offset)[0]
                    offset += 2
                    if offset + pps_len > len(avcc):
                        break
                    annex_b.extend(b"\x00\x00\x00\x01")
                    annex_b.extend(avcc[offset : offset + pps_len])
                    offset += pps_len

            return bytes(annex_b)
        except Exception:
            return b""

    @staticmethod
    def length_prefixed_to_annex_b(payload: bytes) -> bytes:
        """Replaces 4-byte big-endian NAL unit length headers with Annex B 0x00000001 start codes."""
        if len(payload) < 4:
            return payload

        # Check if already starts with 0x00000001
        if payload[:4] == b"\x00\x00\x00\x01":
            return payload

        result = bytearray()
        offset = 0
        total_len = len(payload)

        while offset + 4 <= total_len:
            nal_len = struct.unpack_from(">I", payload, offset)[0]
            offset += 4
            if nal_len <= 0 or offset + nal_len > total_len:
                # Incomplete or invalid length, fallback to raw
                return payload

            result.extend(b"\x00\x00\x00\x01")
            result.extend(payload[offset : offset + nal_len])
            offset += nal_len

        return bytes(result)
