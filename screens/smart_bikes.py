import math
import time

import httpx

from screens.base import Screen, load_font

ALL_STATIONS_URL = "https://serverapp.ratas.tartu.ee/api/map/stations/"
STATION_INFO_BASE_URL = "https://serverapp.ratas.tartu.ee/api/map/station/"
RATAS_API_TIMEOUT = 60 * 2

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "origin": "https://ratas.tartu.ee",
    "referer": "https://ratas.tartu.ee/",
}


class SmartBikeManager:
    def __init__(self):
        self.all_stations = self._get_alL_stations()

    def _get_alL_stations(self, url: str = ALL_STATIONS_URL):
        response = httpx.get(url, headers=HEADERS, timeout=RATAS_API_TIMEOUT)
        response.raise_for_status()
        return response.json()["results"]

    def _get_station_info_by_name(self, station_name: str) -> dict:
        for station_info in self.all_stations:
            if station_info["name"] == station_name:
                return station_info

    def _get_raw_bikes_by_station_name(self, station_name: str):
        station_info = self._get_station_info_by_name(station_name)
        station_id = station_info["station_id"]
        url = f"{STATION_INFO_BASE_URL}{station_id}/"

        response = httpx.get(url, headers=HEADERS, timeout=RATAS_API_TIMEOUT)
        response.raise_for_status()
        return response.json()

    def _count_bikes_from_raw_station_info(self, bikes_info: dict):
        counted_bikes = {
            "station_name": bikes_info["name"],
            "regular_bikes": bikes_info["bikes_primary"]
            + bikes_info["bikes_secondary"],
            "electric_bikes": bikes_info["pedelecs_primary"]
            + bikes_info["pedelecs_secondary"],
        }
        return counted_bikes

    def get_bikes_on_station(self, station_name: str):
        info = self._get_raw_bikes_by_station_name(station_name)
        return self._count_bikes_from_raw_station_info(info)


_BOLT = ["...##", "..##.", ".##..", "#####", "..##.", ".##..", "##..."]
_BIKE_PERIOD = 4.0  # seconds for the rolling bike to cross the screen
_NEW_VISIT_GAP = 1.0  # a pause in drawing longer than this means the screen was left and re-entered


def _bolt(draw, x, y, k=1):
    """Pixel lightning bolt (5x7 bitmap scaled by k), top-left at (x, y)."""
    for j, row in enumerate(_BOLT):
        for i, c in enumerate(row):
            if c == "#":
                draw.rectangle((x + i * k, y + j * k, x + i * k + k - 1, y + j * k + k - 1), fill=1)


def _bike_size(r):
    return r * 2 + int(r * 2.9) + 1, max(2, r // 2) + int(r * 1.5) + r + 1


def _bike(draw, x, y, r, fill=1, spin=0.0):
    """Pixel bike with wheel radius r, top-left at (x, y). Wheel interiors are cleared."""
    rise = max(2, r // 2)
    cy = y + rise + int(r * 1.5)
    cx1, cx2 = x + r, x + r + int(r * 2.9)
    for cx in (cx1, cx2):
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=fill, fill=0)
        if r >= 5 and fill:  # spokes
            for k in range(2):
                a = spin + k * math.pi / 2
                dx, dy = round((r - 2) * math.cos(a)), round((r - 2) * math.sin(a))
                draw.line([(cx - dx, cy - dy), (cx + dx, cy + dy)], fill=fill)
    bb = (cx1 + int(r * 1.45), cy)
    seat = (cx1 + int(r * 1.0), cy - int(r * 1.5))
    head = (cx2 - int(r * 0.75), cy - int(r * 1.5))
    for a, b in (((cx1, cy), bb), ((cx1, cy), seat), (bb, seat), (seat, head), (bb, head), (head, (cx2, cy))):
        draw.line([a, b], fill=fill)
    draw.line([(head[0] - 1, head[1] - rise), (head[0] + 1, head[1] - rise)], fill=fill)
    draw.line([(head[0], head[1] - rise), head], fill=fill)
    draw.line([(seat[0] - 2, seat[1] - 2), (seat[0] + 1, seat[1] - 2)], fill=fill)
    draw.line([(seat[0], seat[1] - 2), seat], fill=fill)


def _text_size(draw, text, font):
    bb = draw.textbbox((0, 0), text, font=font)
    return bb[2] - bb[0], bb[3] - bb[1], bb


class SmartBikesScreen(Screen):
    name = "smart_bikes"
    live = True
    frame_interval = 0.05

    def __init__(self, station_name: str):
        self.font = load_font("FreePixel.ttf", 20)
        self.font_name = load_font("FreePixel.ttf", 16)
        self.font_num = load_font("FreePixel.ttf", 32)
        self.manager = SmartBikeManager()
        self.station_name = station_name
        self.bikes_info = None
        self._visit_start = 0.0
        self._last_draw = -1e9

    def prefetch(self):
        self.bikes_info = self.manager.get_bikes_on_station(self.station_name)

    def _draw_loading(self, draw, width, height):
        tw, th, bb = _text_size(draw, "Loading...", self.font)
        draw.text(((width - tw) // 2 - bb[0], (height - th) // 2 - bb[1]), "Loading...", fill="white", font=self.font)

    def _draw_count(self, draw, cx, icon, n):
        """Small icon centred above a big number, both centred on cx."""
        if icon == "bike":
            iw, ih = _bike_size(3)
            _bike(draw, cx - iw // 2, 24, 3)
        else:
            iw, ih = 5, 7
            _bolt(draw, cx - iw // 2, 25)
        text = str(n)
        tw, _, bb = _text_size(draw, text, self.font_num)
        draw.text((cx - tw // 2 - bb[0], 36 - bb[1]), text, fill=1, font=self.font_num)

    def draw(self, draw, width, height):
        if self.bikes_info is None:
            self._draw_loading(draw, width, height)
            return

        now = time.monotonic()
        if now - self._last_draw > _NEW_VISIT_GAP:
            self._visit_start = now
        self._last_draw = now

        name = self.bikes_info["station_name"]
        tw, _, bb = _text_size(draw, name, self.font_name)
        draw.text(((width - tw) // 2 - bb[0], -bb[1]), name, fill=1, font=self.font_name)
        draw.line([(0, 17), (width, 17)], fill=1)
        draw.line([(width // 2, 21), (width // 2, height - 2)], fill=1)

        self._draw_count(draw, width // 4, "bike", self.bikes_info["regular_bikes"])
        self._draw_count(draw, width * 3 // 4, "bolt", self.bikes_info["electric_bikes"])

        # a bigger bike rolls left to right over the numbers, clearing a halo behind it
        r = 8
        bw, bh = _bike_size(r)
        progress = ((now - self._visit_start) % _BIKE_PERIOD) / _BIKE_PERIOD
        bx = round(-bw + progress * (width + bw))
        by = 34
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-2, -1, 0, 1, 2):
                if dx or dy:
                    _bike(draw, bx + dx, by + dy, r, fill=0)
        _bike(draw, bx, by, r, spin=-bx * 0.35)
