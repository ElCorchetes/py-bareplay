"""
iAP2 link engine and state machine.
Handles link layer framing, synchronization (SYN), acknowledgments (ACK), and control session dispatch.
"""

import struct
import time
import threading
from typing import Callable, Optional, List
from carplay.iap2.wire import Iap2Wire


class SessionDescriptor:
    def __init__(self, session_id: int, kind: int, version: int):
        self.session_id = session_id
        self.kind = kind
        self.version = version

    def __repr__(self):
        return f"SessionDescriptor(id={self.session_id}, kind={self.kind}, ver={self.version})"


class SynchronizationPayload:
    VERSION = 1

    def __init__(
        self,
        max_outgoing: int = 4,
        max_length: int = 0xFFFF,
        retransmission_timeout_ms: int = 0,
        acknowledgement_timeout_ms: int = 0,
        max_retransmissions: int = 0,
        max_acknowledgements: int = 0,
        sessions: Optional[List[SessionDescriptor]] = None,
    ):
        self.max_outgoing = max_outgoing
        self.max_length = max_length
        self.retransmission_timeout_ms = retransmission_timeout_ms
        self.acknowledgement_timeout_ms = acknowledgement_timeout_ms
        self.max_retransmissions = max_retransmissions
        self.max_acknowledgements = max_acknowledgements
        self.sessions = sessions or [
            SessionDescriptor(10, 0, 2),  # Control session v2
            SessionDescriptor(11, 2, 1),  # EA session
            SessionDescriptor(12, 1, 2),  # File transfer session
        ]

    def encode(self) -> bytes:
        out = bytearray()
        out.append(self.VERSION)
        out.append(self.max_outgoing & 0xFF)
        out.extend(struct.pack(">HH", self.max_length, self.retransmission_timeout_ms))
        out.extend(struct.pack(">HBB", self.acknowledgement_timeout_ms, self.max_retransmissions, self.max_acknowledgements))
        for s in self.sessions:
            out.append(s.session_id & 0xFF)
            out.append(s.kind & 0xFF)
            out.append(s.version & 0xFF)
        return bytes(out)

    @classmethod
    def decode(cls, data: bytes) -> Optional["SynchronizationPayload"]:
        if len(data) < 10 or data[0] != cls.VERSION:
            return None
        max_outgoing = data[1]
        max_length, retrans_to = struct.unpack_from(">HH", data, 2)
        ack_to, max_retrans, max_acks = struct.unpack_from(">HBB", data, 6)
        sessions = []
        offset = 10
        while offset + 3 <= len(data):
            sid, kind, ver = data[offset], data[offset + 1], data[offset + 2]
            sessions.append(SessionDescriptor(sid, kind, ver))
            offset += 3
        return cls(
            max_outgoing=max_outgoing,
            max_length=max_length,
            retransmission_timeout_ms=retrans_to,
            acknowledgement_timeout_ms=ack_to,
            max_retransmissions=max_retrans,
            max_acknowledgements=max_acks,
            sessions=sessions,
        )


