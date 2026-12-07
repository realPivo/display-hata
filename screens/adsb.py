import math
import threading
import time
from dataclasses import dataclass

import httpx

from screens import radar
from screens.base import Screen, load_font

PROVIDERS = [
    {
        "name": "adsb.lol",
        "url": "https://api.adsb.lol/v2/lat/{lat}/lon/{lon}/dist/{dist_nm}",
        "key": "ac",
    },
    {
        "name": "adsb.fi",
        "url": "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{dist_nm}",
        "key": "aircraft",
    },
]

HTTP_TIMEOUT = 6
KM_PER_DEG = 111.32
FT_TO_M = 0.3048
KT_TO_KMH = 1.852
GROUND_ALT_M = 50  # below this altitude an aircraft counts as on the ground
GROUND_SPEED_KMH = 50  # slower than this too (taxiing, parked)

# Tilted ground plane: the map is an ellipse seen at a low angle, and every aircraft
# floats above its ground position on a stalk as tall as its altitude.
_GX, _GY, _GRX, _GRY = 64, 44, 62, 13  # ground ellipse centre and radii
_LIFT_DEFAULT = 2.3  # stalk height per km of altitude before the first fit
_LIFT_MIN, _LIFT_MAX = 1.0, 40.0  # the scale is fitted to the tallest plane within these
_TOP_MARGIN = 9  # rows kept free above the highest aircraft
_LIFT_EASE = 0.12  # share of the gap to the fitted scale closed per frame
_HEADING_SQUASH = 0.45  # north-south foreshortening applied to heading arrows
_LEVEL_FPM = 300  # vertical rate beyond which an aircraft counts as climbing / descending
_ICONS = {  # tiny corner icons ('#' = lit pixel)
    "plane": [  # nose right
        "....#.......", "....##......", ".#..####....", "###########.",
        ".#..####....", "....##......", "....#.......",
    ],
    "speed": ["#..#....", ".#..#...", "..#..#..", "...#..#.", "..#..#..", ".#..#...", "#..#...."],
    "updown": ["..#..", ".###.", "#.#.#", "..#..", "#.#.#", ".###.", "..#.."],
    "up": ["...#...", "..###..", ".#####.", "#######"],
    "down": ["#######", ".#####.", "..###..", "...#..."],
    "level": ["#######", ".......", "#######"],
}
_INFO_SWITCH_S = 3  # seconds each info item is shown
_SWEEP_DEG_PER_S = 90  # radar scan line: one turn every 4 seconds


@dataclass
class Aircraft:
    hex: str
    callsign: str
    type: str
    east: float  # km east of the city at fetch time (+ seen_pos already applied)
    north: float  # km north of the city at fetch time
    alt_m: float | None
    on_ground: bool
    gs_kmh: float | None
    track: float | None
    fetched_at: float  # wall clock
    vs_fpm: float | None = None  # vertical rate, feet per minute (+ = climbing)


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _parse(ac: dict, lat0: float, lon0: float, fetched_at: float) -> Aircraft | None:
    lat, lon = _num(ac.get("lat")), _num(ac.get("lon"))
    hex_code = ac.get("hex")
    if lat is None or lon is None or not hex_code:
        return None
    alt = ac.get("alt_baro")
    on_ground = alt == "ground"
    alt_ft = 0 if on_ground else _num(alt)
    if alt_ft is None:
        alt_ft = _num(ac.get("alt_geom"))
    gs = _num(ac.get("gs"))
    # Parked/taxiing traffic often reports a barometric altitude (even negative)
    # instead of "ground": treat very low or very slow aircraft as on the ground.
    if (alt_ft is not None and alt_ft * FT_TO_M < GROUND_ALT_M) or (
        gs is not None and gs * KT_TO_KMH < GROUND_SPEED_KMH
    ):
        on_ground = True
    vs = _num(ac.get("baro_rate"))
    if vs is None:
        vs = _num(ac.get("geom_rate"))
    callsign =(ac.get("flight") or "").strip() or (ac.get("r") or "").strip() or hex_code
    return Aircraft(
        hex=hex_code,
        callsign=callsign,
        type=(ac.get("t") or "").strip(),
        east=(lon - lon0) * KM_PER_DEG * math.cos(math.radians(lat0)),
        north=(lat - lat0) * KM_PER_DEG,
        alt_m=None if alt_ft is None else alt_ft * FT_TO_M,
        on_ground=on_ground,
        gs_kmh=None if gs is None else gs * KT_TO_KMH,
        track=_num(ac.get("track")),
        vs_fpm=vs,
        # seen_pos = seconds since the position was last updated
        fetched_at=fetched_at - (_num(ac.get("seen_pos")) or 0),
    )


