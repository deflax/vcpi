"""Exercise the startup logo as a Rev A screen receives it."""

import struct
import sys
import unittest
from contextlib import contextmanager
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from vcpi.models import ScreenPages, TrackFocus
from vcpi.presentation.turing_smart_screen import _run_screen, _send_logo, _show_dashboard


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

    def test_stationary_deck_status_still_sends_marquee_bitmaps(self):
        stopping = Event()
        now = 0.0
        transfers = []
        pages = ScreenPages()
        pages.select("decks")
        track = SimpleNamespace(name="Deck", source_type="deck", deck={
            "track_title": "An Artist - A title too long for the decks page",
        })
        host = SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                               engine=SimpleNamespace(tracks=[track], underruns=0))

        def wait(delay):
            nonlocal now
            now += delay
            if now >= 1.4:
                stopping.set()

        def write(data):
            transfers.append(bytes(data))
            return len(data)

        clock = SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None)
        with patch.object(stopping, "wait", wait), patch("vcpi.presentation.turing_smart_screen.time", clock):
            _show_dashboard(write, host, stopping)

        # Decode the Rev A bitmap headers; animation must not resend a full page.
        frames = [int.from_bytes(data[:5], "big") for data in transfers if len(data) == 6 and data[-1] == 197]
        self.assertEqual(frames[0], (479 << 10) | 319)
        self.assertGreaterEqual(len(frames), 3)
        self.assertEqual(set(frames[1:]), {(32 << 30) | (84 << 20) | (447 << 10) | 131})