class Iap2LinkEngine:
    SESSION_CONTROL = 10  # Control Session (CSM)
    SESSION_EA = 11
    SESSION_FILE = 12

    IAP2_MARKER = Iap2Wire.IAP2_MARKER

    def __init__(
        self,
        send_raw: Callable[[bytes], None],
        on_csm: Callable[[dict], None],
        on_file_transfer: Optional[Callable[[bytes], Optional[List[bytes]]]] = None,
    ):
        self.send_raw = send_raw
        self.on_csm = on_csm
        # Receives raw file-transfer session datagrams (Now Playing artwork);
        # returns the link-layer replies to send back on the same session.
        self.on_file_transfer = on_file_transfer

        self.rx_seq = 0
        self.tx_seq = 0
        self.synchronized = False
        self.stopped = False
        self.rx_buffer = bytearray()
        self.peer_sync: Optional[SynchronizationPayload] = None
        self.wired = True
        self._retransmit_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        # RX Frame logging is throttled: only control/session/payload-length
        # changes are logged, plus a short summary every RX_LOG_SUMMARY_EVERY
        # repeated frames.
        self._rx_log_key = None
        self._rx_log_repeats = 0
        self.RX_LOG_SUMMARY_EVERY = 200
        # RX chunk logging in steady state is aggregated into periodic summaries
        # (one line per RX_CHUNK_SUMMARY_EVERY chunks instead of one per chunk).
        self._rx_chunk_count = 0
        self._rx_chunk_bytes = 0
        self._rx_chunk_last_len = 0
        self._rx_chunk_last_head = b""
        self.RX_CHUNK_SUMMARY_EVERY = 100

    def start_syn(self, wired: bool = True):
        """Sends initial detection marker and SYN packet to establish link."""
        self.wired = wired
        self.tx_seq = 0
        self.rx_seq = 0
        self.synchronized = False
        self.stopped = False

        # 1. Send Apple iAP2 detection marker
        print("[iAP2-Link] Enviando marcador iAP2 (FF 55 02 00 EE 10)...")
        self.send_raw(self.IAP2_MARKER)

        # 2. Transmit initial SYN frame and start 500ms retransmit timer
        self.send_syn()
        self._start_retransmit_loop()

    def send_syn(self):
        """Builds and transmits a SYN frame."""
        sync_payload = SynchronizationPayload(
            max_outgoing=4,
            max_length=0xFFFF,
            retransmission_timeout_ms=0 if self.wired else 4000,
            acknowledgement_timeout_ms=0 if self.wired else 500,
            max_retransmissions=0 if self.wired else 4,
            max_acknowledgements=0 if self.wired else 3,
        ).encode()

        syn_frame = Iap2Wire.build_link_frame(
            control=Iap2Wire.CTRL_SYN,
            seq=self.tx_seq,
            ack=0,
            session_id=0,
            payload=sync_payload,
        )
        print(f"[iAP2-Link] TX SYN: seq={self.tx_seq} payload={len(sync_payload)}B")
        self.send_raw(syn_frame)

    def _start_retransmit_loop(self):
        if self._retransmit_thread and self._retransmit_thread.is_alive():
            return

        def retransmit_worker():
            attempts = 0
            while not self.synchronized and not self.stopped and attempts < 15:
                time.sleep(0.5 if self.wired else 0.8)
                if self.synchronized or self.stopped:
                    break
                attempts += 1
                print(f"[iAP2-Link] Reintentando envío de marcador y SYN (#{attempts})...")
                if not self.wired:
                    try:
                        self.send_raw(self.IAP2_MARKER)
                    except Exception:
                        pass
                self.send_syn()

        self._retransmit_thread = threading.Thread(target=retransmit_worker, daemon=True)
        self._retransmit_thread.start()

    def stop(self):
        self.stopped = True
        self._flush_rx_chunk_summary()

    def _flush_rx_chunk_summary(self):
        """Prints the pending steady-state chunk summary and resets counters."""
        count = self._rx_chunk_count
        if count <= 0:
            return
        total = self._rx_chunk_bytes
        head = self._rx_chunk_last_head[:40].hex()[:80]
        print(
            f"[iAP2-Link] RX chunks: {count} received ({total}B, avg {total // count}B), "
            f"last {self._rx_chunk_last_len}B head={head}"
        )
        self._rx_chunk_count = 0
        self._rx_chunk_bytes = 0
        self._rx_chunk_last_len = 0
        self._rx_chunk_last_head = b""

    def feed_bytes(self, chunk: bytes):
        """Processes raw byte fragments received from transport."""
        if not chunk:
            return

        if not self.synchronized:
            # Handshake traffic is short: keep each chunk visible for debugging.
            print(f"[iAP2-Link] RX chunk ({len(chunk)}B): {chunk[:40].hex()[:80]}")
        else:
            # Steady streaming: count chunks and print one compact summary every
            # RX_CHUNK_SUMMARY_EVERY chunks instead of formatting/hexing each one.
            self._rx_chunk_count += 1
            self._rx_chunk_bytes += len(chunk)
            self._rx_chunk_last_len = len(chunk)
            self._rx_chunk_last_head = chunk[:40]
            if self._rx_chunk_count >= self.RX_CHUNK_SUMMARY_EVERY:
                self._flush_rx_chunk_summary()
        self.rx_buffer.extend(chunk)

        # Check for marker from iPhone (anywhere in rx_buffer). bytearray.find
        # searches in place and avoids copying the whole buffer on every chunk.
        marker_idx = self.rx_buffer.find(self.IAP2_MARKER)
        if marker_idx != -1:
            print(f"[iAP2-Link] Marcador iAP2 detectado del iPhone en offset {marker_idx}, descartando preámbulo.")
            del self.rx_buffer[:marker_idx + len(self.IAP2_MARKER)]
            if not self.synchronized:
                print("[iAP2-Link] Transmitiendo SYN tras marcador del iPhone...")
                self.send_syn()

        # Parse from one bytes snapshot and rebuild rx_buffer once; the old
        # loop copied the whole remaining buffer into a new bytearray per frame.
        pending = bytes(self.rx_buffer)
        self.rx_buffer.clear()
        while len(pending) >= 9:  # shortest link frame is 9 bytes
            frame, remaining = Iap2Wire.parse_link_frame(pending)
            if frame is None:
                pending = remaining
                break
            pending = remaining
            self._handle_frame(frame)
        self.rx_buffer.extend(pending)

    def _handle_frame(self, frame: dict):
        control = frame["control"]
        seq = frame["seq"]
        ack = frame["ack"]
        payload = frame["payload"]
        session_id = frame["session_id"]

        ctrl_names = []
        if control & Iap2Wire.CTRL_SYN: ctrl_names.append("SYN")
        if control & Iap2Wire.CTRL_ACK: ctrl_names.append("ACK")
        if control & Iap2Wire.CTRL_EAK: ctrl_names.append("EAK")
        if control & Iap2Wire.CTRL_RST: ctrl_names.append("RST")
        ctrl_str = "|".join(ctrl_names) or hex(control)

        rx_key = (control, session_id, len(payload))
        if rx_key != self._rx_log_key:
            repeats = self._rx_log_repeats
            self._rx_log_key = rx_key
            self._rx_log_repeats = 0
            suffix = f" (after {repeats} similar)" if repeats else ""
            print(
                f"[iAP2-Link] RX Frame: ctrl={ctrl_str} seq={seq} ack={ack} "
                f"sess={session_id} len={len(payload)}{suffix}"
            )
        else:
            self._rx_log_repeats += 1
            if self._rx_log_repeats >= self.RX_LOG_SUMMARY_EVERY:
                print(
                    f"[iAP2-Link] RX Frame summary: {self._rx_log_repeats} similar "
                    f"frames (ctrl={ctrl_str} sess={session_id} len={len(payload)}), "
                    f"last seq={seq} ack={ack}"
                )
                self._rx_log_repeats = 0

        # In iAP2, rx_seq is the exact sequence of the packet received
        self.rx_seq = seq & 0xFF

        if control & Iap2Wire.CTRL_RST:
            print("[iAP2-Link] Peer envió RST (Reset)")
            self.synchronized = False
            return

        if control & Iap2Wire.CTRL_SYN:
            self.peer_sync = SynchronizationPayload.decode(payload)
            print(f"[iAP2-Link] SYN recibido del iPhone (sesiones={self.peer_sync.sessions if self.peer_sync else '?'})")

            # Respond to SYN with ACK
            ack_frame = Iap2Wire.build_link_frame(
                control=Iap2Wire.CTRL_ACK,
                seq=self.tx_seq,
                ack=self.rx_seq,
                session_id=0,
            )
            print(f"[iAP2-Link] TX ACK para SYN (seq={self.tx_seq}, ack={self.rx_seq})")
            self.send_raw(ack_frame)
            self.synchronized = True
            return

        if control & Iap2Wire.CTRL_ACK:
            if not self.synchronized:
                print(f"[iAP2-Link] ACK recibido para nuestro SYN (ack={ack}). ¡Enlace sincronizado!")
                self.synchronized = True

        # Data frame: Acknowledge any incoming frame with payload at the link layer
        if payload:
            self.synchronized = True
            # In iAP2 specification and DiPlay (Iap2LinkEngine.kt:489-491), standalone link ACKs use session_id = 0
            ack_frame = Iap2Wire.build_link_frame(
                control=Iap2Wire.CTRL_ACK,
                seq=self.tx_seq,
                ack=self.rx_seq,
                session_id=0,
            )
            self.send_raw(ack_frame)

            if session_id == self.SESSION_CONTROL:
                csm = Iap2Wire.parse_csm_message(payload)
                if csm:
                    self.on_csm(csm)
            elif session_id == self.SESSION_FILE and self.on_file_transfer:
                replies = self.on_file_transfer(payload) or []
                for reply in replies:
                    self.send_session(self.SESSION_FILE, reply)
            else:
                print(f"[iAP2-Link] RX Data no-control (sess={session_id}, len={len(payload)}B) confirmado con ACK.")

    def send_session(self, session_id: int, payload: bytes):
        """Sends a data payload on a non-control session (e.g. file transfer replies)."""
        self.tx_seq = (self.tx_seq + 1) & 0xFF
        frame = Iap2Wire.build_link_frame(
            control=Iap2Wire.CTRL_ACK,
            seq=self.tx_seq,
            ack=self.rx_seq,
            session_id=session_id,
            payload=payload,
        )
        self.send_raw(frame)

    def send_csm(self, csm_bytes: bytes):
        """Sends a CSM message wrapped in a link-layer frame."""
        self.tx_seq = (self.tx_seq + 1) & 0xFF
        frame = Iap2Wire.build_link_frame(
            control=Iap2Wire.CTRL_ACK,
            seq=self.tx_seq,
            ack=self.rx_seq,
            session_id=self.SESSION_CONTROL,
            payload=csm_bytes,
        )
        print(f"[iAP2-Link] TX CSM: seq={self.tx_seq} ack={self.rx_seq} sess={self.SESSION_CONTROL} len={len(csm_bytes)}")
        self.send_raw(frame)
