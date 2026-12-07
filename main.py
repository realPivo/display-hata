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


def wait_thread(thread: threading.Thread, timeout: float, buttons=None):
    """Wait for `thread` for up to `timeout` seconds.

    Returns early with the button action if a button is pressed meanwhile (the
    fetch keeps running in the background and still fills the screen's cache).
    Returns None when the thread finished or the timeout passed.
    """
    deadline = time.monotonic() + timeout
    while thread.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if buttons is None:
            thread.join(remaining)
        else:
            action = buttons.wait(min(0.05, remaining))
            if action is not None:
                return action
    return None


def wait_prefetch(index: int, thread: threading.Thread, buttons=None):
    """Wait up to PREFETCH_GRACE for a prefetch; returns a button action if one cut it short."""
    action = wait_thread(thread, PREFETCH_GRACE, buttons)
    if action is None and thread.is_alive():
        log.warning(
            "Prefetch for %s still running after %ds, showing cached data",
            all_screens[index].name,
            PREFETCH_GRACE,
        )
    return action


def resolve_target(action, i: int) -> int | None:
    """Turn a button action into a screen index relative to screen `i` (None = no valid target)."""
    n = len(all_screens)
    if action is None:
        return None
    if action == NEXT:
        return (i + 1) % n
    if action == PREV:
        return (i - 1) % n
    if 0 <= action < n:
        return action
    log.warning("Button target screen %d does not exist (only %d screens configured)", action, n)
    return None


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
                # Frames on a fixed beat: the wait shrinks by however long the
                # frame took to draw, so animations advance at an even rate.
                start = time.monotonic()
                deadline = start + screen.interval
                next_frame = start
                while time.monotonic() < deadline:
                    with canvas(device) as draw:
                        screen.draw(draw, device.width, device.height)
                    next_frame += screen.frame_interval
                    now = time.monotonic()
                    if next_frame < now:  # fell behind: skip, don't rush to catch up
                        next_frame = now
                    action = buttons.wait(next_frame - now)
                    if action is not None:
                        break
            else:
                with canvas(device) as draw:
                    screen.draw(draw, device.width, device.height)
                action = buttons.wait(screen.interval)

            target = resolve_target(action, i)
            if target is None:
                # Timer ran out: auto-advance. A button press while waiting for
                # the next screen's data wins over the auto-advance.
                action = wait_prefetch(next_i, prefetch_thread, buttons)
                target = resolve_target(action, i)
                if target is None:
                    i = next_i
                    continue

            # Button press: switch right away. A further press while the target
            # is still fetching skips on from there instead of waiting.
            while True:
                target_screen = all_screens[target]
                log.info("Switching to screen %d (%s)", target, target_screen.name)
                if not has_prefetch(target_screen):
                    break
                started = time.monotonic()
                thread = start_prefetch(target)
                # Only show the loading screen if the data isn't ready almost
                # immediately; otherwise go straight to the screen.
                action = wait_thread(thread, LOADING_DELAY, buttons)
                if action is None and thread.is_alive():
                    show_loading(device, target_screen.name)
                    action = wait_prefetch(target, thread, buttons)
                log.info(
                    "Prefetch for %s took %.1fs",
                    target_screen.name,
                    time.monotonic() - started,
                )
                skip_to = resolve_target(action, target)
                if skip_to is None:
                    break
                target = skip_to
            i = target
    except KeyboardInterrupt:
        pass
    finally:
        buttons.cleanup()


if __name__ == "__main__":
    main()
