"""Shared drawing for the radar screens (adsb, satellites).

On a 1-bit display, shapes drawn at fractional positions change their pixels as
they move, which reads as jitter. Everything here is precomputed once and drawn
at whole-pixel positions, so a shape looks the same wherever it is.
"""

import math

# Radar geometry (left 56x56 px of the display)
CX, CY, R = 28, 32, 27

HEADING_STEP = 15  # degrees; arrows point in 24 directions


class Sweep:
    """Radar scan line that turns by the same angle every frame.

    Stepping per frame (not per clock tick) keeps the motion even when a frame
    runs late: the line just holds a moment longer instead of jumping ahead.
    """

    def __init__(self, deg_per_s: float, frame_interval: float,
                 cx: float = CX, cy: float = CY, rx: float = R, ry: float = R):
        steps = max(8, round(360 / (deg_per_s * frame_interval)))
        self._centre = (round(cx), round(cy))
        self._tips = [
            (round(cx + rx * math.sin(a)), round(cy - ry * math.cos(a)))
            for a in (2 * math.pi * i / steps for i in range(steps))
        ]
        self._i = 0

    def draw(self, draw) -> None:
        draw.line([self._centre, self._tips[self._i]], fill="white")
        self._i = (self._i + 1) % len(self._tips)


def _heading_index(track: float) -> int:
    return round(track / HEADING_STEP) % (360 // HEADING_STEP)


def _offset(ang: float, r: float) -> tuple[int, int]:
    a = math.radians(ang)
    return round(r * math.sin(a)), round(-r * math.cos(a))


def _arrow_shape(trk: float, size: float) -> list[tuple[int, int]]:
    return [
        _offset(trk, size),
        _offset(trk + 140, size * 0.85),
        _offset(trk + 180, size * 0.2),
        _offset(trk - 140, size * 0.85),
    ]


_HEADINGS = [i * HEADING_STEP for i in range(360 // HEADING_STEP)]
_ARROWS = [_arrow_shape(t, 3.5) for t in _HEADINGS]
# Dotted trail behind the arrow: three dots, 2.6 px apart
_TRAILS = [[_offset(t + 180, 2.6 * k + 1.5) for k in range(1, 4)] for t in _HEADINGS]
_TICKS = [_offset(t, 2) for t in _HEADINGS]  # heading pixel of a busy-sky dot


def snap(x: float, y: float) -> tuple[int, int]:
    return round(x), round(y)


def arrow(draw, x: int, y: int, track: float) -> None:
    draw.polygon([(x + dx, y + dy) for dx, dy in _ARROWS[_heading_index(track)]], fill="white")


def trail(draw, x: int, y: int, track: float) -> None:
    for dx, dy in _TRAILS[_heading_index(track)]:
        tx, ty = x + dx, y + dy
        if math.hypot(tx - CX, ty - CY) < R - 1:
            draw.point((tx, ty), fill="white")


def tick(x: int, y: int, track: float) -> tuple[int, int]:
    dx, dy = _TICKS[_heading_index(track)]
    return x + dx, y + dy
