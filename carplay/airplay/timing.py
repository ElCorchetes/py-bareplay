"""
CarPlay RTCP NTP Clock Synchronization.
Handles AirPlay timing port clock synchronization (PT_REQUEST 210 / PT_RESPONSE 211).
"""

import socket
import struct
import threading
import time
from typing import Optional, Tuple


NTP_EPOCH_OFFSET = 2208988800.0
PT_REQUEST = 210
PT_RESPONSE = 211
NTP_PACKET_BYTES = 32


def ntp_now_bytes() -> bytes:
    t = time.time() + NTP_EPOCH_OFFSET
    sec = int(t)
    frac = int((t - sec) * (1 << 32))
    return struct.pack(">II", sec, frac)


def ntp_now_plist_int() -> int:
    """Current NTP64 as a Python int that plistlib can serialize.

    The NTP epoch puts bit 63 at 1, while plistlib writes signed 64-bit
    integers. The two's-complement bytes are identical, so wrapping to the
    signed range preserves the unsigned NTP64 value on the wire.
    """
    value = int.from_bytes(ntp_now_bytes(), "big")
    return value - (1 << 64) if value >= (1 << 63) else value


class NtpClock:
    """Listens on a UDP port for AirPlay/CarPlay RTCP clock sync packets and responds."""

    def __init__(self):
        self.sock: Optional[socket.socket] = None
        self.port: int = 0
        self.running: bool = False
        self._thread: Optional[threading.Thread] = None
        self.peer_addr: Optional[Tuple[str, int]] = None
        self._sender_thread: Optional[threading.Thread] = None

    def listen(self, host: str = "::") -> int:
        """Binds a dual-stack UDP socket and starts the receiver thread."""
        try:
            s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            s.bind((host, 0))
        except Exception:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", 0))

        self.sock = s
        self.port = s.getsockname()[1]
        self.running = True

        self._thread = threading.Thread(target=self._run_receiver, daemon=True, name="CarPlay-NTP-Rx")
        self._thread.start()
        print(f"[NTP] Servidor de sincronización horaria escuchando en puerto UDP {self.port}")
        return self.port

    def start_sync(self, peer_dest: Tuple):
        """Starts periodic NTP request transmission to peer destination (ip, port[, flowinfo, scopeid])."""
        if not peer_dest or not self.sock:
            return
        if self.sock.family == socket.AF_INET and len(peer_dest) > 2:
            self.peer_addr = (peer_dest[0], peer_dest[1])
        else:
            self.peer_addr = peer_dest

        if not self._sender_thread:
            self._sender_thread = threading.Thread(target=self._run_sender, daemon=True, name="CarPlay-NTP-Tx")
            self._sender_thread.start()
            print(f"[NTP] Sincronización horaria activa hacia {self.peer_addr}")

    def _run_receiver(self):
        buf = bytearray(2048)
        while self.running and self.sock:
            try:
                nbytes, addr = self.sock.recvfrom_into(buf)
                if nbytes < NTP_PACKET_BYTES:
                    continue
                packet = bytes(buf[:nbytes])
                pt = packet[1]
                if pt == PT_REQUEST:
                    now = ntp_now_bytes()
                    resp = bytearray(32)
                    resp[0] = 0x80
                    resp[1] = PT_RESPONSE
                    resp[2] = 0x00
                    resp[3] = 0x07
                    # Copy transmit timestamp from request (bytes 24..31) to originate timestamp (bytes 8..15)
                    resp[8:16] = packet[24:32]
                    resp[16:24] = now
                    resp[24:32] = now
                    self.sock.sendto(resp, addr)
                elif pt == PT_RESPONSE:
                    pass
            except Exception:
                if not self.running:
                    break

    def _run_sender(self):
        while self.running and self.sock and self.peer_addr:
            try:
                now = ntp_now_bytes()
                req = bytearray(32)
                req[0] = 0x80
                req[1] = PT_REQUEST
                req[2] = 0x00
                req[3] = 0x07
                req[24:32] = now
                self.sock.sendto(req, self.peer_addr)
                time.sleep(1.0)
            except Exception:
                if not self.running:
                    break
                time.sleep(1.0)

    def close(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
