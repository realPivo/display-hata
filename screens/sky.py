"""Orbit data (CelesTrak TLEs) and sky-position maths for the satellites screen.

Flow: download TLE files every few hours (cached on disk), scan all satellites to
find the ones above the horizon, then cheaply re-propagate only that subset while
the screen is drawn. No API key, no rate limit; works offline from the cache.
"""

import logging
import math
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from sgp4.api import Satrec
from sgp4.propagation import gstime

log = logging.getLogger(__name__)

CACHE_DIR = Path(__file__).resolve().parent.parent / ".tle_cache"
_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={group}&FORMAT=tle"
GROUPS = ("starlink", "visual", "stations")

REFRESH_AFTER = 6 * 3600  # seconds; orbits barely change over this time
MAX_AGE = 3 * 86400  # seconds; older orbit data is not trusted
RETRY_AFTER = 15 * 60  # seconds between failed download attempts
RATE_LIMIT_RETRY = 2 * 3600  # seconds to wait after CelesTrak refuses a request
SCAN_EVERY = 45  # seconds between full scans of the satellite catalogue
POSITION_EVERY = 0.5  # seconds between re-propagating the visible subset
SCAN_MARGIN_EL = -15  # keep satellites this far below the horizon in the subset
PASS_EL = 10  # degrees; a station pass counts from this elevation
PASS_WINDOW = 24 * 3600
PASS_STEP = 30
# Lowest elevation drawn on the radar. Starlinks crowd the horizon (about 95 above
# 10 degrees vs 30 above 20), which merges into a blob on a 56 px radar.
_DRAW_MIN_EL = {"starlink": 20, "bright": 10}
# Tiangong (41.5 deg inclination) is left out: it never rises above 3 degrees at
# latitude 58 N. Add "Tiangong": "CSS (TIANHE)" here to track it from the south.
STATIONS = {"ISS": "ISS (ZARYA)"}

_TIMEOUT = httpx.Timeout(30, connect=5)

# --- maths -----------------------------------------------------------------

_WGS84_A = 6378.137  # km
_WGS84_F = 1 / 298.257223563


def _jd(ts: float) -> tuple[float, float]:
    """Unix timestamp -> (julian day, day fraction) as sgp4 wants them."""
    return 2440587.5 + ts // 86400, (ts % 86400) / 86400


class Observer:
    """Ground position; yields the local east/north/up frame in the TEME frame."""

    def __init__(self, lat: float, lon: float, alt_km: float = 0.0):
        la, lo = math.radians(lat), math.radians(lon)
        sl, cl, so, co = math.sin(la), math.cos(la), math.sin(lo), math.cos(lo)
        e2 = _WGS84_F * (2 - _WGS84_F)
        n = _WGS84_A / math.sqrt(1 - e2 * sl * sl)
        self._pos = (
            (n + alt_km) * cl * co,
            (n + alt_km) * cl * so,
            (n * (1 - e2) + alt_km) * sl,
        )
        self._east = (-so, co, 0.0)
        self._north = (-sl * co, -sl * so, cl)
        self._up = (cl * co, cl * so, sl)

    def frame(self, ts: float):
        """(position, east, north, up) rotated from Earth-fixed into TEME at ts."""
        jd, fr = _jd(ts)
        theta = gstime(jd + fr)
        c, s = math.cos(theta), math.sin(theta)

        def rot(v):
            return (c * v[0] - s * v[1], s * v[0] + c * v[1], v[2])

        return rot(self._pos), rot(self._east), rot(self._north), rot(self._up)


def _look(r, frame) -> tuple[float, float]:
    """TEME position (km) -> (azimuth, elevation) in degrees."""
    o, e, n, u = frame
    dx, dy, dz = r[0] - o[0], r[1] - o[1], r[2] - o[2]
    rng = math.sqrt(dx * dx + dy * dy + dz * dz)
    up = dx * u[0] + dy * u[1] + dz * u[2]
    el = math.degrees(math.asin(max(-1.0, min(1.0, up / rng))))
    az = math.degrees(
        math.atan2(dx * e[0] + dy * e[1] + dz * e[2], dx * n[0] + dy * n[1] + dz * n[2])
    )
    return az % 360, el


