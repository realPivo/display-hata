"""Orbit data (CelesTrak TLEs) and sky-position maths for the satellites screen.

Flow: download TLE files every few hours (cached on disk), scan all satellites to
find the ones above the horizon, then cheaply re-propagate only that subset while
the screen is drawn. No API key, no rate limit; works offline from the cache.
"""

import logging
import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from sgp4.api import Satrec
from sgp4.propagation import gstime

log = logging.getLogger(__name__)

CACHE_DIR = Path(__file__).resolve().parent.parent / ".tle_cache"
_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={group}&FORMAT=tle"
# Small files first, so a slow Starlink download never delays the others.
GROUPS = ("stations", "visual", "starlink")

REFRESH_AFTER = 6 * 3600  # seconds; orbits barely change over this time
MAX_AGE = 3 * 86400  # seconds; older orbit data is not trusted
RETRY_AFTER = 15 * 60  # seconds between failed download attempts
RATE_LIMIT_RETRY = 2 * 3600  # seconds to wait after CelesTrak refuses a request
TIMEOUT_RETRY = 3 * 60  # seconds to wait after a timeout (usually temporary)
FETCH_GAP = 5  # seconds between two downloads, to go easy on CelesTrak
SCAN_EVERY = 45  # seconds between full scans of the satellite catalogue
POSITION_EVERY = 0.5  # seconds between re-propagating the visible subset
# Keep satellites up to this far below their drawing threshold in the subset, so
# ones rising before the next scan still show up. Measured from the horizon this
# held ~1200 Starlinks; from the threshold it is ~100, cheap to re-propagate.
SCAN_MARGIN_EL = 20
PASS_EL = 10  # degrees; a station pass counts from this elevation
PASS_WINDOW = 24 * 3600
PASS_STEP = 30
# Starlinks are drawn and counted from min_elevation up: they crowd the horizon
# (about 95 above 10 degrees, 12 above 30), which merges into a blob on a 56 px
# radar. Bright objects are rare, so they are drawn and counted from 10 degrees.
BRIGHT_MIN_EL = 10
# Tiangong (41.5 deg inclination) is left out: it never rises above 3 degrees at
# latitude 58 N. Add "Tiangong": "CSS (TIANHE)" here to track it from the south.
STATIONS = {"ISS": "ISS (ZARYA)"}

# Read timeout is per chunk, not total: the large Starlink file can take a long
# time to start arriving from CelesTrak.
_TIMEOUT = httpx.Timeout(90, connect=10)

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


def _above(
    sats: list[tuple[str, Satrec]], frame, ts: float, min_el: float
) -> list[tuple[str, Satrec]]:
    """(name, satellite) pairs whose elevation is at least min_el degrees at ts."""
    jd, fr = _jd(ts)
    o, _, _, u = frame
    sin_min = math.sin(math.radians(min_el))
    found = []
    for name, sat in sats:
        err, r, _ = sat.sgp4(jd, fr)
        if err:
            continue
        dx, dy, dz = r[0] - o[0], r[1] - o[1], r[2] - o[2]
        up = dx * u[0] + dy * u[1] + dz * u[2]
        if up > sin_min * math.sqrt(dx * dx + dy * dy + dz * dz):
            found.append((name, sat))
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
    bright: list[tuple[float, float, str]] = field(default_factory=list)  # + name
    stations: dict[str, tuple[float, float] | None] = field(default_factory=dict)


