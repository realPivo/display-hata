import math
import threading
import time
from dataclasses import dataclass

import httpx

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

# Radar geometry (left 56x56 px of the display), same as the satellites screen
_CX, _CY, _R = 28, 32, 27
_PANEL_X = 63
_INFO_SWITCH_S = 3  # seconds each info item is shown
_SWEEP_DEG_PER_S = 90  # radar scan line: one turn every 4 seconds
_COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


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
    frame_interval = 0.1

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
        self.f11 = load_font("FreePixel.ttf", 11)
        self.f14 = load_font("FreePixel.ttf", 14)
        self.f22 = load_font("FreePixel.ttf", 22)

        self._lock = threading.Lock()
        self._fetching = False
        self._aircraft: list[Aircraft] = []
        self._ok_at: float | None = None  # wall clock of last successful fetch
        self._last_attempt: float | None = None  # wall clock of last finished attempt
        self._last_failed = False
        self._visit_start = 0.0
        self._last_draw = -1e9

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

    def _text(self, draw, x, y, text, font, right=None, fill="white"):
        if right is not None:
            x = right - draw.textlength(text, font=font)
        draw.text((x, y), text, font=font, fill=fill)

    def _px(self, e, n):
        k = _R / self.radius_km
        return _CX + e * k, _CY - n * k

    def _frame(self, draw, height, divider=True):
        draw.ellipse([_CX - _R, _CY - _R, _CX + _R, _CY + _R], outline="white")
        for a in range(0, 360, 10):  # dotted ring at half range
            r = _R / 2
            rad = math.radians(a)
            draw.point((round(_CX + r * math.sin(rad)), round(_CY - r * math.cos(rad))), fill="white")
        draw.point((_CX, _CY), fill="white")  # the city
        if divider:
            draw.line([_PANEL_X - 3, 2, _PANEL_X - 3, height - 3], fill="white")

    def _divider(self, draw, y, x0=_PANEL_X):
        for x in range(x0, 127, 3):
            draw.point((x, y), fill="white")

    def _fit(self, draw, s, font, width=62):
        while s and draw.textlength(s, font=font) > width:
            s = s[:-1]
        return s

    @staticmethod
    def _compass(b):
        return _COMPASS[round(b / 45) % 8]

    # -- radar drawing --

    def _arrow(self, draw, x, y, trk, size=3.5):
        def pt(ang, r):
            a = math.radians(ang)
            return (x + r * math.sin(a), y - r * math.cos(a))

        draw.polygon(
            [pt(trk, size), pt(trk + 140, size * 0.85), pt(trk + 180, size * 0.2), pt(trk - 140, size * 0.85)],
            fill="white",
        )

    def _draw_plane(self, draw, v: _View, busy: bool = False):
        x, y = self._px(v.east, v.north)
        a = v.ac
        if busy and a.track is not None:  # crowded sky: one pixel + a heading pixel
            t = math.radians(a.track)
            draw.point((round(x), round(y)), fill="white")
            draw.point((round(x + 2 * math.sin(t)), round(y - 2 * math.cos(t))), fill="white")
            return
        if a.track is None:
            xi, yi = int(x), int(y)
            draw.rectangle([xi, yi, xi + 1, yi + 1], fill="white")
            return
        back = math.radians(a.track + 180)
        for k in range(1, 4):  # dotted trail behind
            step = 2.6 * k + 1.5
            tx, ty = x + step * math.sin(back), y - step * math.cos(back)
            if math.hypot(tx - _CX, ty - _CY) < _R - 1:
                draw.point((round(tx), round(ty)), fill="white")
        self._arrow(draw, x, y, a.track)

    def _draw_highlight(self, draw, v: _View):
        """The aircraft in the panel: full moving arrow on a black disc."""
        x, y = self._px(v.east, v.north)
        draw.ellipse([x - 6, y - 6, x + 6, y + 6], fill="black", outline="white")
        if v.ac.track is not None:
            self._arrow(draw, x, y, v.ac.track)
        else:
            draw.rectangle([int(x), int(y), int(x) + 1, int(y) + 1], fill="white")

    def _sweep(self, draw):
        a = math.radians((time.monotonic() * _SWEEP_DEG_PER_S) % 360)
        draw.line([_CX, _CY, _CX + _R * math.sin(a), _CY - _R * math.cos(a)], fill="white")

    # -- screens --

    def _draw_offline(self, draw, height):
        self._frame(draw, height)
        self._sweep(draw)
        draw.line([_CX - 3, _CY, _CX + 3, _CY], fill="white")
        draw.line([_CX, _CY - 3, _CX, _CY + 3], fill="white")

        loading = self._last_attempt is None
        self._text(draw, _PANEL_X, 3, "Loading" if loading else "No signal", self.f11)
        self._divider(draw, 17)
        self._text(draw, _PANEL_X, 22, "data age", self.f10)
        self._text(draw, 0, 22, _fmt_age(self._data_age()), self.f10, right=124)
        self._text(draw, _PANEL_X, 35, "retry", self.f10)
        self._text(draw, 0, 35, _fmt_age(self._retry_in()), self.f10, right=124)
        self._text(draw, _PANEL_X, 51, "fetching" if loading else "offline", self.f10)

    def _draw_alert_panel(self, draw, v: _View):
        a = v.ac
        draw.rectangle([_PANEL_X - 3, 0, 127, 63], fill="white")
        self._text(draw, _PANEL_X, 3, "NOW", self.f10, fill="black")
        self._text(draw, 0, 3, f"{round(v.dist)}km {self._compass(v.brg)}", self.f10, right=125, fill="black")
        self._text(draw, _PANEL_X, 15, self._fit(draw, a.callsign, self.f14), self.f14, fill="black")
        self._text(draw, _PANEL_X, 31, a.type, self.f10, fill="black")
        spd = "--" if a.gs_kmh is None else f"{round(a.gs_kmh)}km/h"
        self._text(draw, 0, 31, spd, self.f10, right=125, fill="black")
        num = f"{a.alt_m / 1000:.1f}"
        wn, wu = draw.textlength(num, font=self.f22), draw.textlength("km", font=self.f10)
        x0 = _PANEL_X + (64 - wn - 2 - wu) / 2
        self._text(draw, x0, 42, num, self.f22, fill="black")
        self._text(draw, x0 + wn + 2, 52, "km", self.f10, fill="black")

    def _draw_card(self, draw, v: _View):
        """Right panel describing one aircraft: callsign, type + where, altitude, speed."""
        a = v.ac
        self._text(draw, _PANEL_X, 1, self._fit(draw, a.callsign, self.f14, 64), self.f14)
        where = f"{round(v.dist)}km {self._compass(v.brg)}"
        if draw.textlength(a.type, font=self.f10) + draw.textlength(where, font=self.f10) > 60:
            where = f"{round(v.dist)}{self._compass(v.brg)}"
        self._text(draw, _PANEL_X, 17, a.type, self.f10)
        self._text(draw, 0, 17, where, self.f10, right=126)
        self._divider(draw, 29)
        num = "--" if a.alt_m is None else f"{a.alt_m / 1000:.1f}"
        wn, wu = draw.textlength(num, font=self.f22), draw.textlength("km", font=self.f10)
        x0 = _PANEL_X + (64 - wn - 2 - wu) / 2
        self._text(draw, x0, 30, num, self.f22)
        self._text(draw, x0 + wn + 2, 40, "km", self.f10)
        spd = "--" if a.gs_kmh is None else f"{round(a.gs_kmh)}km/h"
        w = draw.textlength(spd, font=self.f10)
        self._text(draw, _PANEL_X + (64 - w) / 2, 52, spd, self.f10)

    def _draw_radar(self, draw, height):
        views = self._views()
        alert = None
        for v in views:  # sorted closest first
            a = v.ac
            if (
                not a.on_ground
                and a.alt_m is not None
                and v.dist <= self.ALERT_DIST_KM
            ):
                alert = v
                break

        items = views[: self.MAX_INFO]
        shown = None
        if items:
            elapsed = time.monotonic() - self._visit_start
            shown = items[int(elapsed / _INFO_SWITCH_S) % len(items)]

        self._frame(draw, height, divider=alert is None)
        self._sweep(draw)  # drawn first, so aircraft stay on top of it
        busy = len(views) > self.BUSY
        for v in views:
            if v is not alert:
                self._draw_plane(draw, v, busy)
        self._text(draw, 0, 53, str(len(views)), self.f10, right=58)  # total, radar corner
        if alert is not None:
            self._draw_highlight(draw, alert)
            self._draw_alert_panel(draw, alert)
            return

        if shown is not None:
            self._draw_highlight(draw, shown)

        if shown is not None:
            self._draw_card(draw, shown)
        else:
            self._text(draw, _PANEL_X, 26, "all clear", self.f11)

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
