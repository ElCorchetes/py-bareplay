"""
CarPlay Audio Stream Receiver.
Listens on UDP ports for RTP audio datagrams, decrypts packets with ChaCha20-Poly1305,
converts network Big-Endian / compressed streams, and plays pristine audio to speakers
using sounddevice or ALSA with decoupled queueing.
"""

import array
import os
import socket
import sys
import struct
import threading
import queue
import time
from typing import Optional, Tuple
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.utils.platform import (
    is_alsa_internal_device,
    suppress_alsa_errors,
    suppress_c_stderr,
)


def _desktop_pulse_uid_mismatch() -> Optional[str]:
    """
    Detects the classic root-vs-desktop-session audio deadlock: the process runs
    as uid 0 while XDG_RUNTIME_DIR points at another user's runtime directory.
    PulseAudio/PipeWire reject native connections from root to a per-user
    runtime dir, so every write() fails no matter how many times the sink is
    reopened. Returns an actionable Spanish diagnostic, or None when the
    environment looks consistent (or on platforms without getuid, e.g. Windows).
    """
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return None
    try:
        uid = getuid()
    except Exception:
        return None
    if uid != 0:
        return None

    runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
    if not runtime:
        return None
    try:
        runtime_uid = os.stat(runtime).st_uid
    except Exception:
        return None
    if runtime_uid == 0:
        return None

    return (
        "[AudioReceiver] ⚠ El proceso corre como root (uid 0) pero PulseAudio pertenece "
        f"al uid {runtime_uid} ({runtime}); PulseAudio rechaza conexiones nativas de root, "
        "así que sounddevice/aplay no alcanzan tu sesión de audio.\n"
        "Se intentará un fallback: aplay ejecutado como tu usuario de escritorio.\n"
        "Si aun así no hay audio, opciones:\n"
        "  1) Ejecuta la app como tu usuario normal (sin sudo): python main.py\n"
        "  2) O lánzala con el entorno del escritorio: sudo -E -u $SUDO_USER python main.py\n"
        "  3) O habilita PulseAudio por TCP y reinicia la app:\n"
        "       pactl load-module module-native-protocol-tcp auth-anonymous=1\n"
        "       PULSE_SERVER=tcp:localhost:4713 python main.py"
    )


def _user_identity(uid: int) -> Optional[Tuple[str, int, str]]:
    """Resolves (username, gid, home) for uid; None off-POSIX or for unknown uid."""
    try:
        import pwd
    except ImportError:
        return None
    try:
        entry = pwd.getpwuid(uid)
    except Exception:
        return None
    return entry.pw_name, entry.pw_gid, entry.pw_dir


def _demote_preexec(uid: int, gid: int):
    """preexec_fn that drops the child to the desktop user.

    Only raw syscalls (setgid/setuid) on purpose: preexec_fn runs between
    fork() and exec() in a threaded process, so it must not allocate.
    """
    def _apply():
        try:
            os.setgid(gid)
        except Exception:
            pass
        try:
            os.setuid(uid)
        except Exception:
            pass
    return _apply

try:
    import sounddevice as sd
except ImportError:
    sd = None

SYSTEM_AUDIO_OUTPUT = "system"


def _sanitize_volume(value, default: int = 100) -> int:
    """Clamps a local gain percentage to 0..100."""
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return default


def _normalized_device_name(name: str) -> str:
    return " ".join(name.replace(" )", ")").split()).casefold()


def _default_wasapi_output() -> Optional[int]:
    """PortAudio's default WASAPI output, or None when that host API is absent.

    MME is PortAudio's Windows default. It truncates device names and resamples
    every stream through the shared mixer at the endpoint's default rate (often
    44.1 kHz), a poor path for 48 kHz mono voice. WASAPI keeps 48 kHz native and
    lets Siri use the same stereo format as music.
    """
    if sd is None:
        return None
    try:
        for api in sd.query_hostapis():
            if "wasapi" in str(api.get("name") or "").casefold():
                index = int(api.get("default_output_device", -1))
                if index >= 0:
                    return index
    except Exception:
        pass
    return None


_OUTPUT_DEVICES_CACHE = None
_OUTPUT_DEVICES_CACHE_TIME = 0.0
_OUTPUT_DEVICES_SD_ID = None


def list_output_devices(force_refresh: bool = False) -> list[str]:
    """Names of output devices that can carry the 48 kHz interleaved stream."""
    global _OUTPUT_DEVICES_CACHE, _OUTPUT_DEVICES_CACHE_TIME, _OUTPUT_DEVICES_SD_ID
    if sd is None:
        return []
    now = time.monotonic()
    import types
    if (
        not force_refresh
        and isinstance(sd, types.ModuleType)
        and _OUTPUT_DEVICES_CACHE is not None
        and (now - _OUTPUT_DEVICES_CACHE_TIME < 15.0)
    ):
        return list(_OUTPUT_DEVICES_CACHE)

    try:
        devices = list(sd.query_devices())
        hostapis = list(sd.query_hostapis())
    except Exception:
        return []
    # WASAPI exposes full names; MME truncates them at 31 characters. Use it
    # when present, otherwise list whatever host API PortAudio offers.
    wasapi = {
        index
        for index, api in enumerate(hostapis)
        if "wasapi" in str(api.get("name") or "").casefold()
    }
    suppress_alsa_errors()
    candidates = []
    for index, device in enumerate(devices):
        if int(device.get("max_output_channels") or 0) < 2:
            continue
        if wasapi and int(device.get("hostapi") or 0) not in wasapi:
            continue
        name = " ".join(str(device.get("name") or "").split()).replace(" )", ")")
        folded = name.casefold()
        if not name or folded in ("output ()", "microsoft sound mapper - output", "controlador primario de sonido"):
            continue
        if is_alsa_internal_device(name):
            continue
        try:
            with suppress_c_stderr():
                sd.check_output_settings(
                    device=index, samplerate=48000, channels=2, dtype="int16"
                )
        except Exception:
            continue
        candidates.append(name)

    # Drop the truncated MME duplicate when the full WASAPI name is present.
    names: list[str] = []
    folded_names = {_normalized_device_name(name) for name in candidates}
    for name in candidates:
        normalized = _normalized_device_name(name)
        if any(
            other != normalized and other.startswith(normalized)
            for other in folded_names
        ):
            continue
        if normalized not in {_normalized_device_name(existing) for existing in names}:
            names.append(name)
    result = sorted(names, key=str.casefold)
    _OUTPUT_DEVICES_CACHE = result
    _OUTPUT_DEVICES_CACHE_TIME = now
    return list(result)


