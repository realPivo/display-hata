import logging
import threading
import time

log = logging.getLogger(__name__)

POLL_INTERVAL = 0.02  # seconds between GPIO reads
DEBOUNCE = 0.2  # ignore further presses on the same pin for this long

# A button action is either a screen index to jump to, or one of these.
PREV = "prev"
NEXT = "next"

Action = int | str


class ButtonController:
    # BCM pins of the Waveshare 1.3" OLED HAT.
    DEFAULT_BUTTON_MAP: dict[int, Action] = {
        6: PREV,  # joystick UP -> previous screen
        19: NEXT,  # joystick DOWN -> next screen
        21: 0,  # KEY1 -> screen index 0
        20: 1,  # KEY2 -> screen index 1
        16: 2,  # KEY3 -> screen index 2
    }

    def __init__(self, button_map: dict[int, Action] | None = None):
        self.button_map = dict(self.DEFAULT_BUTTON_MAP if button_map is None else button_map)
        self.interrupt = threading.Event()
        self._lock = threading.Lock()
        self._action: Action | None = None
        self._running = True
        self._setup_gpio()
        self._poll_thread = threading.Thread(target=self._poll, daemon=True)
        self._poll_thread.start()
        log.info(
            "Buttons ready (BCM pin -> action): %s",
            ", ".join(f"{pin}->{action}" for pin, action in self.button_map.items()),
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
            for pin, action in self.button_map.items():
                try:
                    state = GPIO.input(pin)
                except RuntimeError:
                    # GPIO was cleaned up underneath us during shutdown.
                    return
                if prev[pin] == GPIO.HIGH and state == GPIO.LOW:
                    if now - last_press[pin] >= DEBOUNCE:
                        last_press[pin] = now
                        log.info("Button press: pin %d -> %s", pin, action)
                        with self._lock:
                            self._action = action
                            self.interrupt.set()
                    else:
                        log.debug("Ignored bounce on pin %d", pin)
                prev[pin] = state
            time.sleep(POLL_INTERVAL)

    def wait(self, timeout: float) -> Action | None:
        """Sleep up to `timeout` seconds; return the pressed button's action early, else None."""
        if not self.interrupt.wait(timeout):
            return None
        with self._lock:
            action, self._action = self._action, None
            self.interrupt.clear()
        return action

    def cleanup(self):
        self._running = False
        self._poll_thread.join(timeout=1)
        import RPi.GPIO as GPIO

        GPIO.cleanup(list(self.button_map))


class DummyButtonController:
    def wait(self, timeout: float) -> Action | None:
        time.sleep(timeout)
        return None

    def cleanup(self):
        pass


def create_buttons(is_hardware: bool, button_map: dict[int, Action] | None = None):
    if is_hardware:
        try:
            return ButtonController(button_map)
        except Exception:
            log.exception("Button setup failed, continuing without buttons")
    else:
        log.info("Not on Pi hardware, buttons disabled")
    return DummyButtonController()
