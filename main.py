import argparse
import logging
import threading
import time

from luma.core.render import canvas

from buttons import create_buttons
from device import create_device, is_raspberry_pi
from screens import all_screens
from screens.base import Screen, load_font

log = logging.getLogger("display-hata")


def has_prefetch(screen: Screen) -> bool:
    return type(screen).prefetch is not Screen.prefetch


def show_loading(device, label: str) -> None:
    """Instant feedback after a button press, while the target screen fetches data."""
    font = load_font("FreePixel.ttf", 16)
    with canvas(device) as draw:
        for text, y in ((label, 18), ("...", 36)):
            w = draw.textlength(text, font=font)
            draw.text(((device.width - w) / 2, y), text, font=font, fill="white")


def main():
    parser = argparse.ArgumentParser(description="display-hata OLED screen cycler")
    parser.add_argument(
        "--emulator",
        action="store_true",
        help="Use pygame emulator instead of real hardware",
    )
    parser.add_argument(
        "--gif",
        type=str,
        help="Save animation to a GIF file (e.g., output.gif). Overrides --emulator.",
    )
    args = parser.parse_args()

    # Logs go to stderr, which systemd forwards to the journal
    # (view with: sudo journalctl -u display-hata -f).
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    device = create_device(emulator=args.emulator, gif_file=args.gif)
    hardware = not args.emulator and not args.gif and is_raspberry_pi()
    buttons = create_buttons(hardware)

    try:
        all_screens[0].prefetch()
        i = 0

        while True:
            screen = all_screens[i]

            next_i = (i + 1) % len(all_screens)
            prefetch_thread = threading.Thread(
                target=all_screens[next_i].prefetch, daemon=True
            )
            prefetch_thread.start()

            interrupted = False
            if screen.live:
                deadline = time.monotonic() + screen.interval
                while time.monotonic() < deadline:
                    with canvas(device) as draw:
                        screen.draw(draw, device.width, device.height)
                    interrupted = buttons.wait(0.5)
                    if interrupted:
                        break
            else:
                with canvas(device) as draw:
                    screen.draw(draw, device.width, device.height)
                interrupted = buttons.wait(screen.interval)

            target = buttons.target_index if interrupted else None
            buttons.target_index = None
            if target is not None and not 0 <= target < len(all_screens):
                log.warning(
                    "Button target screen %d does not exist (only %d screens configured)",
                    target,
                    len(all_screens),
                )
                target = None

            if target is None:
                prefetch_thread.join()
                i = next_i
                continue

            # Button press: switch right away. Don't block on the background
            # prefetch of the *next* screen unless it is the one we want.
            target_screen = all_screens[target]
            log.info("Switching to screen %d (%s)", target, target_screen.name)
            if has_prefetch(target_screen):
                show_loading(device, target_screen.name)
                started = time.monotonic()
                if target == next_i:
                    prefetch_thread.join()
                else:
                    target_screen.prefetch()
                log.info(
                    "Prefetch for %s took %.1fs",
                    target_screen.name,
                    time.monotonic() - started,
                )
            i = target
    except KeyboardInterrupt:
        pass
    finally:
        buttons.cleanup()


if __name__ == "__main__":
    main()