def _fetch_aircraft(lat: float, lon: float, dist_nm: int) -> list[Aircraft] | None:
    """Fetch from both providers, dedupe by hex. None if every provider failed."""
    seen: dict[str, Aircraft] = {}
    ok = False
    for provider in PROVIDERS:
        url = provider["url"].format(lat=lat, lon=lon, dist_nm=dist_nm)
        try:
            resp = httpx.get(url, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            items = resp.json().get(provider["key"]) or []
            ok = True
        except Exception:
            continue
        now = time.time()
        for raw in items:
            a = _parse(raw, lat, lon, now)
            if a is not None and a.hex not in seen:
                seen[a.hex] = a
    return list(seen.values()) if ok else None


def _fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "--"
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))}m"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


@dataclass
class _View:
    """An aircraft at the current moment (dead-reckoned)."""

    ac: Aircraft
    east: float
    north: float
    dist: float
    brg: float


class AdsbScreen(Screen):
    name = "adsb"
    live = True
    frame_interval = 0.05

    # Overhead alert: any airborne aircraft closer than this (km), at any altitude
    ALERT_DIST_KM = 5

    REFRESH_S = 15  # refresh data while the screen is visible
    RETRY_S = 30  # after a failed refresh
    STALE_S = 300  # data older than this is unusable
    MAX_EXTRAPOLATE_S = 60
    MAX_INFO = 5
    BUSY = 20  # above this many aircraft, draw tiny dots instead of arrows

    def __init__(self, city: str, lat: float, lon: float, radius_km: int = 50):
        self.city = city
        self.lat = lat
        self.lon = lon
        self.radius_km = radius_km
        self.dist_nm = int(radius_km * 0.539957)

        self.f10 = load_font("FreePixel.ttf", 10)

        self._lock = threading.Lock()
        self._fetching = False
        self._aircraft: list[Aircraft] = []
        self._ok_at: float | None = None  # wall clock of last successful fetch
        self._last_attempt: float | None = None  # wall clock of last finished attempt
        self._last_failed = False
        self._visit_start = 0.0
        self._last_draw = -1e9
        self._lift = _LIFT_DEFAULT
        self._sweep_line = radar.Sweep(
            _SWEEP_DEG_PER_S, self.frame_interval, _GX, _GY, _GRX, _GRY
        )

    # -- data --

    def prefetch(self):
        self._refresh()

    def _refresh(self) -> None:
        with self._lock:
            if self._fetching:
                return
            self._fetching = True
        try:
            result = _fetch_aircraft(self.lat, self.lon, self.dist_nm)
        except Exception:
            result = None
        with self._lock:
            now = time.time()
            if result is not None:
                self._aircraft = result
                self._ok_at = now
                self._last_failed = False
            else:
                self._last_failed = True
            self._last_attempt = now
            self._fetching = False

    def _maybe_refresh(self) -> None:
        with self._lock:
            if self._fetching:
                return
            wait = self.RETRY_S if self._last_failed else self.REFRESH_S
            if self._last_attempt is not None and time.time() - self._last_attempt < wait:
                return
        threading.Thread(target=self._refresh, daemon=True).start()

    def _data_age(self) -> float | None:
        return None if self._ok_at is None else time.time() - self._ok_at

    def _usable(self) -> bool:
        age = self._data_age()
        return age is not None and age < self.STALE_S

    def _retry_in(self) -> float | None:
        if self._fetching or self._last_attempt is None:
            return None
        wait = self.RETRY_S if self._last_failed else self.REFRESH_S
        return max(0.0, wait - (time.time() - self._last_attempt))

    def _views(self) -> list[_View]:
        """Dead-reckoned aircraft inside the radar radius, closest first."""
        now = time.time()
        with self._lock:
            aircraft = list(self._aircraft)
        out = []
        for a in aircraft:
            if a.on_ground:  # taxiing planes and airport vehicles clutter the radar
                continue
            dt =max(0.0, min(now - a.fetched_at, self.MAX_EXTRAPOLATE_S))
            e, n = a.east, a.north
            if a.gs_kmh and a.track is not None and not a.on_ground:
                d = a.gs_kmh * dt / 3600
                e += d * math.sin(math.radians(a.track))
                n += d * math.cos(math.radians(a.track))
            dist = math.hypot(e, n)
            if dist > self.radius_km:
                continue
            out.append(_View(a, e, n, dist, math.degrees(math.atan2(e, n)) % 360))
        out.sort(key=lambda v: v.dist)
        return out

    # -- helpers --

    def _tbox(self, draw, x, y, text, right=None):
        """Text on a black backing, so it stays readable over the map."""
        w = draw.textlength(text, font=self.f10)
        if right is not None:  # right-align to this x
            x = right - w
        draw.rectangle([x - 1, y, x + w + 1, y + 8], fill="black")
        draw.text((x, y), text, font=self.f10, fill="white")

    def _ground(self, v: _View) -> tuple[int, int]:
        k = 1 / self.radius_km
        return round(_GX + v.east * k * _GRX), round(_GY - v.north * k * _GRY)

    def _air(self, v: _View) -> tuple[int, int, int]:
        """Ground pixel plus the pixel row of the aircraft itself (lifted by altitude)."""
        gx, gy = self._ground(v)
        alt_km = (v.ac.alt_m or 0) / 1000
        return gx, gy, round(gy - alt_km * self._lift)

    def _frame(self, draw):
        draw.ellipse([_GX - _GRX, _GY - _GRY, _GX + _GRX, _GY + _GRY], outline="white")
        for a in range(0, 360, 6):  # dotted ring at half range
            rad = math.radians(a)
            draw.point(
                (round(_GX + _GRX / 2 * math.sin(rad)), round(_GY - _GRY / 2 * math.cos(rad))),
                fill="white",
            )
        draw.point((_GX, _GY), fill="white")  # the city

    @staticmethod
    def _icon(draw, x, y, name) -> int:
        """Draw a corner icon at its top-left corner; returns its width."""
        rows = _ICONS[name]
        for r, row in enumerate(rows):
            for c, ch in enumerate(row):
                if ch == "#":
                    draw.point((x + c, y + r), fill="white")
        return len(rows[0])

    @staticmethod
    def _vs_icon(vs_fpm: float | None) -> str:
        if vs_fpm is None:
            return "updown"
        if vs_fpm > _LEVEL_FPM:
            return "up"
        if vs_fpm < -_LEVEL_FPM:
            return "down"
        return "level"

    @staticmethod
    def _screen_heading(track: float) -> float:
        """Heading as it looks on the tilted ground: north-south is foreshortened."""
        t = math.radians(track)
        return math.degrees(math.atan2(math.sin(t), math.cos(t) * _HEADING_SQUASH)) % 360

    def _fit_lift(self, views: list[_View]) -> None:
        """Ease the stalk scale so the tallest aircraft just fits on screen."""
        target = _LIFT_MAX
        for v in views:
            alt_km = (v.ac.alt_m or 0) / 1000
            if alt_km > 0.1:
                target = min(target, (self._ground(v)[1] - _TOP_MARGIN) / alt_km)
        target = max(_LIFT_MIN, target)
        self._lift += (target - self._lift) * _LIFT_EASE

    # -- radar drawing --

    def _draw_plane(self, draw, v: _View, highlight: bool = False):
        gx, gy, y = self._air(v)
        for yy in range(y + 3, gy, 2):  # dotted stalk down to the ground
            draw.point((gx, yy), fill="white")
        draw.line([gx - 1, gy, gx + 1, gy], fill="white")  # shadow
        if highlight:
            draw.ellipse([gx - 6, y - 6, gx + 6, y + 6], fill="black", outline="white")
        if v.ac.track is None:
            draw.rectangle([gx, y, gx + 1, y + 1], fill="white")
        else:
            radar.arrow(draw, gx, y, self._screen_heading(v.ac.track))

    def _draw_name(self, draw, v: _View):
        gx, _, y = self._air(v)
        label = f"{v.ac.callsign} {v.ac.type}".strip()
        w = draw.textlength(label, font=self.f10)
        lx = gx + 8 if gx < 64 else gx - 8 - w  # on the side with more room
        lx = max(1, min(126 - w, lx))
        self._tbox(draw, lx, max(10, min(46, y - 4)), label)

    # -- screens --

    def _draw_offline(self, draw, height):
        self._frame(draw)
        self._sweep(draw)
        draw.line([_GX - 3, _GY, _GX + 3, _GY], fill="white")
        draw.line([_GX, _GY - 3, _GX, _GY + 3], fill="white")

        loading = self._last_attempt is None
        self._tbox(draw, 1, 0, "Loading" if loading else "No signal")
        self._tbox(draw, 1, height - 9, f"data {_fmt_age(self._data_age())}")
        self._tbox(draw, 0, height - 9, f"retry {_fmt_age(self._retry_in())}", right=126)

    def _sweep(self, draw):
        self._sweep_line.draw(draw)

    def _draw_radar(self, draw, height):
        views = self._views()  # airborne, inside the radius, closest first
        alert = None
        for v in views:
            if v.ac.alt_m is not None and v.dist <= self.ALERT_DIST_KM:
                alert = v
                break
        high = [v for v in views if v.ac.alt_m is not None]  # no altitude: not placeable

        shown = alert
        if shown is None and high:
            items = high[: self.MAX_INFO]
            elapsed = time.monotonic() - self._visit_start
            shown = items[int(elapsed / _INFO_SWITCH_S) % len(items)]

        self._frame(draw)
        self._sweep(draw)  # drawn first, so aircraft stay on top of it
        drawn = high if alert is None or alert in high else high + [alert]
        self._fit_lift(drawn)
        for v in sorted(drawn, key=lambda v: -v.north):  # far ones first
            if v is not shown:
                self._draw_plane(draw, v)
        if shown is not None:
            self._draw_plane(draw, shown, highlight=True)
            self._draw_name(draw, shown)
        else:
            w = draw.textlength("all clear", font=self.f10)
            self._tbox(draw, (128 - w) / 2, 14, "all clear")

        self._icon(draw, 1, 0, "plane")
        self._tbox(draw, 15, 0, str(len(high)))
        if alert is not None:
            a = alert.ac
            draw.rectangle([0, height - 10, 127, height - 1], fill="white")
            draw.text((2, height - 9), "OVERHEAD", font=self.f10, fill="black")
            right = f"{a.callsign} {a.alt_m / 1000:.1f}km"
            draw.text(
                (126 - draw.textlength(right, font=self.f10), height - 9),
                right, font=self.f10, fill="black",
            )
        if shown is not None and alert is None:
            self._draw_corners(draw, shown, height)
        elif shown is not None:
            self._draw_bearing(draw, shown)

    def _draw_bearing(self, draw, v: _View):
        """Top-right: arrow toward the aircraft's bearing from the city, and its distance."""
        text = f"{round(v.dist)}km"
        self._tbox(draw, 0, 0, text, right=126)
        x = 126 - round(draw.textlength(text, font=self.f10)) - 9
        draw.rectangle([x - 4, 0, x + 4, 8], fill="black")
        radar.arrow(draw, x, 4, v.brg)

    def _draw_corners(self, draw, v: _View, height):
        a = v.ac
        self._draw_bearing(draw, v)
        y = height - 9
        w = self._icon(draw, 1, y, "speed")  # bottom-left: speed
        self._tbox(draw, w + 3, y, "--" if a.gs_kmh is None else str(round(a.gs_kmh)))
        alt = f"{a.alt_m / 1000:.1f}km"  # bottom-right: climb/descend icon + altitude
        self._tbox(draw, 0, y, alt, right=126)
        name = self._vs_icon(a.vs_fpm)
        h = len(_ICONS[name])
        self._icon(draw, 126 - round(draw.textlength(alt, font=self.f10)) - 9, y + (8 - h) // 2, name)

    def draw(self, draw, width, height):
        now = time.monotonic()
        if now - self._last_draw > 1.0:  # not drawn for a while: a new visit
            self._visit_start = now
        self._last_draw = now
        self._maybe_refresh()
        if self._usable():
            self._draw_radar(draw, height)
        else:
            self._draw_offline(draw, height)
