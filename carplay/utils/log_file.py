"""Console log file mirror with size-free startup rotation.

Every line written to ``sys.stdout``/``sys.stderr`` is copied to a fresh file
under ``data/logs/`` (``CARPLAY_DATA_DIR`` respected). At most
``MAX_LOG_FILES`` plain-text files are kept: older ones are compressed with
zstd (level 3) and the oldest ``.log.zst`` files are deleted beyond
``MAX_COMPRESSED_FILES``. Write failures never stop the app.
"""

import os
import shutil
import sys
import threading
import time
from typing import Optional

from carplay.utils.paths import DATA_DIR

LOG_DIR = os.path.join(DATA_DIR, "logs")
MAX_LOG_FILES = 2
MAX_COMPRESSED_FILES = 5
COMPRESSION_LEVEL = 3
_PREFIX = "carplay-"
_SUFFIX = ".log"
_COMPRESSED_SUFFIX = ".log.zst"


class _LogFile:
    """Thread-safe append handle for the active log file."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._fh = open(path, "a", encoding="utf-8", errors="replace")

    def write(self, text: str):
        if not text:
            return
        with self._lock:
            try:
                self._fh.write(text)
                self._fh.flush()
            except Exception:
                pass

    def close(self):
        with self._lock:
            try:
                self._fh.close()
            except Exception:
                pass


class _TeeStream:
    """Wraps a text stream and copies every write into the log file."""

    def __init__(self, wrapped, log_file: _LogFile):
        self._wrapped = wrapped
        self._log_file = log_file

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        result = self._wrapped.write(text)
        self._log_file.write(text)
        return result

    def flush(self):
        self._wrapped.flush()
        with self._log_file._lock:
            try:
                self._log_file._fh.flush()
            except Exception:
                pass

    def isatty(self):
        return bool(getattr(self._wrapped, "isatty", lambda: False)())

    def fileno(self):
        return self._wrapped.fileno()

    def writable(self):
        return True

    def readable(self):
        return False

    def seekable(self):
        return False

    @property
    def closed(self):
        return bool(getattr(self._wrapped, "closed", False))

    @property
    def encoding(self):
        return getattr(self._wrapped, "encoding", "utf-8")

    @property
    def errors(self):
        return getattr(self._wrapped, "errors", "replace")

    def reconfigure(self, **kwargs):
        reconfigure = getattr(self._wrapped, "reconfigure", None)
        if callable(reconfigure):
            return reconfigure(**kwargs)
        return None

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


_ACTIVE_LOG: Optional[_LogFile] = None
_INSTALL_LOCK = threading.Lock()


def _existing_logs(log_dir: str) -> list[str]:
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    files = [
        name
        for name in names
        if name.startswith(_PREFIX) and name.endswith(_SUFFIX)
    ]
    files.sort()
    return [os.path.join(log_dir, name) for name in files]


def _existing_compressed(log_dir: str) -> list[str]:
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    files = [
        name
        for name in names
        if name.startswith(_PREFIX) and name.endswith(_COMPRESSED_SUFFIX)
    ]
    files.sort()
    return [os.path.join(log_dir, name) for name in files]


def _compress_log(path: str) -> None:
    """Compresses one plain log to ``<name>.zst`` at zstd level 3."""
    import zstandard

    dest = path[: -len(_SUFFIX)] + _COMPRESSED_SUFFIX
    tmp = dest + ".tmp"
    try:
        compressor = zstandard.ZstdCompressor(level=COMPRESSION_LEVEL)
        with open(path, "rb") as src, open(tmp, "wb") as out:
            with compressor.stream_writer(out) as writer:
                shutil.copyfileobj(src, writer)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    try:
        os.remove(path)
    except OSError:
        pass


def rotate_logs(
    log_dir: str = LOG_DIR,
    max_files: int = MAX_LOG_FILES,
    max_compressed: int = MAX_COMPRESSED_FILES,
) -> None:
    """Makes room for one new plain log and prunes old compressed logs.

    Keeps at most ``max_files - 1`` plain logs; older ones are compressed.
    If compression is not available, the oldest plain log is deleted instead.
    """
    plain = _existing_logs(log_dir)
    keep_plain = max(0, max_files - 1)
    for path in plain[: max(0, len(plain) - keep_plain)]:
        try:
            _compress_log(path)
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
    compressed = _existing_compressed(log_dir)
    while len(compressed) > max_compressed:
        oldest = compressed.pop(0)
        try:
            os.remove(oldest)
        except OSError:
            break


def install_log_file(
    log_dir: str = LOG_DIR,
    max_files: int = MAX_LOG_FILES,
    max_compressed: int = MAX_COMPRESSED_FILES,
) -> Optional[str]:
    """Starts a new log file and mirrors stdout/stderr into it.

    Returns the new log file path, or None when the log cannot be created.
    Idempotent: a second call keeps the active log file.
    """
    global _ACTIVE_LOG
    with _INSTALL_LOCK:
        if _ACTIVE_LOG is not None:
            return _ACTIVE_LOG.path
        try:
            os.makedirs(log_dir, exist_ok=True)
            rotate_logs(log_dir, max_files, max_compressed)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = os.path.join(log_dir, f"{_PREFIX}{stamp}{_SUFFIX}")
            # Two launches in the same second must not share a file.
            counter = 1
            while os.path.exists(path):
                path = os.path.join(
                    log_dir, f"{_PREFIX}{stamp}-{counter}{_SUFFIX}"
                )
                counter += 1
            log_file = _LogFile(path)
        except Exception:
            return None
        _ACTIVE_LOG = log_file
        log_file.write(
            f"===== CarPlay log started {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n"
        )
        for name in ("stdout", "stderr"):
            stream = getattr(sys, name, None)
            if stream is not None and not isinstance(stream, _TeeStream):
                setattr(sys, name, _TeeStream(stream, log_file))
        return path
