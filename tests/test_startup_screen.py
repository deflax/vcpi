"""Exercise the startup logo as a Rev A screen receives it."""

import struct
import sys
import unittest
from contextlib import contextmanager
from threading import Event, Thread
from unittest.mock import patch

from vcpi.presentation.turing_smart_screen import _run_screen, _send_logo


class StartupScreenTests(unittest.TestCase):
    def test_sends_centered_logo_as_a_complete_landscape_frame(self):
        transfers = []

        def write(data):
            transfers.append(bytes(data))
            return len(data)

        _send_logo(write)

        orientation, width, height = struct.unpack(">6xBHH", transfers[2])
        self.assertEqual((orientation, width, height), (102, 480, 320))
        header, *chunks = transfers[3:]
        self.assertEqual(header[-1], 197)
        coordinates = int.from_bytes(header[:-1], "big")
        self.assertEqual((coordinates >> 30, (coordinates >> 20) & 1023), (0, 0))
        self.assertEqual(((coordinates >> 10) & 1023, coordinates & 1023), (479, 319))
        self.assertTrue(all(chunk and len(chunk) % 64 == 0 for chunk in chunks))

        frame = b"".join(chunks)
        self.assertEqual(len(frame), width * height * 2)
        pixels = struct.unpack(f"<{width * height}H", frame)
        background = pixels[0]
        artwork = [divmod(i, width) for i, pixel in enumerate(pixels) if pixel != background]
        colors = {pixels[y * width + x] for y, x in artwork}
        self.assertIn(0xFF06, colors)  # Yellow at the left.
        self.assertIn(0x803B, colors)  # Purple at the right.
        self.assertTrue(
            any((pixel >> 11) <= 2 and ((pixel >> 5) & 63) >= 44 and (pixel & 31) <= 4
                for pixel in colors),
            "expected green in the middle of the logo gradient",
        )
        ys, xs = zip(*artwork)
        self.assertAlmostEqual(min(xs), width - 1 - max(xs), delta=1)
        self.assertAlmostEqual(min(ys), height - 1 - max(ys), delta=1)

    def test_short_pixel_transfer_stops_before_sending_more(self):
        transfers = []

        def write(data):
            transfers.append(len(data))
            return len(data) - 1 if len(data) >= 64 else len(data)

        with self.assertRaisesRegex(OSError, "short write"):
            _send_logo(write)
        self.assertEqual(sum(size >= 64 for size in transfers), 1)

    def test_shutdown_mid_frame_sends_screen_off_after_all_pixels(self):
        writer = {"linux": "_serial_writer", "darwin": "_usb_writer"}.get(sys.platform)
        if writer is None:
            self.skipTest("Turing screen transport is unavailable on this platform")
        stopping = Event()
        transfers = []

        def write(data):
            transfers.append(bytes(data))
            if len(data) >= 64:
                stopping.set()
            return len(data)

        @contextmanager
        def open_screen():
            yield write

        with patch(f"vcpi.presentation.turing_smart_screen.{writer}", open_screen):
            worker = Thread(target=_run_screen, args=(stopping, lambda: None), daemon=True)
            worker.start()
            try:
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive(), "screen worker did not finish")
            finally:
                stopping.set()

        self.assertEqual(len(b"".join(transfers[4:-1])), 480 * 320 * 2)
        self.assertEqual(transfers[-1], b"\x00\x00\x00\x00\x00\x6c")
