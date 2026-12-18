"""
USBMUX version-2 host over the iPhone's CarPlay USB bulk pipe.

In the CarPlay (CDC-NCM) configuration the iPhone's Apple USB Multiplexor
interface (class FF/FE/02) speaks the USBMUX v2 protocol: 16-byte big-endian
frames [protocol][length][word8][seq u16][ack u16] with a version handshake
(proto=0, word8=2), a setup frame (proto=2, payload 0x07) and proto=6 frames
carrying a 20-byte TCP-like header plus payload — i.e. real TCP streams to the
iPhone's services (lockdownd on port 62078, com.apple.carkit.service, ...).

The classic usbmuxd daemon cannot drive this mode, so this module implements
the protocol directly over bulk endpoints 0x04/0x85 (the LIVI bulk pair; the
same approach DiPlay implements in Iap2UsbMuxHost / Iap2UsbSession) and exposes
each tunneled TCP connection as a real socket (socketpair + relay) so the
lockdown/TLS/iAP2 stack works unchanged.
"""

import collections
import socket
import struct
import threading
import time
from typing import Deque, List, Optional, Tuple

# ── Wire constants (verified against DiPlay's Iap2UsbMuxHost / LIVI behavior) ──
MUX_HEADER_BYTES = 16
TCP_HEADER_BYTES = 20
PROTOCOL_VERSION = 0
PROTOCOL_SETUP = 2
PROTOCOL_TCP = 6
USBMUX_VERSION = 2
MUX_MAGIC = 0xFEEDFACE
SETUP_VALUE = 0x07
VERSION_MESSAGE_BYTES = 20
MAX_FRAME_BYTES = 65536
MAX_TCP_PAYLOAD_BYTES = 16 * 1024
TCP_WINDOW_FIELD = 512
MAX_STALE_HANDSHAKE_FRAMES = 32
FIRST_SOURCE_PORT = 1

TCP_FIN = 0x01
TCP_SYN = 0x02
TCP_RST = 0x04
TCP_ACK = 0x10

_MUX_HEADER_STRUCT = struct.Struct(">IIIHH")
_MUX_HEADER_PREFIX_STRUCT = struct.Struct(">IIIH")
_TCP_HEADER_STRUCT = struct.Struct(">HHIIBBH")
_TCP_PAD = b"\x00" * 4
_VERSION_MESSAGE_BYTES = _MUX_HEADER_STRUCT.pack(
    PROTOCOL_VERSION, VERSION_MESSAGE_BYTES, USBMUX_VERSION, 0, 0
) + _TCP_PAD
_MUX_MAGIC_BYTES = struct.pack(">I", MUX_MAGIC)

APPLE_VENDOR_ID = 0x05AC
USBMUX_IFACE = (0xFF, 0xFE, 0x02)
NCM_CONTROL_IFACE = (0x02, 0x0D)
PREFERRED_USBMUX_OUT = 0x04
PREFERRED_USBMUX_IN = 0x85


class UsbmuxV2Error(Exception):
    """Transport or protocol failure on the USBMUX v2 channel."""


# ── USBMUX v2 host (framing + TCP multiplexing) ───────────────────────────────


