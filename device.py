from PIL import Image

# Reverses the bit order of a byte: Pillow packs 1-bit pixels MSB-first, the
# SH1106 wants the top pixel of each 8-pixel column in the LSB.
_BIT_REVERSE = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))


def create_device(emulator=False, gif_file=None):
    # Check for GIF request first
    if gif_file:
        from luma.emulator.device import gifanim

        return gifanim(filename=gif_file, width=128, height=64, mode="1")

    elif emulator or not is_raspberry_pi():
        from luma.emulator.device import pygame

        return pygame(width=128, height=64, mode="1")

    else:
        from luma.core.interface.serial import spi

        serial = spi(port=0, device=0, gpio_DC=24, gpio_RST=25)
        return fast_sh1106()(serial, rotate=2)


def sh1106_pages(image: Image.Image) -> list[bytes]:
    """Pack a 1-bit image into SH1106 pages: one byte per column, 8 rows per byte.

    luma.oled does this with a per-pixel Python loop (~8000 lookups per frame,
    tens of ms on a Pi Zero); transposing lets Pillow pack the bits in C.
    """
    width, height = image.size
    # After the transpose, row x holds column x top to bottom, packed into
    # height/8 bytes; byte p of that row is page p of column x.
    data = image.transpose(Image.Transpose.TRANSPOSE).tobytes().translate(_BIT_REVERSE)
    pages = height // 8
    return [data[p::pages] for p in range(pages)]


def fast_sh1106():
    """luma's sh1106 with C-speed bit packing that only sends the pages that changed."""
    from luma.oled.device import sh1106

    class FastSH1106(sh1106):
        def __init__(self, *args, **kwargs):
            self._sent: list[bytes | None] = []
            super().__init__(*args, **kwargs)

        def display(self, image):
            assert image.mode == self.mode
            assert image.size == self.size
            pages = sh1106_pages(self.preprocess(image))
            if len(self._sent) != len(pages):
                self._sent = [None] * len(pages)
            for p, data in enumerate(pages):
                if data == self._sent[p]:
                    continue
                self.command(0xB0 + p, 0x02, 0x10)
                self.data(list(data))
                self._sent[p] = data

        def show(self):
            self._sent = []  # display RAM may have changed while off: resend all
            super().show()

    return FastSH1106


def is_raspberry_pi():
    try:
        with open("/proc/device-tree/model") as f:
            return "raspberry pi" in f.read().lower()
    except FileNotFoundError:
        return False
