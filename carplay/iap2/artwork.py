"""
Album-art continuity for CarPlay Now Playing transfers (DiPlay 0.2.12, #228).

Semantics ported from DiPlay's artwork pipeline (Iap2FileTransferReceiver +
NowPlayingArtworkQueue + CarPlayMediaKeys):

- The previous artwork stays visible while its replacement is pending; a
  neutral placeholder is shown only when no artwork exists at all.
- A *confirmed failed* transfer (empty completion) clears the stale image it
  owned, so an outdated cover is never kept alive.
- Malformed payloads and unrelated transfers never clear a valid cover.
- A fresh session invalidates every in-flight transfer: nothing from an old
  phone may clear or recreate artwork for the new one.
- Transfers are bounded; no timeout is invented for one that never completes.
"""

import threading
from collections import OrderedDict
from typing import Any, List, NamedTuple, Optional


MAX_ARTWORK_BYTES = 2 * 1024 * 1024
MAX_PENDING_TRANSFERS = 4
MAX_CACHED_ARTWORK = 8


class Iap2ArtworkTransfer(NamedTuple):
    """A completed iAP2 NowPlayingArtworkData transfer (empty bytes = refused)."""

    id: int
    bytes: bytes


class ArtworkTransferReceiver:
    """
    Bounded receiver for iAP2 file-transfer session datagrams.

    Datagram byte 0 is the transfer id. Byte 1 carries First/Last flags and a
    low-nibble opcode: Data(0), Start(1), Cancel(2), Setup(4) or Success(5).
    Version-2 Setup carries an eight-byte big-endian size followed by a two-byte
    file type. Only NowPlayingArtworkData is accepted.
    """

    HEADER_BYTES = 2
    SIZE_OFFSET = 2
    FILE_TYPE_OFFSET = 10
    VERSION_2_SETUP_BYTES = 12
    OPCODE_MASK = 0x0F
    FLAG_LAST = 0x40
    OPCODE_DATA = 0
    OPCODE_START = 1
    OPCODE_CANCEL = 2
    OPCODE_SETUP = 4
    OPCODE_SUCCESS = 5
    NOW_PLAYING_ARTWORK_TYPE = 2

    class Outcome(NamedTuple):
        replies: List[bytes]
        completed: Optional[Iap2ArtworkTransfer]

    class _Pending(NamedTuple):
        expected_bytes: int
        data: bytearray

    def __init__(self, maximum_artwork_bytes: int = MAX_ARTWORK_BYTES):
        if maximum_artwork_bytes <= 0:
            raise ValueError("maximum_artwork_bytes must be positive")
        self.maximum_artwork_bytes = maximum_artwork_bytes
        self._lock = threading.Lock()
        self._pending: "OrderedDict[int, ArtworkTransferReceiver._Pending]" = OrderedDict()

    def accept(self, datagram: bytes) -> "ArtworkTransferReceiver.Outcome":
        with self._lock:
            return self._accept_locked(datagram)

    def clear(self) -> None:
        with self._lock:
            self._pending.clear()

    # ── Internal (lock held) ────────────────────────────────────────────────

    def _accept_locked(self, datagram: bytes) -> "ArtworkTransferReceiver.Outcome":
        if len(datagram) < self.HEADER_BYTES:
            return self.Outcome([], None)
        transfer_id = datagram[0] & 0xFF
        flags = datagram[1] & 0xFF
        opcode = flags & self.OPCODE_MASK
        if opcode == self.OPCODE_SETUP:
            return self._setup(transfer_id, datagram)
        if opcode == self.OPCODE_DATA:
            return self._data(transfer_id, flags, datagram)
        if opcode == self.OPCODE_CANCEL:
            if self._pending.pop(transfer_id, None) is None:
                return self.Outcome([], None)
            return self.Outcome([], Iap2ArtworkTransfer(transfer_id, b""))
        return self.Outcome([], None)

    def _setup(self, transfer_id: int, datagram: bytes) -> "ArtworkTransferReceiver.Outcome":
        self._pending.pop(transfer_id, None)
        if len(datagram) < self.VERSION_2_SETUP_BYTES:
            return self.Outcome([self._cancel(transfer_id)], None)
        size = self._read_u64(datagram, self.SIZE_OFFSET)
        file_type = self._read_u16(datagram, self.FILE_TYPE_OFFSET)
        if file_type != self.NOW_PLAYING_ARTWORK_TYPE:
            return self.Outcome([self._cancel(transfer_id)], None)
        if size < 0 or size > self.maximum_artwork_bytes:
            return self._rejected(transfer_id)
        if size == 0:
            return self.Outcome(
                [self._start(transfer_id), self._success(transfer_id)],
                Iap2ArtworkTransfer(transfer_id, b""),
            )
        self._pending[transfer_id] = self._Pending(int(size), bytearray())
        while len(self._pending) > MAX_PENDING_TRANSFERS:
            self._pending.popitem(last=False)
        return self.Outcome([self._start(transfer_id)], None)

    def _data(self, transfer_id: int, flags: int, datagram: bytes) -> "ArtworkTransferReceiver.Outcome":
        transfer = self._pending.get(transfer_id)
        if transfer is None:
            return self.Outcome([], None)
        count = len(datagram) - self.HEADER_BYTES
        if count > transfer.expected_bytes - len(transfer.data):
            self._pending.pop(transfer_id, None)
            return self._rejected(transfer_id)
        transfer.data.extend(datagram[self.HEADER_BYTES:])
        last = bool(flags & self.FLAG_LAST)
        if not last and len(transfer.data) < transfer.expected_bytes:
            return self.Outcome([], None)
        self._pending.pop(transfer_id, None)
        if len(transfer.data) != transfer.expected_bytes:
            return self._rejected(transfer_id)
        return self.Outcome(
            [self._success(transfer_id)],
            Iap2ArtworkTransfer(transfer_id, bytes(transfer.data)),
        )

    # An empty completion clears the art, so a refused cover does not leave the
    # previous song's stale image on screen.
    def _rejected(self, transfer_id: int) -> "ArtworkTransferReceiver.Outcome":
        return self.Outcome([self._cancel(transfer_id)], Iap2ArtworkTransfer(transfer_id, b""))

    @staticmethod
    def _start(transfer_id: int) -> bytes:
        return bytes([transfer_id, ArtworkTransferReceiver.OPCODE_START])

    @staticmethod
    def _cancel(transfer_id: int) -> bytes:
        return bytes([transfer_id, ArtworkTransferReceiver.OPCODE_CANCEL])

    @staticmethod
    def _success(transfer_id: int) -> bytes:
        return bytes([transfer_id, ArtworkTransferReceiver.OPCODE_SUCCESS])

    @staticmethod
    def _read_u64(data: bytes, offset: int) -> int:
        value = 0
        for i in range(8):
            if value < 0:
                return -1
            value = ((value << 8) | (data[offset + i] & 0xFF)) & 0xFFFFFFFFFFFFFFFF
            if value >= 1 << 63:
                return -1
        return value

    @staticmethod
    def _read_u16(data: bytes, offset: int) -> int:
        return ((data[offset] & 0xFF) << 8) | (data[offset + 1] & 0xFF)