class UsbmuxV2Host:
    """
    USBMUX v2 framing and TCP stream multiplexing over a bulk pipe.

    The pipe only needs ``write(data, timeout)``, ``read(timeout) -> bytes|None``
    and ``close()``; tests use an in-memory pipe. Sequence/acknowledgement
    bookkeeping mirrors DiPlay's Iap2UsbMuxHost exactly (per-connection TCP
    sequence numbers, mux-level sequence/ack words in the frame header).
    """

    def __init__(self, pipe):
        self._pipe = pipe
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._connections = {}
        self._rx_buffer = bytearray()
        self._closed = False
        self._failure: Optional[Exception] = None
        self._mux_sequence = 0
        self._mux_ack = 0
        self._next_source_port = FIRST_SOURCE_PORT
        self._reader_thread: Optional[threading.Thread] = None

    # ── lifecycle ──

    def begin(self, handshake_timeout: float = 20.0) -> None:
        """Performs the USBMUX v2 handshake and starts the framed reader thread."""
        self._pipe.write(_VERSION_MESSAGE_BYTES, timeout=handshake_timeout)
        deadline = time.monotonic() + handshake_timeout
        stale = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsbmuxV2Error("Timeout esperando la respuesta de versión USBMUX v2")
            frame = self._take_frame(remaining)
            if frame is None:
                continue
            protocol, length, word8, _payload = frame
            if (
                protocol == PROTOCOL_VERSION
                and length == VERSION_MESSAGE_BYTES
                and word8 == USBMUX_VERSION
            ):
                break
            # Stale TCP payloads can linger in the bulk endpoint from a previous
            # host instance; discard them instead of mistaking them for the reply.
            if protocol != PROTOCOL_TCP or stale >= MAX_STALE_HANDSHAKE_FRAMES:
                raise UsbmuxV2Error(
                    f"Respuesta de versión USBMUX inválida: proto={protocol} "
                    f"length={length} word8={word8:#x}"
                )
            stale += 1
        self._send_frame(PROTOCOL_SETUP, bytes([SETUP_VALUE]))
        self._reader_thread = threading.Thread(
            target=self._reader_loop, name="usbmux-v2-reader", daemon=True
        )
        self._reader_thread.start()

    def close(self) -> None:
        with self._ready:
            if self._closed:
                return
            self._closed = True
            conns = list(self._connections.values())
            self._connections.clear()
            self._ready.notify_all()
        for conn in conns:
            conn.on_host_failure(UsbmuxV2Error("Canal USBMUX v2 cerrado"))
        self._pipe.close()

    # ── connections ──

    def connect(self, destination_port: int, timeout: float = 5.0) -> "UsbmuxV2TcpConnection":
        """Opens a tunneled TCP stream to a service port on the iPhone."""
        if not 1 <= destination_port <= 0xFFFF:
            raise UsbmuxV2Error(f"Puerto de destino inválido: {destination_port}")
        with self._ready:
            self._check_open_locked()
            source_port = self._allocate_source_port_locked()
            conn = UsbmuxV2TcpConnection(self, source_port, destination_port)
            self._connections[source_port] = conn
        try:
            conn.begin_connect()
            if not conn.await_connected(timeout):
                conn.abort()
                raise UsbmuxV2Error(
                    f"La conexión USBMUX TCP al puerto {destination_port} agotó el tiempo"
                )
            return conn
        except Exception:
            self._remove_connection(conn)
            raise

    def send_tcp(
        self,
        source_port: int,
        destination_port: int,
        sequence: int,
        acknowledgement: int,
        flags: int,
        payload: bytes,
    ) -> None:
        # 20-byte TCP-like header: 16 bytes of fields + 4 zero bytes before the
        # payload (the data-offset nibble advertises 5 words, as LIVI does).
        header = _TCP_HEADER_STRUCT.pack(
            source_port,
            destination_port,
            sequence,
            acknowledgement,
            (TCP_HEADER_BYTES // 4) << 4,
            flags,
            TCP_WINDOW_FIELD,
        ) + _TCP_PAD
        self._send_frame(PROTOCOL_TCP, header + payload)

    def _remove_connection(self, conn: "UsbmuxV2TcpConnection") -> None:
        with self._ready:
            if self._connections.get(conn.source_port) is conn:
                del self._connections[conn.source_port]

    # ── framing ──

    def _send_frame(self, protocol: int, payload: bytes) -> None:
        with self._write_lock:
            with self._ready:
                self._check_open_locked()
                seq, ack = self._mux_sequence, self._mux_ack
            frame = _MUX_HEADER_STRUCT.pack(
                protocol,
                MUX_HEADER_BYTES + len(payload),
                MUX_MAGIC,
                seq,
                ack,
            ) + payload
            try:
                # DiPlay WRITE_TIMEOUT_MILLIS is 2.0s: bulk frame writes need a reasonable
                # window so rapid bursts of TLS/iAP2 messages do not fail prematurely.
                self._pipe.write(frame, timeout=2.0)
            except Exception as e:
                self._fail(e)
                raise
            with self._ready:
                self._mux_sequence = (self._mux_sequence + 1) & 0xFFFF

    def _take_frame(self, timeout: float) -> Optional[Tuple[int, int, int, bytes]]:
        """Reads one complete frame, keeping partial data buffered. None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            with self._ready:
                self._check_open_locked()
                if len(self._rx_buffer) >= MUX_HEADER_BYTES:
                    length = struct.unpack_from(">I", self._rx_buffer, 4)[0]
                    if length < MUX_HEADER_BYTES or length > MAX_FRAME_BYTES:
                        # DiPlay 0.2.17 (#575): a damaged NCM block must not
                        # kill the wired session; resync on the next header
                        # carrying the USBMUX magic instead of dropping one
                        # byte (which misaligns into the next valid frame).
                        nxt = self._find_next_magic(1)
                        if nxt is None:
                            # Keep at most a partial header; the rest cannot
                            # start a frame.
                            keep = min(len(self._rx_buffer), MUX_HEADER_BYTES - 1)
                            del self._rx_buffer[: len(self._rx_buffer) - keep]
                        else:
                            del self._rx_buffer[:nxt]
                        continue
                    if len(self._rx_buffer) >= length:
                        # One unpack call instead of three (same offsets).
                        protocol, _length, word8, self._mux_ack = (
                            _MUX_HEADER_PREFIX_STRUCT.unpack_from(self._rx_buffer, 0)
                        )
                        payload = bytes(self._rx_buffer[MUX_HEADER_BYTES:length])
                        del self._rx_buffer[:length]
                        return protocol, length, word8, payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            data = self._pipe.read(max(0.05, remaining))
            if data:
                with self._ready:
                    self._rx_buffer += data

    def _find_next_magic(self, start: int) -> Optional[int]:
        """Offset of the next plausible USBMUX header at/after start."""
        buf = bytes(self._rx_buffer)
        pos = buf.find(_MUX_MAGIC_BYTES, start + 8) if len(buf) >= start + 8 + 4 else -1
        # magic occupies header bytes 8..11, so candidate start = pos - 8.
        while pos != -1:
            cand = pos - 8
            if cand >= start and len(buf) >= cand + MUX_HEADER_BYTES:
                length = struct.unpack_from(">I", buf, cand + 4)[0]
                if MUX_HEADER_BYTES <= length <= MAX_FRAME_BYTES:
                    return cand
            pos = buf.find(_MUX_MAGIC_BYTES, pos + 1)
        return None

    def _reader_loop(self) -> None:
        try:
            while True:
                with self._ready:
                    if self._closed:
                        return
                frame = self._take_frame(1.0)
                if frame is None:
                    continue
                protocol, _length, _word8, payload = frame
                if protocol == PROTOCOL_TCP:
                    self._dispatch_tcp(payload)
        except Exception as e:
            self._fail(e)

    def _dispatch_tcp(self, frame: bytes) -> None:
        if len(frame) < TCP_HEADER_BYTES:
            raise UsbmuxV2Error("Frame TCP USBMUX más corto que su cabecera")
        header_bytes = ((frame[12] >> 4) & 0x0F) * 4
        if header_bytes < TCP_HEADER_BYTES or header_bytes > len(frame):
            raise UsbmuxV2Error("Longitud de cabecera TCP USBMUX inválida")
        destination_port = struct.unpack_from(">H", frame, 2)[0]
        with self._ready:
            conn = self._connections.get(destination_port)
        if conn is None:
            return
        conn.on_packet(
            flags=frame[13],
            sequence=struct.unpack_from(">I", frame, 4)[0],
            payload=frame[header_bytes:],
        )

    def _fail(self, error: Exception) -> None:
        print(f"[USBMUX-v2] [!] Host USBMUX v2 falló: {error}")
        with self._ready:
            if self._closed:
                return
            self._failure = self._failure or error
            self._closed = True
            conns = list(self._connections.values())
            self._connections.clear()
            self._ready.notify_all()
        for conn in conns:
            conn.on_host_failure(self._failure)
        try:
            self._pipe.close()
        except Exception:
            pass

    def _check_open_locked(self) -> None:
        if self._failure:
            raise UsbmuxV2Error(f"Canal USBMUX v2 caído: {self._failure}")
        if self._closed:
            raise UsbmuxV2Error("Canal USBMUX v2 cerrado")

    def _allocate_source_port_locked(self) -> int:
        for _ in range(0xFFFF):
            candidate = self._next_source_port
            self._next_source_port = FIRST_SOURCE_PORT if candidate == 0xFFFF else candidate + 1
            if candidate not in self._connections:
                return candidate
        raise UsbmuxV2Error("No quedan puertos TCP de origen en USBMUX")


# ── Tunneled TCP connection ──────────────────────────────────────────────────


class UsbmuxV2TcpConnection:
    """A blocking TCP byte stream carried by UsbmuxV2Host (mirrors DiPlay semantics)."""

    def __init__(self, host: UsbmuxV2Host, source_port: int, destination_port: int):
        self._host = host
        self.source_port = source_port
        self.destination_port = destination_port
        self._lock = threading.Lock()
        self._ready = threading.Condition(self._lock)
        self._write_lock = threading.Lock()
        self._received: Deque[bytes] = collections.deque()
        self._sequence = 0
        self._acknowledgement = 0
        self._connected = False
        self._closed = False
        self._failure: Optional[Exception] = None

    # ── host callbacks ──

    def on_packet(self, flags: int, sequence: int, payload: bytes) -> None:
        if flags & TCP_RST:
            print(f"[USBMUX-TCP:{self.source_port}->{self.destination_port}] [!] RST recibido del iPhone (seq={sequence})")
            with self._ready:
                self._failure = UsbmuxV2Error("La conexión USBMUX TCP fue reiniciada por el iPhone")
                self._closed = True
                self._ready.notify_all()
            self._host._remove_connection(self)
            return
        if (flags & TCP_SYN) and (flags & TCP_ACK):
            with self._ready:
                if self._closed:
                    return
                self._sequence = (self._sequence + 1) & 0xFFFFFFFF  # the SYN consumed one sequence number
                self._acknowledgement = (sequence + 1) & 0xFFFFFFFF
            self._send_control(TCP_ACK)
            with self._ready:
                if not self._closed:
                    self._connected = True
                    self._ready.notify_all()
            return
        if payload:
            with self._ready:
                if self._closed:
                    return
                self._acknowledgement = (sequence + len(payload)) & 0xFFFFFFFF
                self._received.append(payload)
                self._ready.notify_all()
            self._send_control(TCP_ACK)
        if flags & TCP_FIN:
            print(f"[USBMUX-TCP:{self.source_port}->{self.destination_port}] [i] FIN recibido del iPhone (seq={sequence})")
            with self._ready:
                self._acknowledgement = (self._acknowledgement + 1) & 0xFFFFFFFF
            self._send_control(TCP_ACK)
            with self._ready:
                self._closed = True
                self._ready.notify_all()
            self._host._remove_connection(self)

    def on_host_failure(self, error: Exception) -> None:
        with self._ready:
            self._failure = self._failure or error
            self._closed = True
            self._ready.notify_all()

    # ── socket-like API ──

    def send(self, data: bytes) -> None:
        offset = 0
        chunk_size = MAX_TCP_PAYLOAD_BYTES
        while offset < len(data):
            chunk = data[offset : offset + chunk_size]
            with self._write_lock:
                try:
                    with self._ready:
                        self._check_open_locked()
                        seq, ack = self._sequence, self._acknowledgement
                    self._host.send_tcp(
                        self.source_port, self.destination_port, seq, ack, TCP_ACK, chunk
                    )
                except UsbmuxV2Error:
                    # DiPlay 0.2.16 (#478/#495): a rejected large USB write is
                    # retried once at 4 KiB before surfacing the error.
                    if chunk_size > 4096 and len(chunk) > 4096:
                        chunk_size = 4096
                        continue
                    raise
                with self._ready:
                    self._sequence = (self._sequence + len(chunk)) & 0xFFFFFFFF
            offset += len(chunk)

    def recv(self, max_bytes: int, timeout: float = 30.0) -> Optional[bytes]:
        """Bytes on data, b'' after FIN/close, None when the timeout elapses."""
        deadline = time.monotonic() + timeout
        with self._ready:
            while not self._received and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._ready.wait(remaining)
            if self._failure:
                raise self._failure
            if not self._received:
                return b""
            packet = self._received.popleft()
            if len(packet) <= max_bytes:
                return packet
            self._received.appendleft(packet[max_bytes:])
            return packet[:max_bytes]

    def close(self) -> None:
        with self._ready:
            if self._closed:
                return
            was_connected = self._connected
            self._closed = True
            self._ready.notify_all()
        if was_connected:
            try:
                self._send_control(TCP_FIN | TCP_ACK)
            except Exception:
                pass
        self._host._remove_connection(self)

    # ── connect handshake ──

    def begin_connect(self) -> None:
        self._send_control(TCP_SYN)

    def await_connected(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._ready:
            while not self._connected and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._ready.wait(remaining)
            if self._failure:
                raise self._failure
            return self._connected and not self._closed

    def abort(self) -> None:
        with self._ready:
            if self._closed:
                return
            self._closed = True
            self._ready.notify_all()
        try:
            self._send_control(TCP_RST | TCP_ACK)
        except Exception:
            pass
        self._host._remove_connection(self)

    def _send_control(self, flags: int) -> None:
        with self._write_lock:
            with self._ready:
                seq, ack = self._sequence, self._acknowledgement
            self._host.send_tcp(self.source_port, self.destination_port, seq, ack, flags, b"")

    def _check_open_locked(self) -> None:
        if self._failure:
            raise self._failure
        if not self._connected or self._closed:
            raise UsbmuxV2Error("La conexión USBMUX TCP no está abierta")


# ── Bulk pipe (pyusb) ────────────────────────────────────────────────────────


class UsbMuxBulkPipe:
    """
    Bulk read/write over the claimed USBMUX interface (FF/FE/02) of the iPhone's
    active CarPlay configuration, preferring the LIVI bulk pair 0x04/0x85.
    """

    READ_CHUNK_BYTES = 65536
    READ_FALLBACK_BYTES = 16384
    _active_instance: Optional["UsbMuxBulkPipe"] = None
    _last_error: Optional[Exception] = None

    def __init__(self, device, interface_number: int, ep_out, ep_in, serial: Optional[str]):
        self._dev = device
        self._interface_number = interface_number
        self._ep_out = ep_out
        self._ep_in = ep_in
        self.serial = serial
        self._closed = False

    @classmethod
    def open(cls, timeout: float = 5.0) -> "UsbMuxBulkPipe":
        try:
            import usb.core
            import usb.util
        except ImportError as e:
            raise UsbmuxV2Error(f"pyusb no está disponible: {e}")

        # If a previous pipe instance was left open without clean shutdown, close it now
        if cls._active_instance is not None:
            try:
                cls._active_instance.close()
            except Exception:
                pass
            cls._active_instance = None
        cls._last_error = None

        for dev in usb.core.find(find_all=True, idVendor=APPLE_VENDOR_ID):
            try:
                cfg = dev.get_active_configuration()
            except Exception:
                continue
            usbmux_intf = None
            has_ncm = False
            for intf in cfg:
                key = (intf.bInterfaceClass, intf.bInterfaceSubClass)
                if key == NCM_CONTROL_IFACE:
                    has_ncm = True
                if (key[0], key[1], intf.bInterfaceProtocol) == USBMUX_IFACE:
                    usbmux_intf = intf
            # Only the CarPlay (NCM) configuration speaks USBMUX v2; never touch
            # the classic usbmux interface of the normal configuration.
            if usbmux_intf is None or not has_ncm:
                continue

            ep_out = ep_in = None
            for ep in usbmux_intf.endpoints():
                if usb.util.endpoint_type(ep.bmAttributes) != usb.util.ENDPOINT_TYPE_BULK:
                    continue
                if usb.util.endpoint_direction(ep.bEndpointAddress) == usb.util.ENDPOINT_OUT:
                    if ep_out is None or ep.bEndpointAddress == PREFERRED_USBMUX_OUT:
                        ep_out = ep
                else:
                    if ep_in is None or ep.bEndpointAddress == PREFERRED_USBMUX_IN:
                        ep_in = ep
            if ep_out is None or ep_in is None:
                continue

            claimed = False
            last_claim_err: Optional[Exception] = None
            for attempt in range(3):
                try:
                    if hasattr(dev, "is_kernel_driver_active"):
                        try:
                            if dev.is_kernel_driver_active(usbmux_intf.bInterfaceNumber):
                                dev.detach_kernel_driver(usbmux_intf.bInterfaceNumber)
                        except Exception:
                            pass
                    usb.util.claim_interface(dev, usbmux_intf.bInterfaceNumber)
                    claimed = True
                    break
                except Exception as e:
                    last_claim_err = e
                    # usbmuxd may hold the interface; it cannot drive USBMUX v2, so
                    # stop it and retry on a fresh device handle (the old one
                    # stays busy until the daemon actually releases it).
                    print(f"[USBMUX-v2] No se pudo reclamar la interfaz USBMUX (intento {attempt + 1}/3): {e}")
                    cls._stop_usbmuxd()
                    time.sleep(1.5)
                    try:
                        import usb.core as _usb_core
                        for _dev in _usb_core.find(find_all=True, idVendor=APPLE_VENDOR_ID):
                            try:
                                if _dev.bus == dev.bus and _dev.address == dev.address:
                                    dev = _dev
                                    break
                            except Exception:
                                continue
                    except Exception:
                        pass
            if not claimed:
                print(f"[USBMUX-v2] Interfaz ocupada tras 3 intentos, se omite este dispositivo: {last_claim_err}")
                cls._last_error = last_claim_err
                continue

            try:
                serial = dev.serial_number
            except Exception:
                serial = None
            print(
                f"[USBMUX-v2] Canal bulk abierto (iface {usbmux_intf.bInterfaceNumber}, "
                f"out={ep_out.bEndpointAddress:#04x}, in={ep_in.bEndpointAddress:#04x})"
            )
            inst = cls(dev, usbmux_intf.bInterfaceNumber, ep_out, ep_in, serial)
            cls._active_instance = inst
            return inst

        if cls._last_error is not None:
            raise UsbmuxV2Error(
                f"Interfaz USBMUX v2 ocupada (usbmuxd la retiene): {cls._last_error}. "
                "Prueba: sudo systemctl stop usbmuxd usbmuxd.socket && sudo pkill -9 usbmuxd"
            )
        raise UsbmuxV2Error(
            "No se encontró la interfaz USBMUX v2 (FF/FE/02) en la configuración CarPlay (NCM)"
        )

    def write(self, data: bytes, timeout: float = 2.0) -> None:
        import usb.core

        if not data:
            return
        try:
            transferred = self._dev.write(self._ep_out, data, timeout=int(timeout * 1000))
        except usb.core.USBError as e:
            raise UsbmuxV2Error(f"Error de escritura USBMUX bulk: {e}")
        if transferred != len(data):
            raise UsbmuxV2Error(f"Escritura USBMUX incompleta: {transferred} de {len(data)} bytes")

    def read(self, timeout: float = 1.0) -> Optional[bytes]:
        import usb.core

        try:
            data = self._dev.read(self._ep_in, self.READ_CHUNK_BYTES, timeout=int(timeout * 1000))
            return bytes(data)
        except usb.core.USBTimeoutError:
            return None
        except usb.core.USBError as e:
            # DiPlay 0.2.16 (#478/#495) + 0.2.14 (#362): a rejected large
            # USB read is retried once at 16 KiB instead of dropping the
            # wired session.
            try:
                data = self._dev.read(self._ep_in, self.READ_FALLBACK_BYTES, timeout=int(timeout * 1000))
                return bytes(data)
            except usb.core.USBTimeoutError:
                return None
            except usb.core.USBError as e2:
                raise UsbmuxV2Error(f"Error de lectura USBMUX bulk: {e2}") from e

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if UsbMuxBulkPipe._active_instance is self:
            UsbMuxBulkPipe._active_instance = None
        try:
            import usb.util

            usb.util.release_interface(self._dev, self._interface_number)
            usb.util.dispose_resources(self._dev)
        except Exception:
            pass

    @staticmethod
    def _stop_usbmuxd() -> None:
        import shutil
        import subprocess

        print(
            "[USBMUX-v2] usbmuxd bloquea la interfaz USBMUX — deteniéndolo "
            "(no soporta USBMUX v2)..."
        )
        # systemd socket activation resucita usbmuxd al instante: hay que parar
        # el socket también, y como respaldo matar el proceso directamente.
        cmds = [
            ["sudo", "-n", "systemctl", "stop", "usbmuxd.socket", "usbmuxd.service"],
            ["systemctl", "stop", "usbmuxd.socket", "usbmuxd.service"],
            ["sudo", "-n", "systemctl", "stop", "usbmuxd"],
            ["systemctl", "stop", "usbmuxd"],
            ["service", "usbmuxd", "stop"],
        ]
        for cmd in cmds:
            try:
                if shutil.which(cmd[0]) is None:
                    continue
                if subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0:
                    break
            except Exception:
                continue
        for killer in (
            ["sudo", "-n", "pkill", "-9", "usbmuxd"],
            ["pkill", "-9", "usbmuxd"],
            ["sudo", "-n", "killall", "-9", "usbmuxd"],
            ["killall", "-9", "usbmuxd"],
        ):
            try:
                if shutil.which(killer[0]) is None:
                    continue
                subprocess.run(killer, capture_output=True, timeout=5)
            except Exception:
                continue


# ── Socket adapter ───────────────────────────────────────────────────────────


def socketpair_bridge(conn) -> socket.socket:
    """
    Wraps a USBMUX TCP connection in a real socket (socketpair + relay threads)
    so ssl.wrap_socket() and the rest of the stack work unchanged.
    """
    app_sock, bridge_sock = socket.socketpair()

    def pump_from_device():
        try:
            while True:
                data = conn.recv(65536, timeout=1.0)
                if data is None:
                    continue
                if not data:
                    break
                bridge_sock.sendall(data)
        except Exception as e:
            print(f"[USBMUX-v2] pump_from_device: {e}")
        finally:
            try:
                bridge_sock.shutdown(socket.SHUT_WR)
            except Exception:
                pass

    def pump_to_device():
        try:
            while True:
                data = bridge_sock.recv(65536)
                if not data:
                    break
                conn.send(data)
        except Exception as e:
            print(f"[USBMUX-v2] pump_to_device: {e}")
        finally:
            try:
                conn.close()
            except Exception:
                pass
            try:
                bridge_sock.close()
            except Exception:
                pass

    threading.Thread(target=pump_from_device, name="usbmux-v2-rx", daemon=True).start()
    threading.Thread(target=pump_to_device, name="usbmux-v2-tx", daemon=True).start()
    return app_sock


# ── UsbmuxClient-compatible facade ───────────────────────────────────────────


class UsbmuxBulkClient:
    """
    Drop-in replacement for UsbmuxClient backed by the USBMUX v2 bulk channel.
    Exposes the same (list_devices, read_pair_record, connect_to_device_port)
    surface so LockdownCarKitClient works unchanged.
    """

    def __init__(self, host: UsbmuxV2Host, serial: Optional[str]):
        self._host = host
        self._serial = serial or "Unknown"

    @classmethod
    def open(cls) -> Optional["UsbmuxBulkClient"]:
        try:
            pipe = UsbMuxBulkPipe.open()
            host = UsbmuxV2Host(pipe)
            host.begin()
            return cls(host, pipe.serial)
        except Exception as e:
            print(f"[USBMUX-v2] No se pudo abrir el canal USBMUX v2: {e}")
            return None

    def list_devices(self) -> List[dict]:
        return [{"DeviceID": 1, "Properties": {"SerialNumber": self._serial}}]

    def read_pair_record(self, udid: str) -> Optional[dict]:
        from carplay.transport.linux_usb import LockdownCarKitClient

        return LockdownCarKitClient._load_filesystem_pair_record(udid)

    def connect_to_device_port(self, device_id: int, port: int) -> Optional[socket.socket]:
        try:
            conn = self._host.connect(port)
        except Exception as e:
            print(f"[USBMUX-v2] No se pudo abrir TCP:{port} hacia el iPhone: {e}")
            return None
        return socketpair_bridge(conn)

    def close(self) -> None:
        try:
            self._host.close()
        except Exception:
            pass
