"""Frame bridge between the decoder threads and the Qt GUI thread.

The H.264 decoder runs off the GUI thread, so the (expensive) YUV->RGB
conversion and QImage wrapping happen here, in the decoder thread. The GUI
only pops the already-converted image.
"""

import threading
import time
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QImage


class FrameBridge(QObject):
    """Decoupled frame bridge: converts video frames to QImage off the GUI thread."""

    frame_ready = pyqtSignal()
    status_changed = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._latest_qimg: Optional[QImage] = None
        self._pending_since = 0.0

    def push_frame(self, av_frame):
        """Immediately buffers and converts the frame in the decoder background thread."""
        try:
            frame = av_frame
            if hasattr(frame, "to_software_frame"):
                try:
                    frame = frame.to_software_frame()
                except Exception:
                    pass
            if getattr(frame.format, "name", "") != "rgb24":
                img_rgb = frame.to_rgb()
            else:
                img_rgb = frame
            w = img_rgb.width
            h = img_rgb.height
            plane = img_rgb.planes[0]

            # QImage does not copy a buffer it is handed. This pin owns the
            # RGB buffer: the decoder frame, its plane and the view stay alive
            # until the canvas drops this QImage after repainting. Nothing may
            # reuse the frame once push_frame returns.
            try:
                view = memoryview(plane)
                qimg = QImage(view, w, h, plane.line_size, QImage.Format.Format_RGB888)
            except (TypeError, BufferError):
                # PyQt builds without the buffer-protocol overload: copy once.
                view = bytes(plane)
                qimg = QImage(view, w, h, plane.line_size, QImage.Format.Format_RGB888)
            qimg._pinned_source = (img_rgb, plane, view)
        except Exception:
            return

        with self._lock:
            stuck = self._latest_qimg is not None and (time.monotonic() - self._pending_since) > 0.2
            emit_needed = (self._latest_qimg is None) or stuck
            self._latest_qimg = qimg
            if emit_needed:
                self._pending_since = time.monotonic()
        # Never emit while holding the lock: a direct connection would deadlock.
        if emit_needed:
            self.frame_ready.emit()

    def pop_frame(self) -> Optional[QImage]:
        """Pops the pre-converted QImage without doing any CPU work on the main thread."""
        with self._lock:
            qimg = self._latest_qimg
            self._latest_qimg = None
        return qimg
