# display-hata

A Raspberry Pi Zero 2W drives a small SH1106 OLED (128x64, blue) that cycles through info screens: clock, weather, bikes, planes and more.

![Example GIF](./example.gif)

## Contents

- [Quick start (desktop)](#quick-start-desktop)
- [Install on the Raspberry Pi](#install-on-the-raspberry-pi)
- [Screens and configuration](#screens-and-configuration)
- [Strava setup](#strava-setup)
- [Running in the background](#running-in-the-background)
- [Troubleshooting](#troubleshooting)

## Quick start (desktop)

No hardware needed. Uses [uv](https://docs.astral.sh/uv/) and a pygame emulator:

```bash
cp config.example.json config.json
uv sync --extra dev
uv run python main.py --emulator      # pygame window
uv run python main.py --gif out.gif   # record a GIF, Ctrl+C to save
```

## Install on the Raspberry Pi

**Hardware:** Raspberry Pi Zero 2W + SH1106 OLED over SPI.

| Display pin | Pi pin        |
| ----------- | ------------- |
| SCLK        | P11           |
| MOSI        | P10           |
| DC          | P24           |
| CS          | P8 (CE0)      |
| RST         | P25           |

1. Enable SPI, reboot, and check that `/dev/spidev0.0` exists:

   ```bash
   sudo raspi-config nonint do_spi 0
   sudo reboot
   ls /dev/spidev0.*
   ```

2. Install system packages:

   ```bash
   sudo apt-get update
   sudo apt-get install -y git python3-dev python3-pip python3-venv \
       libopenjp2-7 libjpeg-dev libfreetype6-dev libssl-dev libffi-dev nmap
   ```

3. Clone, create a venv and install dependencies. [piwheels](https://www.piwheels.org/) provides prebuilt ARM wheels, so Pillow installs in seconds:

   ```bash
   git clone <repo-url> && cd display-hata
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --prefer-binary --extra-index-url https://www.piwheels.org/simple -r requirements.txt
   ```

4. Create your config (see [Screens and configuration](#screens-and-configuration)) and run:

   ```bash
   cp config.example.json config.json
   nano config.json
   python main.py
   ```

## Screens and configuration

`config.json` has a `screens` array (ordered; only listed screens are shown) plus one optional section per screen. See [config.example.json](config.example.json) for a full example.

Every section accepts `duration` (seconds the screen stays visible, default 5). Screens with no required fields (`date`, `cpu`, `map`, `lan`) need no section.

| Screen        | Shows                                                                                          | Config fields                                                            |
| ------------- | ---------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| `date`        | Current date and time with ticking seconds                                                     | none                                                                     |
| `weather`     | Temperature and condition (Open-Meteo)                                                         | `lat`, `lon`                                                             |
| `smart_bikes` | Bike availability at a Tartu Smart Bike station                                                | `station`                                                                |
| `adsb`        | Tilted-plane radar of airborne aircraft within 50 km (adsb.lol / adsb.fi): altitude stalks, cycling plane with corner readouts (distance + bearing, speed, climb/descend + altitude), overhead alert (< 5 km) | `city` (label), `lat`, `lon`, optional `radius_km` (default 50)          |
| `cpu`         | CPU usage percentage                                                                           | none                                                                     |
| `strava`      | Cycling distance and goal progress                                                             | `goal_km` (default 1000), `period` (`ytd`, `all`, `recent`); needs [credentials](#strava-setup) |
| `bf6`         | Battlefield 6 K/D ratio and kill/death counts                                                  | `username`, `platform` (default `pc`)                                    |
| `map`         | ASCII map with randomly blinking city dots                                                     | none                                                                     |
| `lan`         | Number of active devices on the local network                                                  | none; needs `nmap` on the Pi                                             |

## Strava setup

The `strava` screen needs OAuth2 credentials, set up once:

1. Create an API application at https://www.strava.com/settings/api with **Authorization Callback Domain** `localhost`.
2. Run `python strava_auth.py` and follow the prompts.
3. Copy the output into a `.env` file in the project root (see `.env.example`).

Tokens refresh automatically and are cached in `.strava_cache.json`. Both files are git-ignored.

## Running in the background

Create `/etc/systemd/system/display-hata.service`, adjusting `User` and paths to match your setup:

```ini
[Unit]
Description=display-hata OLED screen cycler
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/display-hata
ExecStart=/home/pi/display-hata/.venv/bin/python main.py
Restart=on-failure
RestartSec=10s

[Install]
WantedBy=multi-user.target
```

Enable it so it starts on every boot:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now display-hata
```

Logs: `journalctl -u display-hata -f`. Use `systemctl restart|stop|status display-hata` as usual.

## Troubleshooting

| Symptom                              | Likely cause and fix                                                                 |
| ------------------------------------ | ------------------------------------------------------------------------------------ |
| Display stays blank                  | SPI disabled or miswired. Check `ls /dev/spidev0.*` and the wiring table.            |
| `lan` screen shows no devices        | `nmap` is not installed (`sudo apt-get install nmap`).                               |
| `strava` screen empty                | Missing `.env` credentials. Re-run `python strava_auth.py`.                          |
