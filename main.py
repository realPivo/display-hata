import argparse
import logging
import threading
import time

from luma.core.render import canvas

from buttons import NEXT, PREV, create_buttons
from device import create_device, is_raspberry_pi
from screens import all_screens
from screens.base import Screen, load_font

log = logging.getLogger("display-hata")

# How long to wait for a screen's prefetch after its turn comes up. If it is
# still running (slow network, retries), the screen is shown with whatever data
# it already has and the prefetch finishes in the background.
PREFETCH_GRACE = 5  # seconds

# After a button press, show the "loading..." screen only if the target's
# prefetch is still running after this long (avoids a flash when data is ready).
LOADING_DELAY = 0.4  # seconds

# Prefetch thread per screen index, so a slow fetch is never started twice.
_prefetch_threads: dict[int, threading.Thread] = {}


def has_prefetch(screen: Screen) -> bool:
    return type(screen).prefetch is not Screen.prefetch


def start_prefetch(index: int) -> threading.Thread:
    """Start the screen's prefetch in the background, or reuse one still running."""
    thread = _prefetch_threads.get(index)
    if thread is None or not thread.is_alive():
        thread = threading.Thread(target=all_screens[index].prefetch, daemon=True)
        thread.start()
        _prefetch_threads[index] = thread
    return thread


def wait_prefetch(index: int, thread: threading.Thread) -> None:
    thread.join(timeout=PREFETCH_GRACE)
    if thread.is_alive():
        log.warning(
            "Prefetch for %s still running after %ds, showing cached data",
            all_screens[index].name,
            PREFETCH_GRACE,
        )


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
        i = 0
        wait_prefetch(0, start_prefetch(0))

        while True:
            screen = all_screens[i]

            next_i = (i + 1) % len(all_screens)
            prev_i = (i - 1) % len(all_screens)
            prefetch_thread = start_prefetch(next_i)
            # Warm the previous screen too, so the joystick UP is as instant as DOWN.
            start_prefetch(prev_i)

            action = None
            if screen.live:
                deadline = time.monotonic() + screen.interval
                while time.monotonic() < deadline:
                    with canvas(device) as draw:
                        screen.draw(draw, device.width, device.height)
                    action = buttons.wait(screen.frame_interval)
                    if action is not None:
                        break
            else:
                with canvas(device) as draw:
                    screen.draw(draw, device.width, device.height)
                action = buttons.wait(screen.interval)

            if action == NEXT:
                target = next_i
            elif action == PREV:
                target = prev_i
            else:
                target = action
            if target is not None and not 0 <= target < len(all_screens):
                log.warning(
                    "Button target screen %d does not exist (only %d screens configured)",
                    target,
                    len(all_screens),
                )
                target = None

            if target is None:
                wait_prefetch(next_i, prefetch_thread)
                i = next_i
                continue

            # Button press: switch right away. Don't block on the background
            # prefetch of the *next* screen unless it is the one we want.
            target_screen = all_screens[target]
            log.info("Switching to screen %d (%s)", target, target_screen.name)
            if has_prefetch(target_screen):
                started = time.monotonic()
                thread = prefetch_thread if target == next_i else start_prefetch(target)
                # Only show the loading screen if the data isn't ready almost
                # immediately; otherwise go straight to the screen.
                thread.join(timeout=LOADING_DELAY)
                if thread.is_alive():
                    show_loading(device, target_screen.name)
                wait_prefetch(target, thread)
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
