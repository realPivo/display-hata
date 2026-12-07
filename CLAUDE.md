# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**display-hata** is a Python application for Raspberry Pi Zero 2W that drives an SH1106 OLED display (128x64, blue) to cycle through information screens. Uses `luma.oled` for hardware rendering and `luma.emulator` (pygame) for local development.

## Hardware Target

- **Board:** Raspberry Pi Zero 2W
- **Display:** SH1106 OLED, 128x64 resolution, blue
- **Interface:** SPI (`device.py`: port 0, device 0, DC=GPIO24, RST=GPIO25)
- **Dev mode:** `luma.emulator` with pygame (no physical hardware needed)

## Package Manager

Uses **uv** (pyproject.toml). Key commands:

```bash
uv sync                  # install dependencies
uv run python main.py    # run the app
uv add <package>         # add a dependency
```

## Key Dependencies

- `luma.core` — device abstraction and rendering primitives
- `luma.oled` — SH1106/SSD1306 OLED drivers
- `luma.emulator` — pygame-based emulator for development
- `pillow` — image/font rendering (pulled in by luma)
- `psutil` — CPU usage and system metrics
- `httpx` — HTTP client for external API calls (weather, smart bikes, ADS-B, Strava)
- `sgp4` — satellite orbit propagation for the `satellites` radar (TLEs from CelesTrak)
- `python-dotenv` — loads `.env` file for Strava credentials

## Architecture

The app follows a **screen-based architecture**:

- **Device layer** — factory in `device.py` that returns a real SH1106 (a `luma.oled.device.sh1106` subclass that packs pixels in C and only sends changed pages), a `luma.emulator.device.pygame`, or a `luma.emulator.device.gifanim` device based on CLI flags and environment
- **Screen abstraction** — each screen extends `Screen` (in `screens/base.py`) and implements `draw()`. Screens have two key flags:
  - `live: bool = False` — when `True`, the screen redraws continuously every 0.5s for its interval (e.g. ticking clock). When `False`, it draws once and sleeps.
  - `prefetch()` — optional hook called in a background thread while the *previous* screen is displayed, so slow I/O (HTTP requests) completes before the screen is drawn.
- **Screen loop** — main loop cycles through registered screens on a timer. Before each screen is shown, its `prefetch()` has already run in a background thread during the previous screen's interval.

### Screens

| Screen        | `live` | `prefetch` | Description                                          |
|---------------|--------|------------|------------------------------------------------------|
| `date`        | yes    | no         | Current date and time (ticking seconds)              |
| `weather`     | no     | yes        | Temperature and condition via Open-Meteo API         |
| `smart_bikes` | yes (0.05s frames) | yes | Bike and e-bike counts at a configured Smart Bike station, with a bike rolling across over the numbers |
| `adsb`        | yes (0.05s frames) | yes | Tilted-ground-plane radar of airborne aircraft within 50 km (adsb.lol / adsb.fi): arrows on altitude stalks (scale fitted to the tallest), sweep line, plane-icon count top-left, callsign + type label cycling the planes with corner readouts (bearing arrow + distance, speed, climb/descend icon + altitude), overhead alert (< 5 km) as an inverted banner, offline screen (`screens/adsb.py`) |
| `cpu`         | no     | no         | CPU usage percentage                                 |
| `strava`      | no     | yes        | Cycling distance and goal progress via Strava API    |
| `bf6`         | no     | yes        | Battlefield 6 K/D ratio and kill/death counts (gametools.network API, cached 15 min) |
| `map`         | yes    | no         | ASCII art map with randomly blinking city dots       |
| `lan`         | no     | yes        | Active device count on the local /24 subnet (nmap or ARP fallback) |
| `satellites`  | yes (0.05s frames) | yes | Full-screen elliptical sky radar with sweep line: Starlink / Bright counts in the top corners, cycling name label on the bright objects, ISS countdown and pass time along the bottom. Orbits from CelesTrak, positions via sgp4 (`screens/sky.py`) |

### Display Coordinates

The SH1106 is 128x64 pixels. Origin (0, 0) is top-left. Use `luma.core.render.canvas` context manager for drawing — it handles double-buffering and flush.

## Configuration

The app reads `config.json` at startup (see `config.example.json` for reference). Fields:

- `current_city` — name of the active city (must be a key in `cities`)
- `smart_bikes_station` — Tartu Smart Bike station name (e.g. `"Pargi"`)
- `cities` — map of city names to `[latitude, longitude]` pairs

`current_city` determines the location used by the `weather` and `adsb` screens. `smart_bikes_station` sets which station the `smart_bikes` screen queries.

The `strava` screen reads OAuth2 credentials from a `.env` file (see `.env.example`). Mutable tokens are cached in `.strava_cache.json` (git-ignored). Run `uv run python strava_auth.py` for initial setup.

The `satellites` screen needs no API key. TLEs are downloaded from CelesTrak every 6 h into `.tle_cache/` (git-ignored); older than 3 days it shows the offline radar. Config fields: `lat`, `lon`, `min_elevation` (degrees, default 30 — only satellites at or above it are counted). Live screens redraw every `frame_interval` seconds (default 0.5; the radars use 0.05) on a fixed beat. Radar drawing helpers (fixed-step sweep line, pixel-snapped arrows) live in `screens/radar.py`.

## Development vs Production

The device is selected at startup via CLI flags:

- **`--emulator`** (or auto-detected non-Pi): `luma.emulator.device.pygame` — opens a pygame window simulating 128x64
- **`--gif <file>`**: `luma.emulator.device.gifanim` — records frames to a GIF file (Ctrl+C to stop and save)
- **Production (on Pi, no flags):** `luma.oled.device.sh1106` via SPI

## Conventions

- Python 3.13+
- All rendering uses Pillow's `ImageDraw` through `luma.core.render.canvas`
- Fonts: `FreePixel.ttf` bundled in `fonts/`; load via `load_font()` helper in `screens/base.py`
