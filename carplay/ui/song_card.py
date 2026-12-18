"""
Cluster song-card display window (DiPlay 0.2.12, #215).

The cluster/dashboard song card shows a new title/artist for a short window and
then clears. Stale timers must never clear or recreate newer content:

- Every song window owns a generation token; an expired timer only clears the
  card if it still owns the current generation.
- Duplicate metadata does not restart the window, and play/pause alone never
  does either.
- Settings changes, session end and newer song windows invalidate stale timers,
  so an earlier timer cannot clear or recreate a newer card.
"""

import threading
from typing import Callable, Optional, Tuple

from carplay.utils import start_daemon_timer


class SongCardController:
    """Generation-guarded on-change song card (no Qt dependencies)."""

    #: How long a new song stays on the card before it clears (DiPlay: 5 s).
    SHOW_SECONDS = 5.0

    def __init__(
        self,
        on_show: Optional[Callable[[str, Optional[str]], None]] = None,
        on_clear: Optional[Callable[[], None]] = None,
        schedule: Optional[Callable[[float, Callable[[], None]], None]] = None,
    ):
        self.on_show = on_show
        self.on_clear = on_clear
        # Injectable scheduler keeps tests deterministic.
        self._schedule = schedule or start_daemon_timer

        self._lock = threading.Lock()
        self._generation = 0
        self._shown: Optional[Tuple[str, Optional[str]]] = None

    @property
    def current(self) -> Optional[Tuple[str, Optional[str]]]:
        with self._lock:
            return self._shown

    def show_song(self, title: str, artist: Optional[str]) -> bool:
        """Starts a new song window. Returns False for duplicate metadata or
        empty titles (which only invalidate)."""
        if not title:
            self.invalidate()
            return False
        entry = (title, artist)
        with self._lock:
            if self._shown == entry:
                # Duplicate metadata must not restart the window.
                return False
            return self._begin_locked(entry)

    def note_playback_change(self) -> None:
        """Play/pause alone never restarts or recreates the window."""
        return

    def _begin_locked(self, entry: Tuple[str, Optional[str]]) -> bool:
        self._generation += 1
        generation = self._generation
        self._shown = entry
        self._schedule(self.SHOW_SECONDS, lambda: self._expire(generation))
        show = self.on_show
        if show:
            show(entry[0], entry[1])
        return True

    def _expire(self, generation: int) -> None:
        """Timer callback: only clears the card it still owns."""
        with self._lock:
            if generation != self._generation:
                # An old song's timer fired after newer content arrived:
                # it may neither clear nor recreate the newer card.
                return
            self._shown = None
            clear = self.on_clear
        if clear:
            clear()

    def invalidate(self) -> None:
        """Settings changes / session end: cancel the window and its timer."""
        with self._lock:
            self._generation += 1
            self._shown = None
            clear = self.on_clear
        if clear:
            clear()
