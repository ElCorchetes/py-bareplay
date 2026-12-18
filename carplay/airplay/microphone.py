"""CarPlay microphone uplink (head unit -> iPhone).

The head unit captures the cabin microphone and sends it to the iPhone on the
port the phone announces in SETUP. This is the reverse direction of the media
audio receivers: the payload is L16 big-endian PCM (or Opus when the phone
negotiated it), sealed with ChaCha20-Poly1305 in the CarPlay RTP layout.

Wire format (matching DiPlay's MicrophonePacketizer):

    | 12-byte clear RTP header | sealed payload + 16-byte tag | 8-byte LE nonce |

The nonce is ``00000000 || uint64_le(counter)`` and the RTP timestamp plus SSRC
are authenticated as AAD. The trailing nonce lets the phone decrypt without
keeping per-stream state.

Device discovery is host-API aware so the settings list is useful on both
platforms: WASAPI on Windows (MME truncates names and resamples), PipeWire or
PulseAudio on Linux, with a fallback to any PortAudio host API when the
preferred one has no inputs.
"""

import array
import socket
import struct
import threading
import time
from functools import lru_cache
from typing import Callable, List, Optional

from carplay.airplay.audio_receiver import AudioReceiver
from carplay.crypto.airplay_crypto import AirPlayCrypto
from carplay.utils.platform import (
    IS_LINUX,
    IS_WINDOWS,
    is_alsa_internal_device,
    suppress_alsa_errors,
    suppress_c_stderr,
)

try:
    import sounddevice as sd
except ImportError:
    sd = None

try:
    import numpy as np
except ImportError:
    np = None

try:
    import av
except ImportError:
    av = None


SYSTEM_INPUT = "system"

RTP_HEADER_LEN = 12
TAG_LEN = 16
NONCE_LEN = 8

VOICE_FRAME_MILLIS = 20
OPUS_CAPTURE_RATE = 48000
OPUS_FRAME_SAMPLES = 960  # 20 ms at 48 kHz

VOICE_AUDIO_TYPES = frozenset(
    {
        "telephony",
        "speechrecognition",
        "speech",
        "siri",
        "navigation",
        "alert",
        "call",
        "voice",
    }
)
# Types that may carry microphone input only when the phone explicitly asks
# for it (app voice notes, WhatsApp/Telegram recordings, ...).
OPTIONAL_INPUT_AUDIO_TYPES = frozenset({"default", "compatibility"})
ALL_INPUT_AUDIO_TYPES = VOICE_AUDIO_TYPES | OPTIONAL_INPUT_AUDIO_TYPES

# Names PortAudio uses for pseudo devices that are not real endpoints. They are
# hidden when a better host API (WASAPI/PipeWire/PulseAudio) lists real inputs.
_PSEUDO_INPUT_NAMES = frozenset(
    {
        "default",
        "sysdefault",
        "pulse",
        "pipewire",
        "dmix",
        "plug",
        "front",
        "surround40",
        "surround51",
    }
)
_UNUSABLE_INPUT_NAMES = frozenset(
    {
        "input ()",
        "entrada ()",
        "microsoft sound mapper - input",
        "controlador primario de sonido",
        "controlador primario de captura de sonido",
        "primary sound capture driver",
    }
)


def _normalized_device_name(name: str) -> str:
    return " ".join(str(name or "").replace(" )", ")").split()).casefold()


def _host_api_tier(api_name: str) -> int:
    """Ranks host APIs for capture: lower is better.

    WASAPI (Windows), PipeWire and CoreAudio expose native full-rate capture.
    PulseAudio and WDM-KS are good alternatives; ALSA/DirectSound are honest
    fallbacks; MME is last because it truncates names and resamples.
    """
    folded = str(api_name or "").casefold()
    if "wasapi" in folded or "pipewire" in folded or "core audio" in folded:
        return 0
    if "pulse" in folded or "wdm-ks" in folded or "asio" in folded or "jack" in folded:
        return 1
    if "alsa" in folded or "directsound" in folded:
        return 2
    return 3