class ArtworkStore:
    """
    The artwork a media session should display right now.

    Expected-id driven like DiPlay: the iPhone announces the artwork transfer id
    in NowPlayingUpdate before (or after) the transfer itself; until the
    replacement arrives the previous artwork is retained.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._session_token: Optional[Any] = None
        self._expected_id: Optional[int] = None
        self._current_id: Optional[int] = None
        self._current_image: Optional[bytes] = None
        self._cache: "OrderedDict[int, Optional[bytes]]" = OrderedDict()

    # ── Session lifecycle ───────────────────────────────────────────────────

    def new_session(self) -> Any:
        """A fresh session invalidates every in-flight or cached transfer."""
        with self._lock:
            self._session_token = object()
            self._expected_id = None
            self._current_id = None
            self._current_image = None
            self._cache.clear()
            return self._session_token

    def end_session(self) -> None:
        with self._lock:
            self._session_token = None
            self._expected_id = None
            self._current_id = None
            self._current_image = None
            self._cache.clear()

    # ── Transfer lifecycle ──────────────────────────────────────────────────

    def set_expected(self, token: Any, transfer_id: Optional[int]) -> bool:
        """NowPlayingUpdate announced which artwork transfer this song uses.

        When the replacement is still pending the previous artwork is retained;
        when no artwork exists the neutral placeholder (None) is shown."""
        with self._lock:
            if not self._is_current_locked(token):
                return False
            if transfer_id is not None and not 0 <= transfer_id <= 255:
                return False
            if transfer_id == self._expected_id:
                return False
            self._expected_id = transfer_id
            if transfer_id is None:
                self._current_id = None
                self._current_image = None
            elif transfer_id in self._cache:
                self._current_id = transfer_id
                self._current_image = self._cache[transfer_id]
            # else: replacement pending — retain the current artwork.
            return True

    def deliver(self, token: Any, transfer_id: int, image: Optional[bytes]) -> bool:
        """Delivers the result of a completed transfer.

        `image` is the decoded artwork, or None for a confirmed failed/empty
        completion, which clears the stale image it owns. Unrelated transfer
        ids never touch the displayed cover, and malformed payloads are dropped
        without clearing anything."""
        with self._lock:
            if not self._is_current_locked(token):
                return False
            if not isinstance(transfer_id, int) or not 0 <= transfer_id <= 255:
                return False
            # Empty payloads are confirmed failures/placeholder, like DiPlay's
            # empty completions; they clear rather than being "malformed".
            payload = None if not image else bytes(image)
            if payload is not None and len(payload) > MAX_ARTWORK_BYTES:
                # Malformed: never clears the valid cover.
                return False

            self._cache.pop(transfer_id, None)
            self._cache[transfer_id] = payload
            while len(self._cache) > MAX_CACHED_ARTWORK:
                self._cache.popitem(last=False)

            if transfer_id != self._expected_id:
                # Unrelated transfer: cached for later, display untouched.
                return False
            self._current_id = transfer_id
            self._current_image = payload
            return True

    def confirm_failed(self, token: Any, transfer_id: int) -> bool:
        """Explicit confirmed-failure signal for a transfer (same effect as an
        empty completion): clears the stale image that transfer owned."""
        return self.deliver(token, transfer_id, None)

    # ── Display state ───────────────────────────────────────────────────────

    @property
    def expected_id(self) -> Optional[int]:
        with self._lock:
            return self._expected_id

    @property
    def has_artwork(self) -> bool:
        with self._lock:
            return self._current_image is not None

    @property
    def image(self) -> Optional[bytes]:
        """The artwork to display; None means show the neutral placeholder."""
        with self._lock:
            return self._current_image

    # ── Internal ────────────────────────────────────────────────────────────

    def _is_current_locked(self, token: Any) -> bool:
        return token is not None and token is self._session_token
