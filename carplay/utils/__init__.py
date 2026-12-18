"""Cross-platform utility helpers (Linux + Windows)."""

import threading
from typing import Callable

from . import platform as _platform

__all__ = ["start_daemon_timer", *(name for name in dir(_platform) if not name.startswith("_"))]
globals().update({name: getattr(_platform, name) for name in __all__[1:]})


def start_daemon_timer(delay: float, callback: Callable[[], None]) -> None:
    """Runs `callback` after `delay` seconds on a daemon thread."""
    timer = threading.Timer(delay, callback)
    timer.daemon = True
    timer.start()
