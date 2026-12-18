"""
Shared UI geometry helpers.

`fit_card_rect` keeps preparation/standby content inside short landscape
screens (DiPlay 0.2.12, #181): the card shrinks to the available area instead
of overflowing a compact multi-window layout.
"""

from PyQt6.QtCore import QRect


def fit_video_rect(
    width: int, height: int, image_width: int, image_height: int, mode: str = "fit"
) -> QRect:
    """Rect where an image is painted inside the canvas.

    ``fit`` letterboxes it keeping the source aspect ratio; ``fill`` stretches
    it over the whole canvas. Shared by the main and map canvases.
    """
    if width <= 0 or height <= 0:
        return QRect()
    if mode == "fill" or image_width <= 0 or image_height <= 0:
        return QRect(0, 0, width, height)
    scale = min(width / image_width, height / image_height)
    target_w = int(image_width * scale)
    target_h = int(image_height * scale)
    return QRect((width - target_w) // 2, (height - target_h) // 2, target_w, target_h)


def fit_card_rect(width: int, height: int, max_width: int, max_height: int, margin: int = 20) -> QRect:
    """Centers a card of at most (max_width, max_height) inside the widget,
    shrinking it when the screen is smaller than the preferred content."""
    available_w = max(width - margin, 1)
    available_h = max(height - margin, 1)
    card_w = max(min(max_width, available_w), 1)
    card_h = max(min(max_height, available_h), 1)
    cx = (width - card_w) // 2
    cy = (height - card_h) // 2
    return QRect(cx, cy, card_w, card_h)
