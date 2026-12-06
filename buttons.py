import logging
import threading
import time

log = logging.getLogger(__name__)

POLL_INTERVAL = 0.02  # seconds between GPIO reads
DEBOUNCE = 0.2  # ignore further presses on the same pin for this long


class ButtonController:
    DEFAULT_BUTTON_MAP = {
        21: 0,  # KEY1 -> screen index 0
        20: 1,  # KEY2 -> screen index 1
        16: 2,  # KEY3 -> screen index 2
    }

    def __init__(self, button_map: dict[int, int] | None = None):
        self.button_map = dict(self.DEFAULT_BUTTON_MAP if button_map is None else button_map)
        self.interrupt = threading.Event()
        self.target_index: int | None = None
        self._running = True
        self._setup_gpio()
        self._poll_thread = threading.Thread(target=self._poll, daemon=True)
        self._poll_thread.start()
        log.info(
            "Buttons ready (BCM pin -> screen index): %s",
            ", ".join(f"{pin}->{idx}" for pin, idx in self.button_map.items()),
        )

    def _setup_gpio(self):
        import RPi.GPIO as GPIO

        GPIO.setwarnings(False)
        GPIO.setmode(GPIO.BCM)
        for pin in self.button_map:
            GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

    def _poll(self):
        import RPi.GPIO as GPIO

        prev = {pin: GPIO.HIGH for pin in self.button_map}
        last_press = {pin: 0.0 for pin in self.button_map}
        while self._running:
            now = time.monotonic()
            for pin, index in self.button_map.items():
                try:
                    state = GPIO.input(pin)
                except RuntimeError:
                    # GPIO was cleaned up underneath us during shutdown.
                    return
                if prev[pin] == GPIO.HIGH and state == GPIO.LOW:
                    if now - last_press[pin] >= DEBOUNCE:
                        last_press[pin] = now
                        log.info("Button press: pin %d -> screen %d", pin, index)
                        self.target_index = index
                        self.interrupt.set()
                    else:
                        log.debug("Ignored bounce on pin %d", pin)
                prev[pin] = state
            time.sleep(POLL_INTERVAL)

    def wait(self, timeout: float) -> bool:
        """Sleep up to `timeout` seconds; return True early if a button was pressed."""
        if self.interrupt.wait(timeout):
            self.interrupt.clear()
            return True
        return False

    def cleanup(self):
        self._running = False
        self._poll_thread.join(timeout=1)
        import RPi.GPIO as GPIO

        GPIO.cleanup(list(self.button_map))


class DummyButtonController:
    def __init__(self):
        self.target_index = None

    def wait(self, timeout: float) -> bool:
        time.sleep(timeout)
        return False

    def cleanup(self):
        pass


def create_buttons(is_hardware: bool, button_map: dict[int, int] | None = None):
    if is_hardware:
        try:
            return ButtonController(button_map)
        except Exception:
            log.exception("Button setup failed, continuing without buttons")
    else:
        log.info("Not on Pi hardware, buttons disabled")
    return DummyButtonController()