def _sat_look(sat: Satrec, ts: float, frame) -> tuple[float, float] | None:
    jd, fr = _jd(ts)
    err, r, _ = sat.sgp4(jd, fr)
    return None if err else _look(r, frame)


def _above(sats: list[Satrec], frame, ts: float, min_el: float) -> list[Satrec]:
    """Satellites whose elevation is at least min_el degrees at ts."""
    jd, fr = _jd(ts)
    o, _, _, u = frame
    sin_min = math.sin(math.radians(min_el))
    found = []
    for sat in sats:
        err, r, _ = sat.sgp4(jd, fr)
        if err:
            continue
        dx, dy, dz = r[0] - o[0], r[1] - o[1], r[2] - o[2]
        up = dx * u[0] + dy * u[1] + dz * u[2]
        if up > sin_min * math.sqrt(dx * dx + dy * dy + dz * dz):
            found.append(sat)
    return found


# --- orbit data ------------------------------------------------------------


def _parse_tle(text: str) -> list[tuple[str, Satrec]]:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    sats = []
    for i in range(1, len(lines) - 1):
        if lines[i].startswith("1 ") and lines[i + 1].startswith("2 "):
            try:
                sats.append((lines[i - 1].strip(), Satrec.twoline2rv(lines[i], lines[i + 1])))
            except Exception:
                continue
    return sats


@dataclass
class Pass:
    start: float  # unix time the station rises above PASS_EL
    max_el: float


@dataclass
class Sky:
    starlink: list[tuple[float, float]] = field(default_factory=list)  # (az, el)
    bright: list[tuple[float, float]] = field(default_factory=list)
    stations: dict[str, tuple[float, float] | None] = field(default_factory=dict)
    n_starlink: int = 0  # above min_elevation
    n_bright: int = 0


