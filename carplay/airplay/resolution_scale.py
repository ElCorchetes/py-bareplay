"""
Custom resolution scaling (DiPlay 0.2.12, #179, #230).

Integer percentages run from 30% up to 160%, shared by the settings dialog and
any in-session control so the limits and labels always agree. The 160% endpoint
is labelled 160% (1.6x). Scaled sizes keep even dimensions as video decoders
require.

Enlarged requests (> 100%) are checked against the actual decoder limits: an
unsupported request saves 100% and carries a notice instead of bypassing the
checks. Legacy saved values remain compatible, and integer values survive
opening, saving and cancelling the settings menu.
"""

from typing import NamedTuple, Optional

MIN_PERCENT = 30
MAX_PERCENT = 160
DEFAULT_PERCENT = 100

# The H.264 decoder's actual frame ceiling: Level 6.2 MaxFS is 139264
# macroblocks (e.g. 8192x4320). Platforms with stricter decoders can pass a
# smaller limit explicitly.
H264_LEVEL_MAX_PIXELS = 139264 * 256


def max_decoder_pixels() -> int:
    """The pixel budget the H.264 decoder actually enforces."""
    return H264_LEVEL_MAX_PIXELS


def sanitize_percent(percent) -> int:
    """Integer percentages survive save/load/menu round trips; legacy values
    (floats, strings, out-of-range) are coerced into the shared 30..160 range."""
    try:
        value = int(round(float(percent)))
    except (TypeError, ValueError):
        value = DEFAULT_PERCENT
    return max(MIN_PERCENT, min(MAX_PERCENT, value))


def percent_label(percent) -> str:
    """Correct endpoint labeling: 160% is the 1.6x endpoint."""
    value = sanitize_percent(percent)
    return f"{value}% ({value / 100:g}x)"


def apply_percent(width: int, height: int, percent) -> tuple:
    """Scales the base resolution by an integer percentage.

    Arbitrary integer percentages retain the even dimensions video decoders
    require."""
    value = sanitize_percent(percent)
    if width <= 0 or height <= 0:
        raise ValueError("pixels must be positive")

    def scale(pixels: int) -> int:
        scaled = (pixels * value + 50) // 100
        scaled = max(scaled, 1)
        return scaled if scaled % 2 == 0 else scaled + 1

    return scale(width), scale(height)


def decoder_supports(width: int, height: int, max_pixels: Optional[int] = None) -> bool:
    """True when the actual decoder limits can serve this canvas."""
    if width <= 0 or height <= 0 or width % 2 or height % 2:
        return False
    limit = max_decoder_pixels() if max_pixels is None else max_pixels
    return width * height <= limit


class ResolutionDecision(NamedTuple):
    width: int
    height: int
    saved_percent: int
    notice: Optional[str]


def resolve_scale(base_width: int, base_height: int, percent, max_pixels: Optional[int] = None) -> ResolutionDecision:
    """
    Applies a requested scale to the base resolution.

    Enlarged requests (>100%) are checked against the actual decoder limits;
    unsupported enlarged requests save 100% and carry a notice.
    """
    value = sanitize_percent(percent)
    scaled_w, scaled_h = apply_percent(base_width, base_height, value)

    if value > DEFAULT_PERCENT and not decoder_supports(scaled_w, scaled_h, max_pixels):
        fallback_w, fallback_h = apply_percent(base_width, base_height, DEFAULT_PERCENT)
        notice = (
            f"Resolucion {value}% ({scaled_w}x{scaled_h}) no admitida por el decodificador: "
            f"se guarda {DEFAULT_PERCENT}% ({fallback_w}x{fallback_h})."
        )
        return ResolutionDecision(fallback_w, fallback_h, DEFAULT_PERCENT, notice)

    return ResolutionDecision(scaled_w, scaled_h, value, None)
