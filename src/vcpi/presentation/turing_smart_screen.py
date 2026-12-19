"""Boot splash and live dashboard for the Turing 3.5-inch Rev A screen."""

from __future__ import annotations

import logging
import select
import struct
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Thread
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

logger = logging.getLogger(__name__)

_VID, _PID = 0x1A86, 0x5722
_SERIAL = "USB35INCHIPSV2"
_WIDTH, _HEIGHT = 480, 320
_CHUNK_SIZE = 4096  # Whole 64-byte USB packets for the Rev A firmware.
_DASHBOARD_INTERVAL = 0.25
_CUE_INTERVAL = 0.10  # Deck status is published at up to 10 Hz.
_SPLASH_INTERVAL = 0.08
_Write = Callable[[bytes | memoryview], int | None]


@dataclass(frozen=True)
class _ScreenConnection:
    write: _Write
    check_connected: Callable[[], None] | None = None


def _send(write: _Write, data: bytes | memoryview) -> None:
    if write(data) != len(data):
        raise OSError("short write to the Turing smart screen")


def _send_bitmap(write: _Write, x: int, y: int, width: int, height: int,
                 pixels: bytes | memoryview) -> None:
    # Four packed 10-bit coordinates, then DISPLAY_BITMAP. Send the header alone.
    bounds = (x << 30) | (y << 20) | ((x + width - 1) << 10) | (y + height - 1)
    _send(write, bounds.to_bytes(5, "big") + b"\xc5")
    time.sleep(0.01)
    frame = memoryview(pixels)
    for offset in range(0, len(frame), _CHUNK_SIZE):
        _send(write, frame[offset:offset + _CHUNK_SIZE])


def _send_logo(write: _Write, stopping: Event) -> None:
    from vcpi.presentation.screen_dashboard import rgb565
    from vcpi.presentation.screen_owl import EYE_BOX, LAST_FRAME, owl_eyes, owl_face

    commands = (
        b"\x00\x00\x00\x00\x00\x6d",  # Screen on.
        (178 << 30).to_bytes(5, "big") + b"\x6e",  # Backlight at 30%, inverted scale.
        struct.pack(">5xBBHH", 121, 103, _WIDTH, _HEIGHT),  # Reverse landscape (180°).
    )

    for command in commands:
        _send(write, command)
    time.sleep(0.05)
    face = owl_face((_WIDTH, _HEIGHT))
    eyes = face.crop(EYE_BOX)
    x, y = EYE_BOX[:2]
    face.paste(owl_eyes(eyes, 0), (x, y))
    _send_bitmap(write, 0, 0, _WIDTH, _HEIGHT, rgb565(face))
    for frame in range(1, LAST_FRAME + 1):
        if stopping.wait(_SPLASH_INTERVAL):
            return
        tile = owl_eyes(eyes, frame)
        _send_bitmap(write, x, y, tile.width, tile.height, rgb565(tile))


def _screen_off(write: _Write) -> None:
    _send(write, b"\x00\x00\x00\x00\x00\x6c")


@contextmanager
def _serial_writer() -> Iterator[_ScreenConnection | None]:
    from serial import Serial
    from serial.tools.list_ports import comports

    for port in comports():
        if (port.vid, port.pid, port.serial_number) == (_VID, _PID, _SERIAL):
            with Serial(port.device, 115200, rtscts=True, write_timeout=2, exclusive=True) as connection:
                poller = select.poll()
                # Hangups and errors are reported even without requesting I/O events.
                poller.register(connection.fileno(), 0)

                def check_connected() -> None:
                    if poller.poll(0):
                        raise OSError("serial port disconnected")

                yield _ScreenConnection(connection.write, check_connected)
                connection.flush()
            return
    yield None


@contextmanager
def _usb_writer() -> Iterator[_ScreenConnection | None]:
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
        next_check = float("-inf")

        def check_connected() -> None:
            nonlocal next_check
            now = time.monotonic()
            if now >= next_check:
                # Standard device GET_STATUS: detect unplugging without sending
                # a display command or touching the panel's current frame.
                device.ctrl_transfer(0x80, 0, 0, 0, 2, timeout=500)
                next_check = now + 1

        yield _ScreenConnection(lambda data: device.write(0x03, data, timeout=2000),
                                check_connected)
    finally:
        usb.util.dispose_resources(device)


def _show_dashboard(write: _Write, host: VcpiCore, stopping: Event,
                    check_connected: Callable[[], None] | None = None) -> None:
    from vcpi.presentation.screen_dashboard import Dashboard, rgb565
    from vcpi.presentation.screen_state import SAMPLE_ERRORS, DecksState, ScreenSampler

    dashboard = Dashboard((_WIDTH, _HEIGHT))
    sampler = ScreenSampler(host)
    previous = None
    failed = False
    while not stopping.is_set():
        if check_connected is not None:
            check_connected()
        now = time.monotonic()
        try:
            sample = sampler.sample(now)
            if sample != previous or dashboard.animating:
                for x, y, image in dashboard.updates(
                    sample.state, previous.state if previous is not None else None, now=now,
                    resources=sample.resources, previous_resources=previous.resources if previous is not None else None,
                    recording=sample.recording, previous_recording=previous.recording if previous is not None else None,
                ):
                    if stopping.is_set():
                        return
                    _send_bitmap(write, x, y, image.width, image.height, rgb565(image))
                previous = sample
            failed = False
        except SAMPLE_ERRORS:
            # A partial update may have reached the panel. Repaint in full next time.
            previous = None
            if not failed:
                logger.exception("Turing dashboard sample failed")
            failed = True
        state = previous.state if previous is not None else None
        cueing = isinstance(state, DecksState) and state.waveform_progress is not None
        next_poll = now + (_CUE_INTERVAL if cueing else _DASHBOARD_INTERVAL)
        stopping.wait(max(0.0, next_poll - time.monotonic()))


def _run_screen(stopping: Event, get_host: Callable[[], VcpiCore | None]) -> None:
    if sys.platform == "darwin":
        writer = _usb_writer
    elif sys.platform == "linux":
        writer = _serial_writer
    else:
        return

    last_error = None
    while not stopping.is_set():
        try:
            with writer() as screen:
                if stopping.is_set():
                    return
                if screen is not None:
                    _send_logo(screen.write, stopping)
                    last_error = None
                    if not stopping.wait(0.25) and (host := get_host()) is not None:
                        _show_dashboard(screen.write, host, stopping, screen.check_connected)
                    _screen_off(screen.write)
                    return
        except ImportError as exc:
            logger.debug("Turing smart screen probe skipped: %s", exc)
            return
        except OSError as exc:
            error = str(exc)
            if error != last_error:
                logger.warning("Turing smart screen unavailable: %s", error)
                last_error = error
        stopping.wait(1)


@contextmanager
def startup_screen() -> Iterator[Callable[[VcpiCore], None]]:
    """Run the USB screen worker, retrying discovery until shutdown."""
    stopping = Event()
    ready = Event()
    host: VcpiCore | None = None

    def show_dashboard(value: VcpiCore) -> None:
        nonlocal host
        host = value
        ready.set()

    def get_host() -> VcpiCore | None:
        ready.wait()
        return None if stopping.is_set() else host

    worker = Thread(target=_run_screen, args=(stopping, get_host),
                    name="turing-smart-screen", daemon=True)
    worker.start()
    try:
        yield show_dashboard
    finally:
        stopping.set()
        ready.set()
        worker.join(timeout=5)
        if worker.is_alive():
            logger.warning("Turing smart screen did not finish shutting down")