def _input_settings_supported(index: int, device: dict) -> bool:
    """True when the device accepts 16-bit mono capture at a usable rate."""
    if sd is None:
        return False
    try:
        if int(device.get("max_input_channels") or 0) < 1:
            return False
    except (TypeError, ValueError):
        return False
    rates = []
    try:
        rates.append(int(device.get("default_samplerate") or 0))
    except (TypeError, ValueError):
        pass
    for r in (48000, 16000):
        if r not in rates:
            rates.append(r)
    seen = set()
    for rate in rates:
        if rate <= 0 or rate in seen:
            continue
        seen.add(rate)
        try:
            with suppress_c_stderr():
                sd.check_input_settings(
                    device=index, samplerate=rate, channels=1, dtype="int16"
                )
            return True
        except Exception:
            continue
    return False


_INPUT_DEVICES_CACHE = None
_INPUT_DEVICES_CACHE_TIME = 0.0
_INPUT_DEVICES_SD_ID = None


def list_input_devices(force_refresh: bool = False) -> List[str]:
    """Names of capture devices that can feed the CarPlay microphone."""
    global _INPUT_DEVICES_CACHE, _INPUT_DEVICES_CACHE_TIME, _INPUT_DEVICES_SD_ID
    if sd is None:
        return []
    now = time.monotonic()
    import types
    if (
        not force_refresh
        and isinstance(sd, types.ModuleType)
        and _INPUT_DEVICES_CACHE is not None
        and (now - _INPUT_DEVICES_CACHE_TIME < 15.0)
    ):
        return list(_INPUT_DEVICES_CACHE)
    suppress_alsa_errors()
    try:
        devices = list(sd.query_devices())
        hostapis = list(sd.query_hostapis())
    except Exception:
        return []

    def api_name(device: dict) -> str:
        try:
            return str(hostapis[int(device.get("hostapi") or 0)].get("name") or "")
        except (IndexError, TypeError, ValueError):
            return ""

    entries = []
    for index, device in enumerate(devices):
        try:
            if int(device.get("max_input_channels") or 0) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        name = " ".join(str(device.get("name") or "").split()).replace(" )", ")")
        folded = name.casefold()
        if not name or folded in _UNUSABLE_INPUT_NAMES:
            continue
        if name.rstrip().endswith("()") or folded.startswith("midi ("):
            continue
        if is_alsa_internal_device(name):
            continue
        api = api_name(device)
        entries.append((name, _host_api_tier(api), index, api))

    # Prefer the native capture API so the list has one entry per endpoint:
    # WASAPI on Windows, PipeWire/PulseAudio on Linux. If it exposes no inputs,
    # fall back to whatever PortAudio offers (MME/DirectSound/ALSA...).
    if IS_WINDOWS:
        native = [entry for entry in entries if "wasapi" in entry[3].casefold()]
    elif IS_LINUX:
        native = [
            entry
            for entry in entries
            if "pipewire" in entry[3].casefold() or "pulse" in entry[3].casefold()
        ]
    else:
        native = []
    if native:
        entries = native

    # Validate the endpoints that will actually be listed (opening the device
    # is the only reliable way to know a virtual/legacy endpoint works).
    entries = [
        entry
        for entry in entries
        if _input_settings_supported(entry[2], devices[entry[2]])
    ]

    # The same endpoint may still appear more than once. Keep the best-ranked
    # copy by normalized name.
    best = {}
    for name, tier, index, api in entries:
        normalized = _normalized_device_name(name)
        current = best.get(normalized)
        if current is None or (tier, index) < (current[1], current[2]):
            best[normalized] = (name, tier, index, api)
    candidates = list(best.values())

    # Drop the truncated MME duplicate when the full name exists.
    folded_names = {_normalized_device_name(name) for name, _, _, _ in candidates}
    unique = []
    for name, tier, index, api in candidates:
        normalized = _normalized_device_name(name)
        if any(
            other != normalized
            and other.startswith(normalized)
            and len(other) > len(normalized)
            for other in folded_names
        ):
            continue
        unique.append((name, tier, index, api))

    # "default"/"sysdefault"/"pulse" only duplicate the system default when a
    # real endpoint exists; keep them only if nothing else is available.
    real = [
        entry
        for entry in unique
        if _normalized_device_name(entry[0]) not in _PSEUDO_INPUT_NAMES
    ]
    if real:
        unique = real

    names = []
    seen = set()
    for name, _, _, _ in sorted(
        unique, key=lambda entry: (entry[0].casefold(), entry[1])
    ):
        normalized = _normalized_device_name(name)
        if normalized in seen:
            continue
        seen.add(normalized)
        names.append(name)
    _INPUT_DEVICES_CACHE = names
    _INPUT_DEVICES_CACHE_TIME = now
    return list(names)