class SkyTracker:
    def __init__(self, lat: float, lon: float, min_elevation: float = 30):
        self.observer = Observer(lat, lon)
        self.min_elevation = min_elevation
        self.attempted = False  # a refresh has finished at least once
        self._catalogue: dict[str, list[tuple[str, Satrec]]] = {}
        self._loaded_mtime: dict[str, float] = {}
        self._next_try: dict[str, float] = {}
        self._subset: dict[str, list[Satrec]] = {"starlink": [], "bright": []}
        self._stations: dict[str, Satrec] = {}
        self._passes: dict[str, Pass | None] = {}
        self._last_scan = 0.0
        self._sky = Sky()
        self._sky_at = 0.0

    # -- status --

    def orbit_age(self) -> float | None:
        """Seconds since the oldest orbit file was downloaded, or None if missing."""
        try:
            mtimes = [(CACHE_DIR / f"{g}.tle").stat().st_mtime for g in GROUPS]
        except OSError:
            return None
        return time.time() - min(mtimes)

    def usable(self) -> bool:
        age = self.orbit_age()
        return age is not None and age < MAX_AGE and bool(self._stations)

    def retry_in(self) -> float | None:
        """Seconds until the next download attempt, if one is pending."""
        pending = [t for t in self._next_try.values() if t > time.time()]
        return min(pending) - time.time() if pending else None

    # -- background work (call from a worker thread) --

    def refresh(self) -> None:
        try:
            self._download()
            self._load()
            self._scan()
        except Exception:
            log.exception("satellite refresh failed")
        finally:
            self.attempted = True

    def _download(self) -> None:
        CACHE_DIR.mkdir(exist_ok=True)
        now = time.time()
        for group in GROUPS:
            path = CACHE_DIR / f"{group}.tle"
            fresh = path.exists() and now - path.stat().st_mtime < REFRESH_AFTER
            if fresh or now < self._next_try.get(group, 0):
                continue
            try:
                resp = httpx.get(
                    _URL.format(group=group),
                    timeout=_TIMEOUT,
                    headers={"User-Agent": "display-hata"},
                )
                resp.raise_for_status()
                if "\n1 " not in resp.text:
                    raise ValueError("response is not TLE data")
                tmp = path.with_suffix(".tmp")
                tmp.write_text(resp.text)
                tmp.replace(path)
                self._next_try.pop(group, None)
                log.info("downloaded %s orbits (%d bytes)", group, len(resp.content))
            except Exception as e:
                # CelesTrak answers 403/429 when a file is requested again before
                # it has changed (it updates about every 2 hours): back off longer.
                limited = (
                    isinstance(e, httpx.HTTPStatusError)
                    and e.response.status_code in (403, 429)
                )
                self._next_try[group] = now + (RATE_LIMIT_RETRY if limited else RETRY_AFTER)
                log.warning(
                    "orbit download for %s failed: %s: %s", group, type(e).__name__, e
                )

    def _load(self) -> None:
        for group in GROUPS:
            path = CACHE_DIR / f"{group}.tle"
            try:
                mtime = path.stat().st_mtime
                if self._loaded_mtime.get(group) == mtime:
                    continue
                self._catalogue[group] = _parse_tle(path.read_text())
                self._loaded_mtime[group] = mtime
                self._last_scan = 0.0  # force a rescan with the new orbits
                self._passes.clear()
                log.info("loaded %d %s orbits", len(self._catalogue[group]), group)
            except OSError:
                continue
        by_name = {n: s for n, s in self._catalogue.get("stations", [])}
        self._stations = {
            label: by_name[full] for label, full in STATIONS.items() if full in by_name
        }

    def _scan(self) -> None:
        now = time.time()
        if not self.usable() or now - self._last_scan < SCAN_EVERY:
            return
        frame = self.observer.frame(now)
        skip = {s.satnum for s in self._stations.values()}
        for group, key in (("starlink", "starlink"), ("visual", "bright")):
            sats = [s for _, s in self._catalogue.get(group, []) if s.satnum not in skip]
            self._subset[key] = _above(sats, frame, now, SCAN_MARGIN_EL)
        for label, sat in self._stations.items():
            pass_ = self._passes.get(label)
            if label not in self._passes or (pass_ and pass_.start <= now):
                self._passes[label] = self._next_pass(sat, now)
        self._last_scan = now
        self._sky_at = 0.0

    def _next_pass(self, sat: Satrec, now: float) -> Pass | None:
        """Next rise above PASS_EL after the current pass (if any) has ended."""
        start = best = None
        in_current = False  # a pass is already under way: wait for it to end
        for i in range(PASS_WINDOW // PASS_STEP):
            ts = now + i * PASS_STEP
            pos = _sat_look(sat, ts, self.observer.frame(ts))
            up = pos is not None and pos[1] >= PASS_EL
            if i == 0:
                in_current = up
            if start is None:
                if in_current:
                    in_current = up
                elif up:
                    start, best = ts, pos[1]
            elif up:
                best = max(best, pos[1])
            else:
                break
        return Pass(start, best) if start is not None else None

    # -- drawing side (cheap) --

    def next_pass(self, label: str) -> Pass | None:
        return self._passes.get(label)

    def sky(self) -> Sky:
        now = time.time()
        if now - self._sky_at < POSITION_EVERY:
            return self._sky
        frame = self.observer.frame(now)
        sky = Sky()
        for key, attr in (("starlink", "starlink"), ("bright", "bright")):
            for sat in self._subset[key]:
                pos = _sat_look(sat, now, frame)
                if pos is None:
                    continue
                if pos[1] >= self.min_elevation:
                    if key == "starlink":
                        sky.n_starlink += 1
                    else:
                        sky.n_bright += 1
                if pos[1] >= _DRAW_MIN_EL[key]:
                    getattr(sky, attr).append(pos)
        for label, sat in self._stations.items():
            pos = _sat_look(sat, now, frame)
            sky.stations[label] = pos if pos and pos[1] >= 0 else None
        self._sky, self._sky_at = sky, now
        return sky