class SkyTracker:
    def __init__(self, lat: float, lon: float, min_elevation: float = 30):
        self.observer = Observer(lat, lon)
        self.min_elevation = min_elevation
        self.attempted = False  # a refresh has finished at least once
        self._catalogue: dict[str, list[tuple[str, Satrec]]] = {}
        self._loaded_mtime: dict[str, float] = {}
        self._next_try: dict[str, float] = {}
        self._subset: dict[str, list[tuple[str, Satrec]]] = {"starlink": [], "bright": []}
        self._stations: dict[str, Satrec] = {}
        self._passes: dict[str, Pass | None] = {}
        self._last_scan = 0.0
        self._scan_logged = False
        self._sky = Sky()
        self._sky_at = 0.0
        self._sky_lock = threading.Lock()
        self._sky_updating = False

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
            self._update_sky()  # ready before the first frame
        except Exception:
            log.exception("satellite refresh failed")
        finally:
            self.attempted = True

    def _download(self) -> None:
        CACHE_DIR.mkdir(exist_ok=True)
        first = True
        for group in GROUPS:
            path = CACHE_DIR / f"{group}.tle"
            now = time.time()
            fresh = path.exists() and now - path.stat().st_mtime < REFRESH_AFTER
            if fresh or now < self._next_try.get(group, 0):
                continue
            if not first:
                time.sleep(FETCH_GAP)
            first = False
            log.info("downloading %s orbits...", group)
            started = time.monotonic()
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
                log.info(
                    "downloaded %s orbits: %d KB in %.1fs",
                    group, len(resp.content) // 1024, time.monotonic() - started,
                )
            except Exception as e:
                # CelesTrak answers 403/429 when a file is requested again before
                # it has changed (it updates about every 2 hours): back off longer.
                limited = (
                    isinstance(e, httpx.HTTPStatusError)
                    and e.response.status_code in (403, 429)
                )
                timed_out = isinstance(e, httpx.TimeoutException)
                wait = (
                    RATE_LIMIT_RETRY if limited else TIMEOUT_RETRY if timed_out else RETRY_AFTER
                )
                self._next_try[group] = time.time() + wait
                log.warning(
                    "orbit download for %s failed after %.1fs: %s: %s (retry in %d min)",
                    group, time.monotonic() - started, type(e).__name__, e, wait // 60,
                )

    def _load(self) -> None:
        for group in GROUPS:
            path = CACHE_DIR / f"{group}.tle"
            try:
                mtime = path.stat().st_mtime
                if self._loaded_mtime.get(group) == mtime:
                    continue
                started = time.monotonic()
                self._catalogue[group] = _parse_tle(path.read_text())
                self._loaded_mtime[group] = mtime
                self._last_scan = 0.0  # force a rescan with the new orbits
                self._passes.clear()
                log.info(
                    "loaded %d %s orbits in %.1fs",
                    len(self._catalogue[group]), group, time.monotonic() - started,
                )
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
        started = time.monotonic()
        frame = self.observer.frame(now)
        skip = {s.satnum for s in self._stations.values()}
        for group, key, min_el in (
            ("starlink", "starlink", self.min_elevation),
            ("visual", "bright", BRIGHT_MIN_EL),
        ):
            sats = [(n, s) for n, s in self._catalogue.get(group, []) if s.satnum not in skip]
            self._subset[key] = _above(sats, frame, now, min_el - SCAN_MARGIN_EL)
        for label, sat in self._stations.items():
            pass_ = self._passes.get(label)
            if label not in self._passes or (pass_ and pass_.start <= now):
                self._passes[label] = self._next_pass(sat, now)
        self._last_scan = now
        took = time.monotonic() - started
        # Logged once, then only when slow: it runs every SCAN_EVERY seconds.
        if not self._scan_logged or took > 1.0:
            log.info(
                "scan took %.2fs: %d starlink, %d bright above the horizon margin",
                took, len(self._subset["starlink"]), len(self._subset["bright"]),
            )
            self._scan_logged = True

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
        """Latest positions. Never computes on the caller's thread: when they are
        stale, a worker thread re-propagates them while frames keep drawing."""
        if time.time() - self._sky_at >= POSITION_EVERY:
            with self._sky_lock:
                start = not self._sky_updating
                self._sky_updating = True
            if start:
                threading.Thread(target=self._update_sky, daemon=True).start()
        return self._sky

    def _update_sky(self) -> None:
        try:
            self._compute_sky()
        except Exception:
            log.exception("satellite position update failed")
            self._sky_at = time.time()  # don't retry every frame
        finally:
            with self._sky_lock:
                self._sky_updating = False

    def _compute_sky(self) -> None:
        now = time.time()
        frame = self.observer.frame(now)
        sky = Sky()
        for key, attr in (("starlink", "starlink"), ("bright", "bright")):
            for name, sat in self._subset[key]:
                pos = _sat_look(sat, now, frame)
                if pos is None:
                    continue
                if pos[1] >= (self.min_elevation if key == "starlink" else BRIGHT_MIN_EL):
                    getattr(sky, attr).append(pos if key == "starlink" else (*pos, name))
        for label, sat in self._stations.items():
            pos = _sat_look(sat, now, frame)
            sky.stations[label] = pos if pos and pos[1] >= 0 else None
        self._sky, self._sky_at = sky, now