def resolve_input_device(name: Optional[str]) -> Optional[int]:
    """Maps a saved input-device name to its PortAudio index.

    With ``None``/``"system"`` PortAudio's default input is used. A saved name
    that no longer exists also falls back to the default, so unplugging a USB
    microphone never makes Siri/calls fail permanently.
    """
    if not name or name == SYSTEM_INPUT or sd is None:
        return None
    try:
        target = _normalized_device_name(name)
        hostapis = list(sd.query_hostapis())
        best = None
        for index, device in enumerate(sd.query_devices()):
            try:
                if int(device.get("max_input_channels") or 0) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            if _normalized_device_name(device.get("name")) != target:
                continue
            try:
                api = str(hostapis[int(device.get("hostapi") or 0)].get("name") or "")
            except (IndexError, TypeError, ValueError):
                api = ""
            candidate = (_host_api_tier(api), index)
            if best is None or candidate < best:
                best = candidate
        return best[1] if best else None
    except Exception:
        return None


def opus_clock_rate(format_bits: int) -> int:
    """The RTP clock the iPhone negotiated for an Opus microphone stream."""
    bits = int(format_bits or 0)
    if bits & 0x40000000:
        return 48000
    if bits & 0x20000000:
        return 24000
    if bits & 0x10000000:
        return 16000
    return OPUS_CAPTURE_RATE


@lru_cache(maxsize=1)
def opus_encoding_available() -> bool:
    """True when PyAV can encode 20 ms mono Opus frames."""
    if av is None or np is None:
        return False
    try:
        encoder = av.CodecContext.create("libopus", "w")
        encoder.sample_rate = OPUS_CAPTURE_RATE
        encoder.layout = "mono"
        encoder.format = "s16"
        encoder.open()
        return True
    except Exception:
        return False


