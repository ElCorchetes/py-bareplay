"""
Wi-Fi scan pause with durable recovery (DiPlay 0.2.12, #225).

On single-radio head units the periodic station scans take the radio off the
CarPlay channel and make the stream stutter. During eligible wireless sessions
(hotspot / Wi-Fi Direct) the scan pause disables those scans through a local
shell command; **Same LAN is excluded** because it needs normal station
connectivity.

Ported semantics (DiPlay `WifiScanPause` / `WifiScanPauseSession`):

- One serial writer owns controller leases; scans are restored only after the
  *last* lease ends, so an old controller's cleanup can never undo a newer
  scan pause.
- A durable recovery marker is committed *before* the disabling mutation: a
  lost shell reply or process death after a real mutation stays recoverable.
- Failed restores keep the marker and are retried, including when the app
  reopens.
- The framework/shell command is resolved fresh on every restore; when it
  cannot be resolved, scans are left alone (never replaying stale commands).
"""

import json
import os
import threading
from typing import Any, Callable, Optional

from carplay.utils import start_daemon_timer

# Wireless backends that may pause station scans.
ELIGIBLE_BACKENDS = frozenset({"hotspot", "wifi_direct"})
# Same LAN keeps normal station connectivity and is never paused.
SAME_LAN_BACKEND = "same_lan"


def eligible(backend: str) -> bool:
    """Same LAN is excluded to preserve station connectivity."""
    return backend in ELIGIBLE_BACKENDS


class WifiScanPauseJournal:
    """
    Durable recovery marker. A commit failure must not be papered over: the
    in-memory value only follows the durable one, so failed recovery-marker
    writes remain recoverable.
    """

    def __init__(self, initial_pending: bool, commit: Callable[[bool], bool]):
        self._pending = initial_pending
        self._commit = commit

    @property
    def pending(self) -> bool:
        return self._pending

    def save(self, value: bool) -> bool:
        committed = self._commit(value)
        if committed:
            self._pending = value
        return committed


class WifiScanPauseSession:
    """
    Process-wide pause state used by one serial writer; no restore can race a
    newer pause.
    """

    def __init__(
        self,
        transaction_code: Callable[[], Optional[int]],
        set_enabled: Callable[[int, bool], bool],
        load_journal: Callable[[], bool],
        save_journal: Callable[[bool], bool],
    ):
        self._transaction_code = transaction_code
        self._set_enabled = set_enabled
        self._load_journal = load_journal
        self._save_journal = save_journal
        self._owners: "set[Any]" = set()
        self._pause_confirmed = False

    def acquire(self, owner: Any, current: Callable[[], bool]) -> bool:
        if not current():
            return False
        self._owners.add(owner)
        if self._pause_confirmed:
            return True
        acquired = False
        try:
            code = self._transaction_code()
            if code is None:
                return False
            # Persist before the write: a lost shell reply or process death may
            # follow a real mutation.
            if not self._load_journal() and not self._save_journal(True):
                return False
            self._pause_confirmed = self._set_enabled(code, False)
            acquired = self._pause_confirmed and current()
        finally:
            if not acquired:
                self._owners.discard(owner)
        if acquired:
            return True
        self.recover()
        return False

    def release(self, owner: Any) -> bool:
        self._owners.discard(owner)
        return self.recover()

    def recover(self) -> bool:
        if self._owners:
            # A live pause belongs to a newer session: never undo it.
            return True
        self._pause_confirmed = False
        if not self._load_journal():
            return True
        # Always resolve the current command; never replay a stale one.
        code = self._transaction_code()
        if code is None:
            return False
        if not self._set_enabled(code, True):
            return False
        return self._save_journal(False)

    def recovery_pending(self) -> bool:
        return not self._owners and self._load_journal()


class WifiScanPauseController:
    """
    Serial controller shared across full controller rebuilds, including delayed
    restore retries (one writer; a lock stands in for DiPlay's single worker).
    """

    RETRY_SECONDS = 30.0

    def __init__(
        self,
        journal_path: str,
        transaction_code: Callable[[], Optional[int]],
        set_enabled: Callable[[int, bool], bool],
        schedule_retry: Optional[Callable[[float, Callable[[], None]], None]] = None,
    ):
        self._lock = threading.RLock()
        self._journal_path = journal_path
        self._schedule_retry = schedule_retry or start_daemon_timer
        self._retry_scheduled = False
        self.session = WifiScanPauseSession(
            transaction_code=transaction_code,
            set_enabled=set_enabled,
            load_journal=self._load_journal,
            save_journal=self._save_journal,
        )

    # ── Durable marker ──────────────────────────────────────────────────────

    def _load_journal(self) -> bool:
        try:
            with open(self._journal_path, "r", encoding="utf-8") as f:
                return bool(json.load(f).get("restore_pending", False))
        except Exception:
            return False

    def _save_journal(self, pending: bool) -> bool:
        try:
            os.makedirs(os.path.dirname(self._journal_path) or ".", exist_ok=True)
            with open(self._journal_path, "w", encoding="utf-8") as f:
                json.dump({"restore_pending": bool(pending)}, f)
            return True
        except Exception:
            return False

    # ── Leases ──────────────────────────────────────────────────────────────

    def pause(self, owner: Any, current: Optional[Callable[[], bool]] = None) -> bool:
        with self._lock:
            result = self.session.acquire(owner, current or (lambda: True))
            self._after_action_locked()
            return result

    def release(self, owner: Any) -> bool:
        with self._lock:
            result = self.session.release(owner)
            self._after_action_locked()
            return result

    def recover(self) -> bool:
        with self._lock:
            result = self.session.recover()
            self._after_action_locked()
            return result

    def recover_on_startup(self) -> bool:
        """Failed restoration from a previous run is recovered when the app
        reopens."""
        return self.recover()

    def recovery_pending(self) -> bool:
        with self._lock:
            return self.session.recovery_pending()

    def _after_action_locked(self) -> None:
        if self.session.recovery_pending():
            if not self._retry_scheduled:
                self._retry_scheduled = True
                self._schedule_retry(self.RETRY_SECONDS, self._retry_recover)
        else:
            self._retry_scheduled = False

    def _retry_recover(self) -> None:
        with self._lock:
            self._retry_scheduled = False
        self.recover()