def resolve_output_device(name: Optional[str]) -> Optional[int]:
    """Maps a saved output-device name to its PortAudio index, or None.

    The same endpoint appears once per host API. Prefer WASAPI on Windows:
    MME truncates names and resamples every stream through the shared mixer.
    """
    if sd is None:
        return None
    if not name or name == SYSTEM_AUDIO_OUTPUT:
        return _default_wasapi_output()
    try:
        target = _normalized_device_name(name)
        wasapi = {
            index
            for index, api in enumerate(sd.query_hostapis())
            if "wasapi" in str(api.get("name") or "").casefold()
        }
        matches = []
        for index, device in enumerate(sd.query_devices()):
            if int(device.get("max_output_channels") or 0) <= 0:
                continue
            device_name = _normalized_device_name(str(device.get("name") or ""))
            if device_name == target:
                preferred = int(device.get("hostapi") or 0) in wasapi
                matches.append((0 if preferred else 1, index))
        if matches:
            return min(matches)[1]
    except Exception:
        pass
    # A stale/truncated saved name must not silently fall back to MME; use
    # the default WASAPI endpoint when one exists.
    return _default_wasapi_output()

try:
    import numpy as np
except ImportError:
    np = None

try:
    import av
except ImportError:
    av = None


class AudioReceiver:
    RTP_HEADER_LEN = 12

    # Sink strategies, tried in order. "aplay_desktop_user" spawns aplay demoted
    # to the desktop user so a root process can still reach the user's
    # PulseAudio (which refuses native connections from uid 0).
    SINK_STRATEGIES = ("sounddevice", "aplay", "aplay_desktop_user")

    # Every receiver opens its sink as stereo. Mono voice streams are
    # duplicated to L/R instead of asking Windows/HDMI for a mono endpoint.
    SINK_CHANNELS = 2

    # Sink restart pacing: quick recycles recover transient device loss
    # (unplug/suspend within a few chunks); once failures persist we escalate
    # to the next fallback strategy, and the last one is probed slowly so a
    # permanently broken sink can never hot-loop reopen/write/fail again.
    MAX_FAST_RESTARTS = 3
    RESTART_BACKOFF_SECONDS = 0.5
    SLOW_PROBE_SECONDS = 30.0

    # Fallback stream-type sample rates, used only when SETUP omits
    # audioFormat. Entertainment (100/media) and high audio (102) run at
    # 48 kHz stereo; the alternative prompt stream (101) defaults to 16 kHz
    # mono. The negotiated audioFormat always wins when it is present.
    STREAM_PARAMS = {
        100: (48000, 2),
        101: (16000, 1),
        102: (48000, 2),
    }
    VOICE_AUDIO_TYPES = frozenset({
        "telephony", "speechrecognition", "speech", "siri",
        "navigation", "alert", "call", "voice",
    })

    # PCM bits the iPhone negotiates in SETUP (DiPlay AudioStreamCodec).
    PCM_FORMATS = {
        0x4: (8000, 1),
        0x8: (8000, 2),
        0x10: (16000, 1),
        0x20: (16000, 2),
        0x40: (24000, 1),
        0x80: (24000, 2),
        0x100: (32000, 1),
        0x200: (32000, 2),
        0x400: (44100, 1),
        0x800: (44100, 2),
        0x4000: (48000, 1),
        0x8000: (48000, 2),
    }

    @classmethod
    def params_for_stream(cls, stream_type: int, audio_type: object = None) -> tuple:
        """Returns (sample_rate, channels) for a SETUP stream.

        An explicit voice audioType always wins (16 kHz mono); otherwise the
        stream-type table applies, defaulting to 48 kHz stereo.
        """
        if isinstance(audio_type, str) and audio_type.strip().lower() in cls.VOICE_AUDIO_TYPES:
            return (16000, 1)
        return cls.STREAM_PARAMS.get(stream_type, (48000, 2))

    @classmethod
    def params_for_setup(
        cls, audio_format: int, stream_type: int, audio_type: object = None
    ) -> tuple:
        """Returns the (sample_rate, channels) the phone actually negotiated.

        The SETUP ``audioFormat`` bits are authoritative (DiPlay
        AudioStreamCodec.fromFormatBits). Guessing from the stream type made a
        16 kHz mono Siri/alert PCM stream play as 48 kHz stereo, which sounds
        like a single burst of static.
        """
        fmt = int(audio_format or 0)
        if fmt & 0x800000:  # AAC-LC 48 kHz stereo
            return (48000, 2)
        if fmt & 0x400000:  # AAC-LC 44.1 kHz stereo
            return (44100, 2)
        if fmt & 0x70000000:  # Opus (Siri/voice), decoded at 48 kHz mono
            return (48000, 1)
        pcm = cls.PCM_FORMATS.get(fmt)
        if pcm:
            return pcm
        return cls.params_for_stream(stream_type, audio_type)

    @staticmethod
    def codec_for(audio_format: int, stream_type: int) -> str:
        """Codec selected by the iPhone for a SETUP stream.

        The low bits are the uncompressed L16 formats. 0x800000 is AAC-LC
        (the only format advertised for the type-102 media stream) and the
        0x70000000 mask is Opus, which iOS picks for Siri and some voice
        streams even when PCM is also offered.
        """
        fmt = int(audio_format or 0)
        if fmt & 0x800000:
            return "aac"
        if fmt & 0x70000000:
            return "opus"
        if fmt == 0 and stream_type == 102:
            # Type 102 is normally AAC-LC; tolerate a phone that omits the
            # format field instead of playing compressed bytes as PCM. A
            # known PCM bit on 102 must still be played as PCM.
            return "aac"
        return "pcm"

    @staticmethod
    def rtp_clock_rate_for(audio_format: int, sample_rate: int) -> int:
        """Rate of the stream's RTP timestamps, not its decode rate.

        Opus always decodes at 48 kHz, but iOS keeps the negotiated clock:
        0x10000000 counts at 16 kHz, 0x20000000 at 24 kHz and 0x40000000
        at 48 kHz. Reporting those timestamps at the 48 kHz decode rate
        makes the playback position run ahead of the audio (DiPlay #473).
        """
        fmt = int(audio_format or 0)
        if fmt & 0x40000000:
            return 48000
        if fmt & 0x20000000:
            return 24000
        if fmt & 0x10000000:
            return 16000
        return int(sample_rate or 0)

    def __init__(
        self,
        key: bytes,
        stream_type: int = 100,
        sample_rate: int = 48000,
        channels: int = 2,
        audio_format: int = 0,
        stream_connection_id: int = 0,
        playout_latency_ms: int = 0,
        output_device: str = SYSTEM_AUDIO_OUTPUT,
        audio_type: object = None,
        music_volume: int = 100,
        app_volume: int = 100,
    ):
        self.key = key
        self.stream_type = stream_type
        self.sample_rate = sample_rate
        self.channels = max(1, min(2, int(channels or 1)))
        self.sink_channels = self.SINK_CHANNELS
        self.audio_format = int(audio_format or 0)
        self.stream_connection_id = int(stream_connection_id or 0)
        self.playout_latency_ms = max(0, int(playout_latency_ms or 0))
        self.audio_type = (
            str(audio_type).strip().lower()
            if isinstance(audio_type, str)
            else ""
        )
        self.music_volume = _sanitize_volume(music_volume)
        self.app_volume = _sanitize_volume(app_volume)
        self.volume = self.music_volume if self.is_music else self.app_volume
        self.rtp_clock_rate = self.rtp_clock_rate_for(self.audio_format, sample_rate)
        self.output_device = output_device or SYSTEM_AUDIO_OUTPUT
        self.codec = self.codec_for(audio_format, stream_type)
        self.compressed = self.codec != "pcm"

        self.data_socket: Optional[socket.socket] = None
        self.control_socket: Optional[socket.socket] = None
        self.running = False
        self.data_port = 0
        self.control_port = 0

        self.packet_counter = 0
        self.last_packet_time = time.time()
        # Playback position clocked at this stream's own rate (DiPlay #644):
        # played_frames counts host PCM frames actually written to the sink,
        # so position_seconds stays correct for 16 kHz voice prompts.
        self.played_frames = 0
        self.received_frames = 0
        # First RTP timestamp of the stream; /feedback reports sampleTime on
        # the RTP clock anchored here, so Opus 24 kHz is not counted at 48 kHz.
        self.first_rtp_timestamp: Optional[int] = None
        self._working_candidate: Optional[int] = None
        self._audio_decoder = None
        self._audio_resampler = None

        self._audio_queue = queue.Queue(maxsize=40)
        self._recv_thread: Optional[threading.Thread] = None
        self._control_thread: Optional[threading.Thread] = None
        self._playback_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None

        self._sound_stream = None
        self._aplay_proc = None
        self._last_write_ts = time.time()
        self._sink_lock = threading.Lock()
        self._sink_restart_count = 0
        self._sink_probe_due = 0.0
        self._sink_strategy = 0
        self._audio_env_hint_shown = False
        self._sink_reload_requested = False

    @property
    def is_music(self) -> bool:
        """True for the media/music stream, false for apps and voice.

        CarPlay sends main media as type 102 (AAC) and/or type 100 with
        audioType='media'; navigation, alerts and Siri use 100/101 with
        default/speechRecognition/alert/telephony. This is a local category,
        not an AirPlay protocol field.
        """
        return self.stream_type == 102 or self.audio_type == "media"

    def set_audio_levels(self, music_volume: int, app_volume: int):
        """Updates this stream's local gain without reopening the sink."""
        self.music_volume = _sanitize_volume(music_volume, self.music_volume)
        self.app_volume = _sanitize_volume(app_volume, self.app_volume)
        self.volume = self.music_volume if self.is_music else self.app_volume

    def start(self, host: str = "::") -> Tuple[int, int]:
        """Binds UDP data and control ports and starts receiver and playback worker."""
        try:
            self.data_socket = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            self.data_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.data_socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            self.data_socket.bind((host, 0))

            self.control_socket = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            self.control_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.control_socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            self.control_socket.bind((host, 0))
        except Exception:
            self.data_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.data_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.data_socket.bind(("0.0.0.0", 0))

            self.control_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.control_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.control_socket.bind(("0.0.0.0", 0))

        self.data_port = self.data_socket.getsockname()[1]
        self.control_port = self.control_socket.getsockname()[1]
        self.running = True

        # Keep short Wi-Fi bursts in the kernel while decrypting (like DiPlay)
        try:
            self.data_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
        except Exception:
            pass

        # Start decoupled audio playback thread
        self._playback_thread = threading.Thread(
            target=self._run_playback,
            daemon=True,
            name="CarPlay-AudioPlayback",
        )
        self._playback_thread.start()

        # Start UDP data receiver thread
        self._recv_thread = threading.Thread(
            target=self._run_data,
            daemon=True,
            name="CarPlay-AudioReceiver",
        )
        self._recv_thread.start()

        # Drain RTCP control datagrams (sync/retransmit) so the socket never backs up
        self._control_thread = threading.Thread(
            target=self._run_control,
            daemon=True,
            name="CarPlay-AudioControl",
        )
        self._control_thread.start()

        # Watchdog: recycle the sound sink if the device stops consuming
        self._watchdog_thread = threading.Thread(
            target=self._run_sink_watchdog,
            daemon=True,
            name="CarPlay-AudioWatchdog",
        )
        self._watchdog_thread.start()

        return self.data_port, self.control_port

    def set_output_device(self, name: Optional[str]):
        """Requests an output switch to be applied by the playback thread.

        Closing the sink here would race with the playback thread's write().
        The stream itself keeps running (UDP/RTP state untouched); the next
        chunk closes the old sink and opens the selected device, so no SETUP
        or iPhone reconnect is needed.
        """
        name = name or SYSTEM_AUDIO_OUTPUT
        if name == self.output_device:
            # Selecting the current device also cancels a pending switch.
            self._sink_reload_requested = False
            return
        self.output_device = name
        self._sink_reload_requested = True
        print(f"[AudioReceiver] Salida de audio cambiada a: {name}")

    def _reload_sink_if_requested(self):
        """Applies a pending output change on the playback thread."""
        if not self._sink_reload_requested:
            return
        self._sink_reload_requested = False
        self._sink_strategy = 0
        self._sink_restart_count = 0
        self._sink_probe_due = 0.0
        self._audio_env_hint_shown = False
        self._close_sink()

    def _close_sink(self):
        """Closes the current audio output sink (thread-safe, idempotent)."""
        with self._sink_lock:
            if self._sound_stream:
                try:
                    self._sound_stream.stop()
                    self._sound_stream.close()
                except Exception:
                    pass
                self._sound_stream = None

            if self._aplay_proc:
                try:
                    self._aplay_proc.terminate()
                    self._aplay_proc.wait(timeout=0.5)
                except Exception:
                    pass
                self._aplay_proc = None

    def stop(self):
        self.running = False
        try:
            self._audio_queue.put_nowait(None)
        except Exception:
            pass

        self._close_sink()

        if self.data_socket:
            try:
                self.data_socket.close()
            except Exception:
                pass
        if self.control_socket:
            try:
                self.control_socket.close()
            except Exception:
                pass

    def _decrypt_packet(self, data: bytes) -> Optional[bytes]:
        if len(data) < self.RTP_HEADER_LEN + 16:
            return None

        # unpack_from avoids copying the 12-byte header on every packet.
        rtp_seq = struct.unpack_from(">H", data, 2)[0]
        header = data[: self.RTP_HEADER_LEN]

        # If a candidate already worked, try it first
        if self._working_candidate is not None:
            res = self._try_candidate(self._working_candidate, data, header, rtp_seq)
            if res is not None:
                return res

        # Probe candidates to find the matching RTP crypto layout
        for cand_idx in range(6):
            if cand_idx == self._working_candidate:
                continue
            res = self._try_candidate(cand_idx, data, header, rtp_seq)
            if res is not None:
                self._working_candidate = cand_idx
                print(f"[AudioReceiver] [✓] Autodetectado diseño RTP de audio: layout #{cand_idx}")
                return res

        return None

    def _try_candidate(self, cand: int, data: bytes, header: bytes, rtp_seq: int) -> Optional[bytes]:
        try:
            if cand == 0:
                # 8-byte trailing nonce, AAD = timestamp + SSRC
                if len(data) >= 12 + 16 + 8:
                    nonce_val = struct.unpack("<Q", data[-8:])[0]
                    return AirPlayCrypto.chacha_open(self.key, AirPlayCrypto.nonce64(nonce_val), data[12:-8], aad=header[4:12])
            elif cand == 1:
                # 8-byte trailing nonce, AAD = full 12-byte RTP header
                if len(data) >= 12 + 16 + 8:
                    nonce_val = struct.unpack("<Q", data[-8:])[0]
                    return AirPlayCrypto.chacha_open(self.key, AirPlayCrypto.nonce64(nonce_val), data[12:-8], aad=header[:12])
            elif cand == 2:
                # Incremental counter, AAD = full 12-byte RTP header
                return AirPlayCrypto.chacha_open(self.key, AirPlayCrypto.nonce64(self.packet_counter), data[12:], aad=header[:12])
            elif cand == 3:
                # Incremental counter, AAD = timestamp + SSRC
                return AirPlayCrypto.chacha_open(self.key, AirPlayCrypto.nonce64(self.packet_counter), data[12:], aad=header[4:12])
            elif cand == 4:
                # RTP sequence counter, AAD = full 12-byte RTP header
                return AirPlayCrypto.chacha_open(self.key, AirPlayCrypto.nonce64(rtp_seq), data[12:], aad=header[:12])
            elif cand == 5:
                # Incremental counter, AAD = empty
                return AirPlayCrypto.chacha_open(self.key, AirPlayCrypto.nonce64(self.packet_counter), data[12:], aad=b"")
        except Exception:
            pass
        return None

    def _aac_extradata(self) -> bytes:
        """Builds an AudioSpecificConfig for raw AAC-LC access units."""
        rates = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
        try:
            freq = rates.index(int(self.sample_rate))
        except ValueError:
            freq = 3  # 48 kHz
        channels = 2 if int(self.channels) >= 2 else 1
        # 5 bits audioObjectType=2 (AAC-LC), 4 bits sample-rate index,
        # 4 bits channel configuration, 3 bits GASpecificConfig.
        return bytes([(2 << 3) | (freq >> 1), ((freq & 1) << 7) | (channels << 3)])

    def _decode_compressed(self, payload: bytes) -> bytes:
        """Decodes one AAC-LC/Opus access unit to interleaved s16 PCM.

        PyAV hands AAC back as planar float32; writing that to a 16-bit sink
        without scaling turns every sample into zero (silence), while Opus
        bytes fed to the PCM path are heard as static. The resampler performs
        both the float/format conversion and the channel/rate conversion.
        """
        if av is None or np is None:
            return b""
        if not self._audio_decoder:
            try:
                decoder = av.CodecContext.create(self.codec, "r")
                if self.codec == "aac":
                    decoder.extradata = self._aac_extradata()
                decoder.open()
                layout = "mono" if int(self.channels) <= 1 else "stereo"
                self._audio_resampler = av.AudioResampler(
                    format="s16", layout=layout, rate=int(self.sample_rate)
                )
                self._audio_decoder = decoder
            except Exception as e:
                print(f"[AudioReceiver] No se pudo abrir el decodificador {self.codec.upper()} ({e})")
                return b""
        try:
            pcm = []
            for frame in self._audio_decoder.decode(av.Packet(payload)):
                for converted in self._audio_resampler.resample(frame):
                    arr = np.asarray(converted.to_ndarray()).reshape(-1)
                    pcm.append(arr.astype("<i2", copy=False).tobytes())
            return b"".join(pcm)
        except Exception:
            return b""

    def _convert_to_host_pcm(self, raw_payload: bytes) -> bytes:
        """
        Converts decrypted bytes into host 16-bit interleaved Little-Endian PCM.
        Handles RTP Big-Endian L16, AAC-LC and Opus frames.
        """
        if self.compressed:
            return self._decode_compressed(raw_payload)

        # Otherwise, payload is uncompressed L16 PCM.
        # RTP RFC 3551 specifies Big-Endian format; swap to host Little-Endian to avoid static.
        if np is not None:
            try:
                return np.frombuffer(raw_payload, dtype=">i2").astype("<i2").tobytes()
            except Exception:
                pass

        # Fast 16-bit byte swap without numpy: array.byteswap() is a single
        # C loop instead of two slice-copy passes. Odd trailing byte (should
        # not happen for L16) is preserved.
        try:
            tail = b""
            body = raw_payload
            if len(body) & 1:
                tail = body[-1:]
                body = body[:-1]
            arr = array.array("H", body)
            arr.byteswap()
            return arr.tobytes() + tail
        except Exception:
            return raw_payload

    @property
    def position_seconds(self) -> float:
        """Played-back position in seconds at this stream's own rate."""
        if self.sample_rate <= 0:
            return 0.0
        return self.played_frames / float(self.sample_rate)

    def feedback_entry(self, ntp_timestamp: int, timestamp_raw_ns: int) -> dict:
        """One /feedback stream entry, with sampleTime on the RTP clock.

        DiPlay #620/#644: iOS uses this position to pace a call, Siri prompt
        or navigation stream. It must be anchored to the first received RTP
        timestamp and advanced by the frames actually written to the sink,
        converted from the decode rate to the negotiated RTP clock rate.
        """
        entry = {
            "type": int(self.stream_type),
            "sampleRate": int(self.rtp_clock_rate),
        }
        if self.first_rtp_timestamp is None or self.sample_rate <= 0:
            return entry
        played_on_rtp_clock = int(round(
            self.played_frames * int(self.rtp_clock_rate) / float(self.sample_rate)
        ))
        # The phone asks for 80 ms of playout latency for speech; report the
        # position that is actually audible, not the frames already buffered.
        latency_on_rtp_clock = int(round(
            self.playout_latency_ms * int(self.rtp_clock_rate) / 1000.0
        ))
        played_on_rtp_clock = max(0, played_on_rtp_clock - latency_on_rtp_clock)
        entry["streamConnectionID"] = self.stream_connection_id
        entry["timestamp"] = int(ntp_timestamp)
        entry["timestampRawNs"] = int(timestamp_raw_ns)
        entry["sampleTime"] = (int(self.first_rtp_timestamp) + played_on_rtp_clock) & 0xFFFFFFFF
        return entry

    def _to_sink_channels(self, pcm_chunk: bytes) -> bytes:
        """Duplicates mono PCM so every sink opens as stereo.

        Some Windows/HDMI endpoints accept a mono stream but render it poorly,
        while the same endpoint plays the stereo music stream correctly.
        Keeping every sink at SINK_CHANNELS avoids that path and prevents voice
        streams from reconfiguring the shared endpoint.
        """
        if not pcm_chunk or self.sink_channels == self.channels:
            return pcm_chunk
        if self.channels != 1 or self.sink_channels != 2 or len(pcm_chunk) % 2:
            return pcm_chunk
        if np is not None:
            samples = np.frombuffer(pcm_chunk, dtype="<i2")
            return np.repeat(samples, 2).tobytes()
        samples = array.array("h")
        samples.frombytes(pcm_chunk)
        if sys.byteorder == "big":
            samples.byteswap()
        out = array.array("h")
        for sample in samples:
            out.append(sample)
            out.append(sample)
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()

    def _apply_volume(self, pcm_chunk: bytes) -> bytes:
        """Applies the category gain to one interleaved s16 chunk.

        100% returns the original buffer (no allocation or extra pass), so the
        default path has no regression. The gain is local to this receiver;
        music and app/voice streams remain separate sinks and can be adjusted
        independently while the iPhone is connected.
        """
        if not pcm_chunk or self.volume >= 100:
            return pcm_chunk
        if self.volume <= 0:
            return bytes(len(pcm_chunk))
        if len(pcm_chunk) % 2:
            return pcm_chunk
        gain = self.volume / 100.0
        if np is not None:
            samples = np.frombuffer(pcm_chunk, dtype="<i2")
            scaled = (samples.astype(np.float32) * gain).astype("<i2")
            return scaled.tobytes()
        samples = array.array("h")
        samples.frombytes(pcm_chunk)
        if sys.byteorder == "big":
            samples.byteswap()
        out = array.array("h")
        for sample in samples:
            out.append(int(sample * gain))
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()

    def _register_sink_write_success(self, frames_written: int = 0):
        """Resets restart pacing after a successful write (transient fault healed)."""
        self._sink_restart_count = 0
        self._sink_probe_due = 0.0
        if frames_written > 0:
            self.played_frames += frames_written

    def _register_sink_write_failure(self):
        """Paces sink reopen attempts and escalates across fallback strategies.

        The first failures recycle quickly (a genuinely dead device recovers
        within a few chunks); after MAX_FAST_RESTARTS persistent failures we
        advance to the next fallback strategy, and while stuck on the last one
        we probe slowly so the receiver keeps draining packets without spinning
        open/write/fail cycles forever.
        """
        self._sink_restart_count += 1
        at_last = self._sink_strategy >= len(self.SINK_STRATEGIES) - 1
        if not at_last and self._sink_restart_count >= self.MAX_FAST_RESTARTS:
            self._advance_sink_strategy()
            return
        if at_last and self._sink_restart_count == self.MAX_FAST_RESTARTS + 1:
            print(
                "[AudioReceiver] La salida de audio sigue fallando; "
                f"reintentando cada {int(self.SLOW_PROBE_SECONDS)}s..."
            )
        delay = self.RESTART_BACKOFF_SECONDS
        if self._sink_restart_count > self.MAX_FAST_RESTARTS:
            delay = self.SLOW_PROBE_SECONDS
        self._sink_probe_due = time.time() + delay

    def _advance_sink_strategy(self):
        """Moves to the next audio output fallback and resets its retry budget."""
        self._sink_strategy = min(self._sink_strategy + 1, len(self.SINK_STRATEGIES) - 1)
        self._sink_restart_count = 0
        self._sink_probe_due = 0.0
        kind = self.SINK_STRATEGIES[self._sink_strategy]
        print(f"[AudioReceiver] Cambiando salida de audio a modo '{kind}'...")

    def _desktop_user_uid(self) -> Optional[int]:
        """Desktop session uid to demote the audio fallback to, if discoverable."""
        sudo_uid = os.environ.get("SUDO_UID")
        if sudo_uid and sudo_uid.isdigit() and sudo_uid != "0":
            return int(sudo_uid)
        runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
        if runtime.startswith("/run/user/"):
            tail = runtime.rstrip("/").rsplit("/", 1)[-1]
            if tail.isdigit() and tail != "0":
                return int(tail)
        # Running as root without sudo env (su / systemd): pick the active
        # desktop session instead of giving up. /run/user/<uid> exists per
        # logged-in user; the lowest non-zero uid is the desktop owner.
        try:
            candidates = []
            for entry in os.listdir("/run/user"):
                if entry.isdigit() and entry != "0":
                    candidates.append(int(entry))
            if candidates:
                return min(candidates)
        except Exception:
            pass
        return None

    def _spawn_desktop_user_aplay(self, uid: int):
        """Spawns aplay running as the desktop user so PulseAudio accepts it.

        Root cannot authenticate against the user's PulseAudio native socket,
        but a child dropped to that uid inherits the user's cookie
        (~/.config/pulse) and runtime dir, restoring the exact route the
        desktop session already uses for sound.
        """
        identity = _user_identity(uid)
        if identity is None:
            raise RuntimeError(f"no se pudo resolver el usuario con uid {uid}")
        username, gid, home = identity
        print(f"[AudioReceiver] Intentando aplay como usuario '{username}' (uid {uid})...", flush=True)
        import subprocess
        env = dict(os.environ)
        env.update(
            XDG_RUNTIME_DIR=f"/run/user/{uid}", HOME=home or env.get("HOME", ""),
            USER=username, LOGNAME=username,
        )
        # Propagate the desktop audio session into the demoted child: after
        # setuid the process loses root's (wrong) session env, so point it at
        # the desktop user's Pulse/PipeWire sockets explicitly.
        for key, value, path in (
            ("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus", f"/run/user/{uid}/bus"),
            ("PULSE_SERVER", f"unix:/run/user/{uid}/pulse/native", f"/run/user/{uid}/pulse/native"),
        ):
            if os.path.exists(path):
                env.setdefault(key, value)
        for stale in ("PIPEWIRE_REMOTE", "PIPEWIRE_RUNTIME_DIR"):
            env.pop(stale, None)
        print(f"[AudioReceiver] Sesión audio: XDG_RUNTIME_DIR={env.get('XDG_RUNTIME_DIR')} PULSE_SERVER={env.get('PULSE_SERVER', '(default)')} DBUS={env.get('DBUS_SESSION_BUS_ADDRESS', '(none)')}", flush=True)
        aplay_args = [
            "aplay", "-r", str(self.sample_rate), "-f", "S16_LE",
            "-c", str(self.sink_channels), "-B", "160000", "-F", "40000", "-q",
        ]
        # Fork-safe demotion: preexec_fn (fork + Python in a threaded
        # process) is a known deadlock risk and likely why the spawn never
        # returned. Prefer runuser/sudo which demote without running our
        # code between fork() and exec().
        import shutil as _shutil
        _runuser = _shutil.which("runuser")
        _sudo = _shutil.which("sudo")
        popen_kwargs = dict(stdin=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env=env)
        try:
            if os.name == "posix" and _runuser:
                print(f"[AudioReceiver] Lanzando aplay vía runuser -u {username}...", flush=True)
                proc = subprocess.Popen([_runuser, "-u", username, "--"] + aplay_args, **popen_kwargs)
            elif os.name == "posix" and _sudo:
                print(f"[AudioReceiver] Lanzando aplay vía sudo -u {username}...", flush=True)
                proc = subprocess.Popen([_sudo, "-n", "-u", username] + aplay_args, **popen_kwargs)
            else:
                if os.name == "posix":
                    # Last resort only: preexec_fn does not exist on Windows
                    # and can deadlock fork() in threaded processes.
                    popen_kwargs["preexec_fn"] = _demote_preexec(uid, gid)
                print("[AudioReceiver] Lanzando aplay directo (sin runuser/sudo)...", flush=True)
                proc = subprocess.Popen(aplay_args, **popen_kwargs)
        except Exception as _e:
            print(f"[AudioReceiver] No se pudo lanzar aplay ({_e})", flush=True)
            raise
        # Fail fast: if aplay exits immediately (bad device, no session),
        # report stderr instead of pretending the sink is live (which left
        # pos stuck at 0.00s forever with packets counted as "played").
        _poll = getattr(proc, "poll", None)
        if callable(_poll):
            try:
                time.sleep(0.25)
                rc = _poll()
                if rc is not None:
                    try:
                        _, err = proc.communicate(timeout=0.5)
                    except Exception:
                        err = b""
                    msg = (err or b"").decode("utf-8", "replace").strip()[-500:]
                    raise RuntimeError(f"aplay salió con código {rc}" + (f": {msg}" if msg else ""))
                # Make stdin non-blocking so a wedged aplay can never park the
                # playback thread inside write() forever (watchdog recycles it).
                try:
                    _fileno = getattr(proc.stdin, "fileno", None)
                    if callable(_fileno):
                        os.set_blocking(_fileno(), False)
                except Exception:
                    pass
            except RuntimeError:
                try:
                    _kill = getattr(proc, "kill", None)
                    if callable(_kill):
                        _kill()
                except Exception:
                    pass
                raise
            except Exception:
                pass
        self._aplay_proc = proc
        print(
            f"[AudioReceiver] Salida de audio iniciada con aplay como "
            f"usuario '{username}' (uid {uid})"
        )

    def _init_playback_sink(self):
        """Lazily starts audio output, walking the fallback strategies."""
        with self._sink_lock:
            if self._sound_stream or self._aplay_proc:
                return
            if time.time() < self._sink_probe_due:
                return  # restart pacing: wait before probing the device again

            while True:
                kind = self.SINK_STRATEGIES[self._sink_strategy]
                if self._try_init_strategy(kind):
                    return
                if self._sink_strategy >= len(self.SINK_STRATEGIES) - 1:
                    # Every strategy exhausted: probe again later instead of
                    # hammering the audio stack on every chunk.
                    self._sink_probe_due = time.time() + self.SLOW_PROBE_SECONDS
                    return
                self._advance_sink_strategy()

    def _try_init_strategy(self, kind: str) -> bool:
        """Attempts one sink strategy; True when a live sink was created."""
        if kind == "sounddevice":
            if not sd:
                return False
            if not self._audio_env_hint_shown:
                hint = _desktop_pulse_uid_mismatch()
                if hint:
                    # Root vs desktop PulseAudio: opening would "succeed" but
                    # every write would fail. Diagnose once (ASCII fallback
                    # keeps the hint visible on non-UTF-8 consoles) and fall
                    # through to strategies that can reach the user's audio.
                    self._audio_env_hint_shown = True
                    try:
                        print(hint)
                    except UnicodeEncodeError:
                        print(hint.encode("ascii", "replace").decode("ascii"))
                    return False
            try:
                # RawOutputStream accepts the interleaved s16 buffer as-is;
                # OutputStream would reinterpret a flat bytes object as
                # mono uint8 and reject it with "number of channels must match".
                device = resolve_output_device(self.output_device)
                if device is not None:
                    try:
                        sd.check_output_settings(
                            device=device,
                            samplerate=self.sample_rate,
                            channels=self.sink_channels,
                            dtype="int16",
                        )
                    except Exception as err:
                        print(
                            f"[AudioReceiver] La salida '{self.output_device}' no admite "
                            f"{self.sample_rate}Hz x{self.sink_channels} ({err}); usando la del sistema."
                        )
                        device = None
                stream_cls = getattr(sd, "RawOutputStream", None) or sd.OutputStream
                stream = stream_cls(
                    samplerate=self.sample_rate,
                    channels=self.sink_channels,
                    dtype="int16",
                    blocksize=1024,
                    device=device,
                )
                stream.start()
                # Assign only after start() succeeded: a half-open stream would
                # otherwise short-circuit every future init attempt.
                self._sound_stream = stream
                self._sink_probe_due = 0.0
                try:
                    output = sd.query_devices(device, kind="output")
                    output_name = output["name"]
                    output_api = sd.query_hostapis(output["hostapi"])["name"]
                except Exception:
                    output_name = self.output_device
                    output_api = "API desconocida"
                print(
                    f"[AudioReceiver] Salida de audio iniciada con sounddevice "
                    f"({self.sample_rate}Hz x{self.sink_channels}, {output_api}, "
                    f"dispositivo: {output_name})"
                )
                return True
            except Exception as e:
                print(f"[AudioReceiver] sounddevice aviso ({e}), probando fallback ALSA aplay...")
                return False

        if kind == "aplay":
            if self._audio_env_hint_shown:
                # Root cannot reach the user's PulseAudio natively; aplay would
                # die on the same refusal. Go straight to the demoted fallback.
                return False
            try:
                import subprocess
                self._aplay_proc = subprocess.Popen(
                    # 160ms max buffer / 40ms periods: absorbs CPU spikes without
                    # noticeable latency (prevents mid-stream ALSA underruns)
                    [
                        "aplay", "-r", str(self.sample_rate), "-f", "S16_LE",
                        "-c", str(self.sink_channels), "-B", "160000", "-F", "40000", "-q",
                    ],
                    stdin=subprocess.PIPE,
                    bufsize=0,
                )
                self._sink_probe_due = 0.0
                print(f"[AudioReceiver] Salida de audio iniciada con ALSA aplay ({self.sample_rate}Hz x{self.sink_channels})")
                return True
            except Exception as e:
                print(f"[AudioReceiver] aplay no disponible ({e})...")
                return False

        if kind == "aplay_desktop_user":
            uid = self._desktop_user_uid()
            if uid is None:
                print("[AudioReceiver] Fallback como usuario de escritorio no disponible (sin SUDO_UID/XDG_RUNTIME_DIR).")
                return False
            try:
                self._spawn_desktop_user_aplay(uid)
                self._sink_probe_due = 0.0
                return True
            except Exception as e:
                print(f"[AudioReceiver] aplay como uid {uid} fallo: {e}")
                return False

        return False

    def _pcm_frame_count(self, pcm_chunk: bytes, channels: Optional[int] = None) -> int:
        """Host PCM frames in a chunk (16-bit samples x channels)."""
        ch = max(1, int(channels if channels is not None else self.channels))
        return len(pcm_chunk) // (ch * 2)

    def _run_playback(self):
        """Decoupled playback thread to prevent blocking UDP network reception."""
        while self.running:
            try:
                pcm_chunk = self._audio_queue.get(timeout=0.1)
                if pcm_chunk is None:
                    break
                # Undecodable AAC frames and partial frames cannot be written
                # to a fixed-channel PortAudio stream.
                if not pcm_chunk or len(pcm_chunk) % (max(1, self.sink_channels) * 2):
                    continue

                self._reload_sink_if_requested()
                self._init_playback_sink()

                ok = False
                frames = self._pcm_frame_count(pcm_chunk, self.sink_channels)
                if self._sound_stream:
                    try:
                        self._last_write_ts = time.time()
                        self._sound_stream.write(pcm_chunk)
                        ok = True
                        self._register_sink_write_success(frames)
                    except Exception as e:
                        # Device died (unplug/suspend): recycle the sink so the
                        # next chunk re-initializes playback instead of silence.
                        # Restarts are paced so a persistent failure (e.g. root
                        # process vs. desktop PulseAudio) cannot hot-loop forever.
                        print(f"[AudioReceiver] Error escribiendo audio ({e}); reiniciando salida...")
                        self._close_sink()
                        self._register_sink_write_failure()
                elif self._aplay_proc and self._aplay_proc.stdin:
                    try:
                        _ppoll = getattr(self._aplay_proc, "poll", None)
                        if callable(_ppoll) and _ppoll() is not None:
                            raise BrokenPipeError("aplay terminó")
                        self._last_write_ts = time.time()
                        try:
                            self._aplay_proc.stdin.write(pcm_chunk)
                        except (BlockingIOError, InterruptedError):
                            # Non-blocking pipe full: aplay is not consuming.
                            # Drop this chunk (UDP-style) so the queue keeps
                            # flowing; the watchdog recycles a truly wedged sink.
                            try:
                                self._aplay_proc.stdin.flush()
                            except Exception:
                                pass
                            ok = True
                            self._last_write_ts = time.time()
                            continue
                        ok = True
                        self._register_sink_write_success(frames)
                    except (BrokenPipeError, ValueError, OSError) as e:
                        print(f"[AudioReceiver] Error escribiendo en aplay ({e}); reiniciando salida...")
                        self._close_sink()
                        self._register_sink_write_failure()
                    except Exception:
                        print("[AudioReceiver] Error escribiendo en aplay; reiniciando salida...")
                        self._close_sink()
                        self._register_sink_write_failure()
                if not ok:
                    self._last_write_ts = time.time()
                    # Packets arrive but nothing reaches the speakers (typical:
                    # root process vs desktop PulseAudio, so pos stays 0.00s and
                    # the iPhone sees no playback progress in /feedback). Warn
                    # periodically instead of counting silently forever.
                    if self.packet_counter and self.packet_counter % 500 == 0 and self.played_frames == 0:
                        print(
                            "[AudioReceiver] [!] Se reciben paquetes pero no se reproduce nada "
                            f"(estrategia '{self.SINK_STRATEGIES[self._sink_strategy]}'). "
                            "Si corres como root, relanza sin sudo: python main.py"
                        )
            except queue.Empty:
                continue
            except Exception:
                if not self.running:
                    break

    def _run_control(self):
        """Drains RTCP control datagrams (sync/retransmit markers)."""
        buf = bytearray(2048)
        while self.running:
            try:
                self.control_socket.recvfrom_into(buf)
            except Exception:
                if not self.running:
                    break

    def _run_sink_watchdog(self):
        """Recycles the audio sink if playback stalls while data is queued."""
        while self.running:
            time.sleep(2.0)
            if not self.running:
                break
            try:
                if not self._audio_queue.empty() and time.time() - self._last_write_ts > 5.0:
                    print("[AudioReceiver] Salida de audio bloqueada; reciclando dispositivo...")
                    self._close_sink()
                    self._last_write_ts = time.time()
            except Exception:
                pass

    def _run_data(self):
        first_logged = False
        while self.running:
            try:
                data, _ = self.data_socket.recvfrom(4096)
                if not data:
                    continue

                self.last_packet_time = time.time()
                plaintext = self._decrypt_packet(data)
                self.packet_counter += 1

                if plaintext:
                    if self.first_rtp_timestamp is None and len(data) >= 8:
                        # RTP timestamp lives at bytes 4..8; keep the first
                        # successfully decrypted packet as the feedback anchor.
                        self.first_rtp_timestamp = struct.unpack_from(">I", data, 4)[0]
                    if self.packet_counter <= 3:
                        print(
                            f"[AudioReceiver] payload #{self.packet_counter} "
                            f"{len(plaintext)}B {self.codec} head={plaintext[:12].hex()}"
                        )
                    pcm_out = self._convert_to_host_pcm(plaintext)
                    self.received_frames += self._pcm_frame_count(pcm_out)
                    # Scale before duplicating mono: the gain pass then handles
                    # half as many samples for voice streams.
                    sink_pcm = self._to_sink_channels(self._apply_volume(pcm_out))
                    if pcm_out and not first_logged:
                        first_logged = True
                        print(
                            f"[AudioReceiver] ¡Primer paquete reproducido "
                            f"({len(plaintext)}B {self.codec} -> {len(pcm_out)}B PCM "
                            f"@ {self.sample_rate}Hz x{self.channels})!"
                        )
                    elif pcm_out and self.packet_counter % 500 == 0:
                        print(f"[AudioReceiver] Reproduciendo audio: {self.packet_counter} paquetes | pos {self.position_seconds:.2f}s @ {self.sample_rate}Hz")

                    # Push to playback queue without blocking UDP thread
                    try:
                        self._audio_queue.put_nowait(sink_pcm)
                    except queue.Full:
                        try:
                            self._audio_queue.get_nowait()
                            self._audio_queue.put_nowait(sink_pcm)
                        except Exception:
                            pass
            except Exception:
                if not self.running:
                    break
