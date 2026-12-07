import math
import time

from screens import radar
from screens.base import Screen, load_font
from screens.sky import PASS_EL, SkyTracker

# The sky is an ellipse filling the whole display (horizon = rim, zenith = centre)
_CX, _CY, _RX, _RY = 64, 32, 63, 31
_SWEEP_DEG_PER_S = 90  # one turn every 4 seconds
_INFO_SWITCH_S = 3  # seconds each bright object is named on the map


def _polar(az: float, el: float) -> tuple[float, float]:
    """Azimuth/elevation (degrees) -> pixel; horizon at the rim, zenith at centre."""
    r = (90 - el) / 90
    a = math.radians(az)
    return _CX + _RX * r * math.sin(a), _CY - _RY * r * math.cos(a)


def _fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "--"
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))}m"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


def _fmt_countdown(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    mins = seconds // 60
    if mins < 60:
        return f"{mins}m"
    return f"{mins // 60}h{mins % 60:02d}"


class SatellitesScreen(Screen):
    name = "satellites"
    live = True
    frame_interval = 0.05  # smooth sweep line

    def __init__(self, lat: float, lon: float, min_elevation: int = 30):
        self.min_elevation = min_elevation
        self.tracker = SkyTracker(lat, lon, min_elevation)
        self.f10 = load_font("FreePixel.ttf", 10)
        self._visit_start = 0.0  # when the screen last came up (labels start at the first object)
        self._last_draw = -1e9
        self._sweep_line = radar.Sweep(
            _SWEEP_DEG_PER_S, self.frame_interval, _CX, _CY, _RX, _RY
        )

    def prefetch(self):
        self.tracker.refresh()

    # -- helpers --

    def _tbox(self, draw, x, y, text, right=None):
        """Text on a black backing, so it stays readable over the sky and rim."""
        w = draw.textlength(text, font=self.f10)
        if right is not None:  # right-align to this x
            x = right - w
        draw.rectangle([x - 1, y, x + w + 1, y + 8], fill="black")
        draw.text((x, y), text, font=self.f10, fill="white")

    def _frame(self, draw):
        draw.ellipse([_CX - _RX, _CY - _RY, _CX + _RX, _CY + _RY], outline="white")
        for a in range(0, 360, 8):  # dotted ring at the counting threshold
            draw.point(radar.snap(*_polar(a, self.min_elevation)), fill="white")

    def _sweep(self, draw):
        self._sweep_line.draw(draw)

    # -- screens --

    def _draw_offline(self, draw, height):
        tracker = self.tracker
        self._frame(draw)
        self._sweep(draw)
        draw.line([_CX - 3, _CY, _CX + 3, _CY], fill="white")  # empty sky: crosshair
        draw.line([_CX, _CY - 3, _CX, _CY + 3], fill="white")

        loading = not tracker.attempted
        self._tbox(draw, 1, 0, "Loading" if loading else "No signal")
        self._tbox(draw, 1, height - 9, f"orbit {_fmt_age(tracker.orbit_age())}")
        self._tbox(draw, 0, height - 9, f"retry {_fmt_age(tracker.retry_in())}", right=126)

    def _draw_radar(self, draw, height):
        sky = self.tracker.sky()
        self._frame(draw)
        self._sweep(draw)

        for az, el in sky.starlink:  # 2x2 squares
            x, y = radar.snap(*_polar(az, el))
            draw.rectangle([x, y, x + 1, y + 1], fill="white")
        shown = self._shown_item(sky)
        for i, (az, el, _) in enumerate(sky.bright):  # hollow 5x5 boxes
            x, y = radar.snap(*_polar(az, el))
            draw.rectangle([x - 3, y - 3, x + 3, y + 3], fill="black")
            draw.rectangle([x - 2, y - 2, x + 2, y + 2], outline="white")
            if shown == i:  # the one named on the map: dot inside its box
                draw.rectangle([x - 1, y - 1, x + 1, y + 1], fill="white")
        for pos in sky.stations.values():
            if pos is None:
                continue
            x, y = radar.snap(*_polar(*pos))
            draw.rectangle([x - 4, y - 4, x + 4, y + 4], fill="black")
            draw.line([x - 4, y, x + 4, y], fill="white")  # plus
            draw.line([x, y - 4, x, y + 4], fill="white")
        if shown is not None:
            self._draw_name(draw, sky, shown, height)

        self._tbox(draw, 1, 0, f"SL {len(sky.starlink)}")
        self._tbox(draw, 0, 0, f"BR {len(sky.bright)}", right=126)
        self._draw_station(draw, sky, height)

    def _shown_item(self, sky) -> int | None:
        """Index of the bright object named on the map now, cycling through all."""
        if not sky.bright:
            return None
        elapsed = time.monotonic() - self._visit_start
        return int(elapsed / _INFO_SWITCH_S) % len(sky.bright)

    def _draw_name(self, draw, sky, i, height):
        az, el, name = sky.bright[i]
        x, y = radar.snap(*_polar(az, el))
        w = draw.textlength(name, font=self.f10)
        lx = x + 6 if x < 64 else x - 6 - w  # on the side with more room
        lx = max(1, min(126 - w, lx))
        self._tbox(draw, lx, max(0, min(height - 9, y - 4)), name)

    def _draw_station(self, draw, sky, height):
        """ISS countdown (bottom-left) and pass time / elevation (bottom-right)."""
        if "ISS" not in sky.stations:
            return
        y = height - 9
        pos = sky.stations["ISS"]
        pass_ = self.tracker.next_pass("ISS")
        if pos is not None and pos[1] >= PASS_EL:
            left, right = "ISS NOW", f"{int(pos[1])}°"
        elif pass_ is not None:
            left = "ISS " + _fmt_countdown(pass_.start - time.time())
            right = time.strftime("%H:%M", time.localtime(pass_.start))
        else:
            left, right = "ISS --", ""
        self._tbox(draw, 1, y, left)
        if right:
            self._tbox(draw, 0, y, right, right=126)

    def draw(self, draw, width, height):
        now = time.monotonic()
        if now - self._last_draw > 1.0:  # not drawn for a while: a new visit
            self._visit_start = now
        self._last_draw = now
        if self.tracker.usable():
            self._draw_radar(draw, height)
        else:
            self._draw_offline(draw, height)
