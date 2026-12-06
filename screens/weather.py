import logging
import time

import httpx

from screens.base import Screen, load_font

log = logging.getLogger(__name__)

_FETCH_INTERVAL = 600  # seconds; Open-Meteo "current" updates every ~15 min
_MAX_STALE = 3600  # seconds; keep showing last good reading this long on failures
_RETRIES = 3
_BACKOFF = 2  # seconds, doubled after each failed attempt
_TIMEOUT = httpx.Timeout(10, connect=5)

_CONDITIONS = {
    0: "Clear sky",
    1: "Mostly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    56: "Frzg drizzle",
    57: "Hvy Frzg drizz",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Frzg rain",
    67: "Hvy Frzg rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Snow showers",
    86: "Hvy Sno Shwrs",
    95: "Thunderstorm",
    96: "T-Storm+Hail",
    99: "T-Storm+Hail",
}


def _fetch_weather(lat: float, lon: float) -> dict | None:
    """
    Fetch current weather from Open-Meteo (no API key), retrying transient failures.
    Returns {"temp": int, "feels_like": int, "condition": str} or None.
    """
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,apparent_temperature,weather_code"
    )
    delay = _BACKOFF
    for attempt in range(1, _RETRIES + 1):
        try:
            resp = httpx.get(url, timeout=_TIMEOUT)
            resp.raise_for_status()
            data = resp.json()["current"]
            return {
                "temp": round(data["temperature_2m"]),
                "feels_like": round(data["apparent_temperature"]),
                "condition": _CONDITIONS.get(data["weather_code"], "Weather"),
            }
        except Exception as e:
            log.warning(
                "weather fetch attempt %d/%d failed: %s: %s",
                attempt, _RETRIES, type(e).__name__, e,
            )
            if attempt < _RETRIES:
                time.sleep(delay)
                delay *= 2
    return None


class WeatherScreen(Screen):
    name = "weather"

    def __init__(self, lat: float, lon: float):
        self.lat = lat
        self.lon = lon
        self.font_lg = load_font("FreePixel.ttf", 28)
        self.font = load_font("FreePixel.ttf", 18)
        self.font_sm = load_font("FreePixel.ttf", 14)
        self.weather: dict | None = None
        self._last_fetch_at: float = 0
        self.offline = False  # last fetch failed

    def prefetch(self):
        age = time.time() - self._last_fetch_at
        if self.weather is not None and age < _FETCH_INTERVAL:
            return
        result = _fetch_weather(self.lat, self.lon)
        self.offline = result is None
        if result is not None:
            self.weather = result
            self._last_fetch_at = time.time()
        elif self.weather is not None and age >= _MAX_STALE:
            log.warning("weather data older than %ds, dropping it", _MAX_STALE)
            self.weather = None

    def draw(self, draw, width, height):
        # Snapshot: prefetch may update self.weather from another thread mid-draw.
        weather = self.weather
        if not weather:
            status = "Offline" if self.offline else "N/A"
            rows = [("Weather", self.font_sm), (status, self.font_lg)]
        else:
            rows = [
                (weather["condition"], self.font_sm),
                (f"{weather['temp']}°C", self.font_lg),
                (f"Feels {weather['feels_like']}°", self.font_sm),
            ]

        spacing = 6
        bboxes = [draw.textbbox((0, 0), text, font=font) for text, font in rows]
        heights = [b[3] - b[1] for b in bboxes]
        widths = [b[2] - b[0] for b in bboxes]

        total_h = sum(heights) + spacing * (len(rows) - 1)
        y = (height - total_h) // 2

        for i, (text, font) in enumerate(rows):
            draw.text(
                ((width - widths[i]) // 2, y),
                text,
                fill="white",
                font=font,
            )
            y += heights[i] + spacing
