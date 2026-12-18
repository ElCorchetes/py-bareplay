"""
Active transport ownership (DiPlay 0.2.12, #194).

One iAP2 session transport is active at a time. Attaching a bridge (USB NCM
bridge, Bluetooth RFCOMM) may *start* a transport only when none is active;
bridge attachment can never switch or replace the active transport.
"""

import threading
from typing import Any, Optional


class TransportOwnership:
    def __init__(self):
        self._lock = threading.Lock()
        self._transport: Optional[str] = None
        self._token: Optional[Any] = None

    def acquire(self, transport: str, token: Any) -> bool:
        """Claims the active transport for `token`.

        Returns False when a different session already owns a transport: the
        attachment is ignored instead of switching the active transport."""
        if token is None:
            return False
        with self._lock:
            if self._token is None:
                self._transport = transport
                self._token = token
                return True
            if self._token is token:
                self._transport = transport
                return True
            return False

    def release(self, token: Any) -> None:
        with self._lock:
            if self._token is token:
                self._token = None
                self._transport = None

    def active_transport(self) -> Optional[str]:
        with self._lock:
            return self._transport
