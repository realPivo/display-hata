import math
import time

from screens.base import Screen, load_font
from screens.sky import PASS_EL, SkyTracker

# Sky radar geometry (left 56x56 px of the display)
_CX, _CY, _R = 28, 32, 27
_PANEL_X = 63  # left edge of the text panel
_SWEEP_DEG_PER_S = 90  # one turn every 4 seconds
_STATION_SWITCH_S = 3  # seconds each station is shown in the info block


def _polar(az: float, el: float) -> tuple[float, float]:
    """Azimuth/elevation (degrees) -> pixel; horizon at the rim, zenith at centre."""
    rr = _R * (90 - el) / 90
    a = math.radians(az)
    return _CX + rr * math.sin(a), _CY - rr * math.cos(a)


def _fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "--"
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))}m"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


class SatellitesScreen(Screen):
    name = "satellites"
    live = True
    frame_interval = 0.1  # smooth sweep line

    def __init__(self, lat: float, lon: float, min_elevation: int = 30):
        self.min_elevation = min_elevation
        self.tracker = SkyTracker(lat, lon, min_elevation)
        self.f10 = load_font("FreePixel.ttf", 10)
        self.f11 = load_font("FreePixel.ttf", 11)
        self.f14 = load_font("FreePixel.ttf", 14)
        self.f22 = load_font("FreePixel.ttf", 22)

    def prefetch(self):
        self.tracker.refresh()

    # -- helpers --

    def _text(self, draw, x, y, text, font, right=None):
        if right is not None:  # right-align to this x
            x = right - draw.textlength(text, font=font)
        draw.text((x, y), text, font=font, fill="white")

    def _frame(self, draw, height):
        draw.ellipse([_CX - _R, _CY - _R, _CX + _R, _CY + _R], outline="white")
        for a in range(0, 360, 10):  # dotted ring at the counting threshold
            draw.point(_polar(a, self.min_elevation), fill="white")
        draw.line([_PANEL_X - 3, 2, _PANEL_X - 3, height - 3], fill="white")

    def _sweep(self, draw):
        a = math.radians((time.monotonic() * _SWEEP_DEG_PER_S) % 360)
        draw.line(
            [_CX, _CY, _CX + _R * math.sin(a), _CY - _R * math.cos(a)], fill="white"
        )

    def _divider(self, draw, y):
        for x in range(_PANEL_X, 127, 3):
            draw.point((x, y), fill="white")

    # -- screens --

    def _draw_offline(self, draw, height):
        tracker = self.tracker
        self._frame(draw, height)
        self._sweep(draw)
        draw.line([_CX - 3, _CY, _CX + 3, _CY], fill="white")  # empty sky: crosshair
        draw.line([_CX, _CY - 3, _CX, _CY + 3], fill="white")

        loading = not tracker.attempted
        self._text(draw, _PANEL_X, 3, "Loading" if loading else "No signal", self.f11)
        self._divider(draw, 17)
        self._text(draw, _PANEL_X, 22, "orbit age", self.f10)
        self._text(draw, 0, 22, _fmt_age(tracker.orbit_age()), self.f10, right=124)
        self._text(draw, _PANEL_X, 35, "retry", self.f10)
        self._text(draw, 0, 35, _fmt_age(tracker.retry_in()), self.f10, right=124)
        self._text(draw, _PANEL_X, 51, "fetching" if loading else "offline", self.f10)

    def _draw_radar(self, draw, height):
        sky = self.tracker.sky()
        self._frame(draw, height)
        self._sweep(draw)

        for az, el in sky.starlink:  # 2x2 squares
            x, y = _polar(az, el)
            x, y = int(x), int(y)
            draw.rectangle([x, y, x + 1, y + 1], fill="white")
        for az, el in sky.bright:  # hollow 5x5 boxes
            x, y = _polar(az, el)
            draw.rectangle([x - 3, y - 3, x + 3, y + 3], fill="black")
            draw.rectangle([x - 2, y - 2, x + 2, y + 2], outline="white")
        for label, pos in sky.stations.items():
            if pos is None:
                continue
            x, y = _polar(*pos)
            draw.rectangle([x - 4, y - 4, x + 4, y + 4], fill="black")
            if label == "ISS":  # plus
                draw.line([x - 4, y, x + 4, y], fill="white")
                draw.line([x, y - 4, x, y + 4], fill="white")
            else:  # Tiangong: X
                draw.line([x - 3, y - 3, x + 3, y + 3], fill="white")
                draw.line([x - 3, y + 3, x + 3, y - 3], fill="white")

        for label, count, y in (
            ("Starlink", sky.n_starlink, 2),
            ("Bright", sky.n_bright, 15),
        ):
            self._text(draw, _PANEL_X, y + 2, label, self.f11)
            self._text(draw, 0, y, str(count), self.f14, right=126)
        self._divider(draw, 30)
        self._draw_station(draw, sky)

    def _draw_station(self, draw, sky):
        labels = list(sky.stations)
        if not labels:
            return
        label = labels[int(time.monotonic() / _STATION_SWITCH_S) % len(labels)]
        pos = sky.stations[label]
        pass_ = self.tracker.next_pass(label)
        if pos is not None and pos[1] >= PASS_EL:
            rel, big = "NOW", f"{int(pos[1])}°"
        elif pass_ is not None:
            mins = max(0, int((pass_.start - time.time()) // 60))
            h, m = divmod(mins, 60)
            rel = f"{h}h{m:02d}" if h else f"{m}m"
            big = time.strftime("%H:%M", time.localtime(pass_.start))
        else:
            rel, big = "--", "--:--"
        self._text(draw, _PANEL_X, 34, label, self.f10)
        self._text(draw, 0, 34, rel, self.f10, right=125)
        w = draw.textlength(big, font=self.f22)
        self._text(draw, _PANEL_X + (64 - w) / 2, 43, big, self.f22)

    def draw(self, draw, width, height):
        if self.tracker.usable():
            self._draw_radar(draw, height)
        else:
            self._draw_offline(draw, height)