class InputFormat:
    """Capture and wire parameters negotiated for one microphone stream."""

    __slots__ = ("codec", "sample_rate", "channels", "rtp_clock_rate", "frame_ms")

    def __init__(
        self,
        codec: str,
        sample_rate: int,
        channels: int,
        rtp_clock_rate: int,
        frame_ms: int = VOICE_FRAME_MILLIS,
    ):
        self.codec = codec
        self.sample_rate = max(1, int(sample_rate))
        self.channels = max(1, min(2, int(channels)))
        self.rtp_clock_rate = max(1, int(rtp_clock_rate))
        self.frame_ms = max(5, min(60, int(frame_ms)))

    @property
    def frame_samples(self) -> int:
        return max(1, self.sample_rate * self.frame_ms // 1000)

    @property
    def frame_bytes(self) -> int:
        return self.frame_samples * self.channels * 2

    @property
    def rtp_samples_per_packet(self) -> int:
        if self.codec == "opus":
            return max(1, self.rtp_clock_rate * self.frame_ms // 1000)
        return self.frame_samples


def input_format_for(
    audio_format: int, audio_type: Optional[str] = None
) -> Optional[InputFormat]:
    """Resolves the format the iPhone chose for the microphone uplink.

    Mirrors DiPlay's ``AudioStreamCodec.fromFormatBits`` for inputs: Opus keeps
    a 48 kHz mono capture (the clock comes from the format bits), L16 uses the
    negotiated rate/channels, and AAC-LC is not advertised for input because we
    have no AAC encoder. Unknown bits fall back to 16 kHz mono for voice.
    """
    bits = int(audio_format or 0)
    if bits & 0x70000000:
        return InputFormat(
            "opus", OPUS_CAPTURE_RATE, 1, opus_clock_rate(bits), VOICE_FRAME_MILLIS
        )
    if bits & 0x800000:
        return None
    pcm = AudioReceiver.PCM_FORMATS.get(bits)
    if pcm:
        rate, channels = pcm
        return InputFormat("pcm", rate, channels, rate, VOICE_FRAME_MILLIS)
    voice = (audio_type or "").strip().lower() in ALL_INPUT_AUDIO_TYPES
    rate = 16000 if voice else 48000
    return InputFormat("pcm", rate, 1, rate, VOICE_FRAME_MILLIS)


def wants_microphone(audio_type: Optional[str], stream: dict) -> bool:
    """Whether the phone asked this SETUP stream to carry microphone audio.

    Calls and Siri always record. App streams (``default``/``compatibility``)
    also carry guidance prompts, so they only record when the phone sends the
    explicit ``input`` flag or the uplink ``dataPort`` for a recording stream.
    """
    kind = (audio_type or "default").strip().lower()
    if kind in VOICE_AUDIO_TYPES:
        return True
    if kind not in OPTIONAL_INPUT_AUDIO_TYPES:
        return False
    value = stream.get("input")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) != 0
    try:
        port = int(stream.get("dataPort") or 0)
    except (TypeError, ValueError):
        return False
    return 1 <= port <= 65535


class MicrophoneCounters:
    """Mutable RTP/ChaCha counters for one uplink."""

    __slots__ = ("sequence", "timestamp", "nonce")

    def __init__(self, sequence: int = 0, timestamp: int = 0, nonce: int = 0):
        self.sequence = sequence
        self.timestamp = timestamp
        self.nonce = nonce


def to_wire_pcm(pcm_little_endian: bytes) -> bytes:
    """Captured PCM is little-endian; CarPlay's microphone payload is big-endian."""
    if np is not None:
        try:
            return np.frombuffer(pcm_little_endian, dtype="<i2").astype(">i2").tobytes()
        except Exception:
            pass
    body = pcm_little_endian[: len(pcm_little_endian) & ~1]
    try:
        samples = array.array("H", body)
        samples.byteswap()
        return samples.tobytes()
    except Exception:
        return pcm_little_endian


def seal_packet(
    key: bytes,
    payload_type: int,
    counters: MicrophoneCounters,
    body: bytes,
    samples: int,
    ssrc: int = 0,
) -> bytes:
    """Seals one microphone frame in the wired CarPlay RTP layout."""
    header = bytearray(RTP_HEADER_LEN)
    header[0] = 0x80
    header[1] = int(payload_type) & 0x7F
    struct.pack_into(">H", header, 2, counters.sequence & 0xFFFF)
    struct.pack_into(">I", header, 4, counters.timestamp & 0xFFFFFFFF)
    struct.pack_into(">I", header, 8, int(ssrc) & 0xFFFFFFFF)

    nonce = b"\x00\x00\x00\x00" + struct.pack("<Q", counters.nonce & 0xFFFFFFFFFFFFFFFF)
    sealed = AirPlayCrypto.chacha_seal(
        key, nonce, body, aad=bytes(header[4:RTP_HEADER_LEN])
    )
    packet = bytes(header) + sealed + struct.pack(
        "<Q", counters.nonce & 0xFFFFFFFFFFFFFFFF
    )

    counters.sequence = (counters.sequence + 1) & 0xFFFF
    counters.timestamp = (counters.timestamp + int(samples)) & 0xFFFFFFFF
    counters.nonce = (counters.nonce + 1) & 0xFFFFFFFFFFFFFFFF
    return packet


class _OpusEncoder:
    """Encodes exactly one 20 ms frame per call (48 kHz mono s16)."""

    def __init__(self, bitrate: int):
        if av is None:
            raise RuntimeError("PyAV no está instalado")
        self._ctx = av.CodecContext.create("libopus", "w")
        self._ctx.sample_rate = OPUS_CAPTURE_RATE
        self._ctx.layout = "mono"
        self._ctx.format = "s16"
        self._ctx.bit_rate = int(bitrate)
        self._ctx.open()

    def encode(self, pcm_le: bytes, samples: int) -> List[bytes]:
        frame = av.AudioFrame(format="s16", layout="mono", samples=int(samples))
        frame.sample_rate = OPUS_CAPTURE_RATE
        payload = pcm_le[: int(samples) * 2].ljust(int(samples) * 2, b"\x00")
        frame.planes[0].update(payload)
        return [bytes(packet) for packet in self._ctx.encode(frame)]


class MicrophoneSender:
    """Captures one host microphone and streams it to the iPhone.

    Capture runs on a daemon thread; ``start()`` opens the device (and reports
    failures synchronously) and ``stop()`` aborts it without blocking teardown.
    """

    def __init__(
        self,
        key: bytes,
        host: str,
        port: int,
        fmt: InputFormat,
        payload_type: int = 100,
        input_device: Optional[str] = SYSTEM_INPUT,
        scope_id: int = 0,
        on_status: Optional[Callable[[str], None]] = None,
    ):
        self.key = bytes(key)
        self.host = str(host or "").split("%")[0]
        self.port = int(port)
        self.fmt = fmt
        self.payload_type = int(payload_type)
        # Kept for RtspServer stream teardown matching.
        self.stream_type = self.payload_type
        self.input_device = input_device or SYSTEM_INPUT
        self.scope_id = int(scope_id or 0)
        self.on_status = on_status

        self._socket: Optional[socket.socket] = None
        self._stream = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._capture_rate = fmt.sample_rate
        self._capture_channels = fmt.channels
        self._capture_blocksize = fmt.frame_samples
        self._resample_needed = False
        self._pending = bytearray()
        self._counters = MicrophoneCounters()
        self._packets = 0
        self._opus: Optional[_OpusEncoder] = None
        self._dest: tuple = ()
        self._last_error = ""

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        if self._running:
            return True
        if sd is None:
            self._log("sounddevice no está instalado; micrófono deshabilitado.")
            return False
        if self.fmt.codec == "opus" and not opus_encoding_available():
            self._log(
                "El iPhone negoció Opus pero PyAV no puede codificarlo; "
                "micrófono deshabilitado."
            )
            return False

        try:
            stream, rate, channels = self._open_input_stream()
        except Exception as exc:
            self._log(f"No se pudo abrir la entrada de micrófono: {exc}")
            return False

        try:
            self._socket = self._open_socket()
        except Exception as exc:
            self._close_stream(stream)
            self._log(f"No se pudo abrir el socket de micrófono: {exc}")
            return False

        try:
            if self.fmt.codec == "opus":
                self._opus = _OpusEncoder(
                    96000
                    if self.fmt.rtp_clock_rate >= 48000
                    else 64000
                    if self.fmt.rtp_clock_rate >= 24000
                    else 48000
                )
            stream.start()
        except Exception as exc:
            self._close_stream(stream)
            self._close_socket()
            self._opus = None
            self._log(f"No se pudo iniciar la captura de micrófono: {exc}")
            return False

        self._stream = stream
        self._capture_rate = int(rate)
        self._capture_channels = int(channels)
        self._capture_blocksize = max(1, int(rate * self.fmt.frame_ms / 1000))
        self._resample_needed = (
            self._capture_rate != self.fmt.sample_rate
            or self._capture_channels != self.fmt.channels
        )
        self._pending = bytearray()
        self._counters = MicrophoneCounters()
        self._packets = 0
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="CarPlay-Microphone"
        )
        self._thread.start()

        device_desc = self.input_device
        if device_desc == SYSTEM_INPUT:
            device_desc = "sistema (predeterminado)"
        self._log(
            f"Micrófono iniciado para stream {self.payload_type} "
            f"({self.fmt.codec.upper()}, {self.fmt.sample_rate}Hz x{self.fmt.channels}, "
            f"captura {self._capture_rate}Hz x{self._capture_channels}, "
            f"entrada: {device_desc}) -> {self.host}:{self.port}"
        )
        return True

    def stop(self):
        if not self._running and self._stream is None and self._socket is None:
            return
        self._running = False
        stream = self._stream
        self._stream = None
        if stream is not None:
            self._close_stream(stream)
        self._close_socket()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=0.5)
            except Exception:
                pass
        self._opus = None
        if self._packets:
            self._log(f"Micrófono detenido ({self._packets} paquetes enviados).")

    @property
    def is_running(self) -> bool:
        return self._running

    # -- device / socket ---------------------------------------------------

    def _open_input_stream(self):
        if sd is None:
            raise RuntimeError("sounddevice no está instalado")
        device = resolve_input_device(self.input_device)
        if (
            self.input_device
            and self.input_device != SYSTEM_INPUT
            and device is None
        ):
            self._log(
                f"La entrada configurada '{self.input_device}' no está disponible; "
                "usando la predeterminada del sistema."
            )

        target_rate = self.fmt.sample_rate
        target_channels = self.fmt.channels
        candidates = [(target_rate, target_channels)]
        if np is not None:
            candidates.extend(
                [
                    (target_rate, 1),
                    (48000, target_channels),
                    (48000, 1),
                    (44100, target_channels),
                    (44100, 1),
                ]
            )
        seen = set()
        last_error = None
        for rate, channels in candidates:
            if (rate, channels) in seen:
                continue
            seen.add((rate, channels))
            try:
                sd.check_input_settings(
                    device=device, samplerate=rate, channels=channels, dtype="int16"
                )
            except Exception as exc:
                last_error = exc
                continue
            try:
                stream_cls = getattr(sd, "RawInputStream", None) or sd.InputStream
                stream = stream_cls(
                    samplerate=rate,
                    channels=channels,
                    dtype="int16",
                    blocksize=max(1, int(rate * self.fmt.frame_ms / 1000)),
                    device=device,
                )
                return stream, rate, channels
            except Exception as exc:
                last_error = exc
                continue
        raise RuntimeError(str(last_error or "ninguna configuración de entrada válida"))

    def _open_socket(self) -> socket.socket:
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        except Exception:
            pass
        try:
            sock.bind(("::" if family == socket.AF_INET6 else "0.0.0.0", 0))
        except Exception:
            pass
        if family == socket.AF_INET6:
            self._dest = (self.host, self.port, 0, self.scope_id)
        else:
            self._dest = (self.host, self.port)
        return sock

    @staticmethod
    def _close_stream(stream):
        try:
            abort = getattr(stream, "abort", None)
            if callable(abort):
                abort(ignore_errors=True)
            else:
                stream.stop()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    def _close_socket(self):
        sock = self._socket
        self._socket = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    # -- capture -----------------------------------------------------------

    def _run(self):
        stream = self._stream
        try:
            while self._running and stream is not None:
                try:
                    data = stream.read(self._capture_blocksize)
                except Exception as exc:
                    if self._running:
                        self._log(f"Lectura de micrófono detenida: {exc}")
                    break
                raw = data[0] if isinstance(data, tuple) else data
                if not self._running:
                    break
                if raw is None or len(raw) == 0:
                    time.sleep(0.005)
                    continue
                try:
                    pcm = raw.tobytes() if hasattr(raw, "tobytes") else bytes(raw)
                except Exception:
                    continue
                if self._resample_needed:
                    pcm = self._resample(pcm)
                if not pcm:
                    continue
                self._pending.extend(pcm)
                self._drain_frames()
        except Exception as exc:
            if self._running:
                self._log(f"Captura de micrófono interrumpida: {exc}")
        finally:
            self._running = False

    def _resample(self, pcm_le: bytes) -> bytes:
        """Converts capture rate/channels to the negotiated wire format."""
        if np is None:
            return pcm_le
        try:
            samples = np.frombuffer(pcm_le, dtype="<i2")
            if samples.size == 0:
                return b""
            if self._capture_channels > 1:
                frames = samples.reshape(-1, self._capture_channels).astype(np.float32)
            else:
                frames = samples.astype(np.float32).reshape(-1, 1)

            if self._capture_rate != self.fmt.sample_rate and frames.shape[0] > 1:
                output_len = max(
                    1,
                    int(round(frames.shape[0] * self.fmt.sample_rate / self._capture_rate)),
                )
                source_x = np.arange(frames.shape[0], dtype=np.float64)
                target_x = np.linspace(0, frames.shape[0] - 1, output_len)
                resampled = np.empty((output_len, frames.shape[1]), dtype=np.float32)
                for channel in range(frames.shape[1]):
                    resampled[:, channel] = np.interp(
                        target_x, source_x, frames[:, channel]
                    )
                frames = resampled

            if self.fmt.channels == 1:
                mono = frames.mean(axis=1) if frames.shape[1] > 1 else frames[:, 0]
                converted = np.clip(np.rint(mono), -32768, 32767).astype("<i2")
            else:
                if frames.shape[1] == 1:
                    mono = frames[:, 0]
                    stereo = np.stack((mono, mono), axis=1)
                else:
                    stereo = frames[:, :2]
                converted = np.clip(np.rint(stereo), -32768, 32767).astype("<i2")
            return converted.tobytes()
        except Exception:
            return pcm_le

    def _drain_frames(self):
        frame_bytes = self.fmt.frame_bytes
        while self._running and len(self._pending) >= frame_bytes:
            frame = bytes(self._pending[:frame_bytes])
            del self._pending[:frame_bytes]
            self._send_frame(frame)

    def _send_frame(self, frame: bytes):
        if self.fmt.codec == "opus":
            if self._opus is None:
                return
            for body in self._opus.encode(frame, self.fmt.frame_samples):
                self._send_packet(body, self.fmt.rtp_samples_per_packet)
            return
        self._send_packet(to_wire_pcm(frame), self.fmt.frame_samples)

    def _send_packet(self, body: bytes, samples: int):
        sock = self._socket
        if sock is None or not body:
            return
        packet = seal_packet(
            self.key, self.payload_type, self._counters, body, samples
        )
        try:
            sock.sendto(packet, self._dest)
        except OSError as exc:
            if self._running:
                self._log(f"Error enviando audio del micrófono: {exc}")
                time.sleep(0.02)
            return
        self._packets += 1
        if self._packets == 1:
            self._log(
                f"Primer paquete de micrófono enviado ({len(body)}B "
                f"{self.fmt.codec.upper()}, {self.fmt.rtp_clock_rate}Hz clock)."
            )
        elif self._packets % 500 == 0:
            self._log(
                f"Micrófono activo: {self._packets} paquetes enviados a "
                f"{self.host}:{self.port}."
            )

    def _log(self, text: str):
        message = f"[Microphone] {text}"
        if message == self._last_error:
            return
        self._last_error = message
        try:
            print(message, flush=True)
        except UnicodeEncodeError:
            print(message.encode("ascii", "replace").decode("ascii"), flush=True)
        if self.on_status is not None:
            try:
                self.on_status(message)
            except Exception:
                pass
