"""Startup logo and shutdown blanking for the Turing 3.5-inch Rev A screen."""

import logging
import struct
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Event, Thread

from vcpi.presentation.logo import LOGO, logo_colour

logger = logging.getLogger(__name__)

_VID, _PID = 0x1A86, 0x5722
_SERIAL = "USB35INCHIPSV2"
_WIDTH, _HEIGHT = 480, 320
_CHUNK_SIZE = 4096  # Whole 64-byte USB packets for the Rev A firmware.
_Write = Callable[[bytes | memoryview], int | None]


def _rgb565(red: int, green: int, blue: int) -> bytes:
    return struct.pack("<H", ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3))


def _logo_frame() -> bytes:
    logo = LOGO.splitlines()
    columns = max(map(len, logo))
    scale = (_WIDTH - 48) // columns
    left = (_WIDTH - columns * scale) // 2
    top = (_HEIGHT - len(logo) * scale) // 2
    bg_red, bg_green, bg_blue = 16, 24, 34
    background = _rgb565(bg_red, bg_green, bg_blue)
    blank_cell = background * scale
    blank_row = background * _WIDTH
    rows = [blank_row] * top
    left_pad = background * left
    for y, line in enumerate(logo):
        row = [left_pad]
        for x, cell in enumerate(line):
            if cell == " ":
                row.append(blank_cell)
                continue
            red, green, blue = logo_colour(x, y, columns, len(logo))
            if cell == "░":
                # Blend the terminal's shaded blocks into the LCD background.
                red, green, blue = (red + bg_red) // 2, (green + bg_green) // 2, (blue + bg_blue) // 2
            row.append(_rgb565(red, green, blue) * scale)
        row.append(background * (_WIDTH - left - len(line) * scale))
        rows.extend([b"".join(row)] * scale)
    rows.extend([blank_row] * (_HEIGHT - len(rows)))
    return b"".join(rows)


def _send(write: _Write, data: bytes | memoryview) -> None:
    if write(data) != len(data):
        raise OSError("short write to the Turing smart screen")


def _send_logo(write: _Write) -> None:
    frame = memoryview(_logo_frame())
    commands = (
        b"\x00\x00\x00\x00\x00\x6d",  # Screen on.
        (178 << 30).to_bytes(5, "big") + b"\x6e",  # Backlight at 30%, inverted scale.
        struct.pack(">5xBBHH", 121, 102, _WIDTH, _HEIGHT),  # Landscape orientation.
    )

    for command in commands:
        _send(write, command)
    time.sleep(0.05)
    # Four packed 10-bit coordinates, then DISPLAY_BITMAP. Send the header alone.
    _send(write, (((_WIDTH - 1) << 10) | (_HEIGHT - 1)).to_bytes(5, "big") + b"\xc5")
    time.sleep(0.01)
    for offset in range(0, len(frame), _CHUNK_SIZE):
        _send(write, frame[offset:offset + _CHUNK_SIZE])


def _screen_off(write: _Write) -> None:
    _send(write, b"\x00\x00\x00\x00\x00\x6c")


@contextmanager
def _serial_writer() -> Iterator[_Write | None]:
    from serial import Serial
    from serial.tools.list_ports import comports

    for port in comports():
        if (port.vid, port.pid, port.serial_number) == (_VID, _PID, _SERIAL):
            with Serial(port.device, 115200, rtscts=True, write_timeout=2, exclusive=True) as connection:
                yield connection.write
                connection.flush()
            return
    yield None


@contextmanager
def _usb_writer() -> Iterator[_Write | None]:
    from libusb_package import get_libusb1_backend
    import usb.core
    import usb.util

    backend = get_libusb1_backend()
    if backend is None:
        logger.debug("Turing smart screen probe skipped: libusb unavailable")
        yield None
        return
    device = usb.core.find(backend=backend, idVendor=_VID, idProduct=_PID, serial_number=_SERIAL)
    if device is None:
        yield None
        return
    try:
        # Claim the CDC data interface without detaching Apple's serial driver.
        usb.util.claim_interface(device, 1)
        yield lambda data: device.write(0x03, data, timeout=2000)
    finally:
        usb.util.dispose_resources(device)


def _update_screen(update: Callable[[_Write], None]) -> bool:
    if sys.platform == "darwin":
        writer = _usb_writer
    elif sys.platform == "linux":
        writer = _serial_writer
    else:
        return False

    try:
        with writer() as write:
            if write is None:
                return False
            update(write)
        return True
    except ImportError as exc:
        logger.debug("Turing smart screen probe skipped: %s", exc)
    except OSError as exc:
        logger.warning("Turing smart screen unavailable: %s", exc)
    return False


def _run_screen(stopping: Event) -> None:
    if not stopping.is_set() and _update_screen(_send_logo):
        # Reopen the display only after the bitmap transfer has finished.
        stopping.wait()
        _update_screen(_screen_off)


@contextmanager
def startup_screen() -> Iterator[None]:
    """Draw without delaying startup and turn off the screen on clean exit."""
    stopping = Event()
    worker = Thread(target=_run_screen, args=(stopping,), name="turing-smart-screen", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stopping.set()
        worker.join(timeout=5)
        if worker.is_alive():
            logger.warning("Turing smart screen did not finish shutting down")
