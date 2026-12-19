"""Exercise the startup logo, dashboard updates, and screen hotplug."""

import errno
import os
import struct
import sys
import unittest
from contextlib import contextmanager
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vcpi.audio.cue import CueStatus
from vcpi.models import ScreenPages, TrackFocus
from vcpi.presentation.turing_smart_screen import (
    _run_screen,
    _ScreenConnection,
    _send_logo,
    _serial_writer,
    _show_dashboard,
    _usb_writer,
)


def _deck_host(*tracks):
    pages = ScreenPages()
    pages.select("decks")
    return SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                           timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(bpm=120)),
                           loop_recorder=SimpleNamespace(progress=None),
                           engine=SimpleNamespace(tracks=tracks, underruns=0))


class StartupScreenTests(unittest.TestCase):
    def test_splash_eyes_drift_then_rotate_in_sync(self):
        frames = []
        orientation = []

        def write(data):
            if len(data) == 11:
                orientation.append(struct.unpack(">6xBHH", data))
            if len(data) == 6 and data[-1] == 197:
                coordinates = int.from_bytes(data[:-1], "big")
                bounds = tuple((coordinates >> shift) & 1023 for shift in (30, 20, 10, 0))
                frames.append((bounds, bytearray()))
            elif len(data) >= 64:
                self.assertEqual(len(data) % 64, 0)
                frames[-1][1].extend(data)
            return len(data)

        def highlights(bounds, data):
            x, y, right, bottom = bounds
            width, height = right - x + 1, bottom - y + 1
            pixels = struct.unpack(f"<{width * height}H", data)
            # Compare the yellow spiral pixels relative to each eye centre.
            return tuple({(dx, dy) for dy in range(-26, 27) for dx in range(-26, 27)
                          if pixels[(cy + dy - y) * width + cx + dx - x] == 0xFF06}
                         for cx, cy in ((201, 140), (279, 134)))

        stopping = Event()
        with patch.object(stopping, "wait", return_value=False), \
                patch("vcpi.presentation.turing_smart_screen.time.sleep"):
            _send_logo(write, stopping)

        self.assertEqual(orientation, [(103, 480, 320)])
        self.assertEqual(frames[0][0], (0, 0, 479, 319))
        landscape = struct.unpack("<153600H", frames[0][1])
        for side in (slice(0, 120), slice(360, 480)):
            self.assertGreater(len({c for y in range(320) for c in landscape[y * 480:(y + 1) * 480][side]}), 1)
        for bounds, _ in frames[1:]:
            self.assertEqual(bounds, (160, 96, 319, 175))
        initial, drifting, *_, locked, final = [highlights(*frame) for frame in frames]
        self.assertTrue(all(initial + drifting + locked + final))
        self.assertNotEqual(initial[0], initial[1])
        self.assertNotEqual(drifting[0], drifting[1])
        self.assertNotEqual(initial[0], drifting[0])
        self.assertNotEqual(initial[1], drifting[1])
        self.assertEqual(locked[0], locked[1])
        self.assertEqual(final[0], final[1])
        self.assertNotEqual(locked[0], final[0])

    def test_short_pixel_transfer_stops_before_sending_more(self):
        transfers = []

        def write(data):
            transfers.append(len(data))
            return len(data) - 1 if len(data) >= 64 else len(data)

        with self.assertRaisesRegex(OSError, "short write"):
            _send_logo(write, Event())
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
            yield _ScreenConnection(write)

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

    def test_discovers_late_screen_and_redraws_after_write_failure(self):
        stopping = Event()
        frame_header = ((479 << 10) | 319).to_bytes(5, "big") + b"\xc5"
        initial_frames = 0
        transfers = []
        host = _deck_host()

        def disconnected_write(data):
            nonlocal initial_frames
            if data == frame_header:
                initial_frames += 1
                if initial_frames == 2:
                    raise OSError(errno.EIO, "Input/output error")
            return len(data)

        def reconnected_write(data):
            transfers.append(bytes(data))
            return len(data)

        connections = iter((None, _ScreenConnection(disconnected_write),
                            None, _ScreenConnection(reconnected_write)))

        @contextmanager
        def open_screen():
            yield next(connections)

        waits = iter(range(40))

        def wait(_):
            next(waits)  # Bound the worker loop if the dashboard never redraws.
            if transfers.count(frame_header) == 2:
                stopping.set()
            return stopping.is_set()

        module = "vcpi.presentation.turing_smart_screen"
        with patch(f"{module}.sys", SimpleNamespace(platform="linux")), \
                patch(f"{module}._serial_writer", open_screen), \
                patch.object(stopping, "wait", wait), self.assertLogs(module, level="WARNING"):
            _run_screen(stopping, lambda: host)

        headers = [i for i, data in enumerate(transfers) if data == frame_header]
        self.assertEqual(len(headers), 2)  # Splash and fresh full dashboard.
        self.assertEqual(sum(map(len, transfers[headers[-1] + 1:-1])), 480 * 320 * 2)
        self.assertEqual(transfers[-1], b"\x00\x00\x00\x00\x00\x6c")

    @unittest.skipUnless(sys.platform == "linux", "requires Linux serial hangup")
    def test_idle_dashboard_detects_serial_hangup_without_writing(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, slave)
        port = SimpleNamespace(vid=0x1A86, pid=0x5722, serial_number="USB35INCHIPSV2",
                               device=os.ttyname(slave))
        stopping = Event()

        with os.fdopen(master, "rb", buffering=0) as peer:
            def unplug(_):
                self.assertFalse(peer.closed, "worker missed the hangup while idle")
                peer.close()

            with patch("serial.tools.list_ports.comports", return_value=[port]), \
                    patch.object(stopping, "wait", unplug), \
                    self.assertRaisesRegex(OSError, "serial port disconnected"):
                with _serial_writer() as screen:
                    _show_dashboard(len, _deck_host(), stopping, screen.check_connected)

    def test_idle_usb_dashboard_detects_unplug_without_another_frame(self):
        now = 0.0
        stopping = Event()
        device = Mock()
        device.write.side_effect = lambda _, data, **kwargs: len(data)

        def get_status(*args, **kwargs):
            if now >= 1:
                raise OSError(errno.ENODEV, "USB screen disconnected")
            return bytes(2)

        def wait(interval):
            nonlocal now
            now += interval
            self.assertLessEqual(now, 1, "idle USB dashboard missed the disconnect")
            return False

        device.ctrl_transfer.side_effect = get_status
        usb = SimpleNamespace(core=SimpleNamespace(find=lambda **kwargs: device), util=Mock())
        modules = {"usb": usb, "usb.core": usb.core, "usb.util": usb.util,
                   "libusb_package": SimpleNamespace(get_libusb1_backend=object)}
        clock = SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None)
        with (patch.dict(sys.modules, modules),
              patch("vcpi.presentation.turing_smart_screen.time", clock),
              patch.object(stopping, "wait", wait),
              self.assertRaisesRegex(OSError, "USB screen disconnected")):
            with _usb_writer() as screen:
                _show_dashboard(screen.write, _deck_host(), stopping, screen.check_connected)

    def test_pages_update_cpu_and_memory_independently_and_recover_after_read_failures(self):
        stopping = Event()
        now = 0.0
        transfers = []
        cpu_samples = (0.0, 0.0, 0.2, 99.9, OSError(), 0.0, 99.9)
        mem_samples = (100.0, 99.9, 76.8, OSError(), 61.2, 61.0, 58.2)
        host = SimpleNamespace(
            screen_pages=ScreenPages(), track_focus=TrackFocus(),
            loop_recorder=SimpleNamespace(progress=None),
            outputs=SimpleNamespace(master_route=None, cue=SimpleNamespace(snapshot=CueStatus)),
            engine=SimpleNamespace(underruns=0, _closed=False, _health=[0, 0], _failure=None, audio_output_name=None, tracks=()),
            timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(
                bpm=120.0, active_source="internal", source="internal", running=False, beat=0.0, status="internal",
            )),
        )

        def wait(delay):
            nonlocal now
            now += delay
            if now == 2.25:
                host.screen_pages.select("decks")
            if now > 6:
                stopping.set()

        def write(data):
            if len(data) == 6 and data[-1] == 197:
                transfers.append((now, int.from_bytes(data[:5], "big")))
            return len(data)

        clock = SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None)
        sampler = "vcpi.presentation.screen_state"
        with patch.object(stopping, "wait", wait), patch("vcpi.presentation.turing_smart_screen.time", clock), \
                patch(f"{sampler}.psutil.cpu_percent", side_effect=cpu_samples), \
                patch(f"{sampler}.psutil.virtual_memory", side_effect=[
                    value if isinstance(value, OSError) else SimpleNamespace(percent=value) for value in mem_samples
                ]):
            _show_dashboard(write, host, stopping)

        full = (479 << 10) | 319
        _, (_, cpu), (_, mem), *_ = transfers
        self.assertNotEqual(cpu, mem)
        self.assertEqual(transfers, [
            (0, full), (1, cpu), (2, mem), (2.25, full), (3, cpu), (3, mem), (4, cpu), (4, mem), (6, cpu), (6, mem),
        ])

    def test_bad_dashboard_sample_forces_a_complete_redraw_on_recovery(self):
        stopping = Event()
        track = SimpleNamespace(name="Deck", source_type="deck", deck={"track_title": "Track"})
        host = _deck_host(track)
        # Only the middle sample exceeds Pillow's measurement budget.
        titles = iter(("X" * 101, "Track", None))
        transfers = []

        def wait(_):
            if (title := next(titles)) is None:
                stopping.set()
            else:
                track.deck["track_title"] = title

        def write(data):
            if len(data) == 6:
                transfers.append(int.from_bytes(data[:5], "big"))
            return len(data)

        with patch.object(stopping, "wait", wait), patch("PIL.ImageFont.MAX_STRING_LENGTH", 100), \
                self.assertLogs("vcpi.presentation.turing_smart_screen"):
            _show_dashboard(write, host, stopping)
        self.assertEqual(transfers, [(479 << 10) | 319] * 2)

    def test_stationary_deck_sends_marquee_bitmaps_at_panel_poll_rate(self):
        stopping = Event()
        now = 0.0
        transfers = []
        track = SimpleNamespace(name="Deck", source_type="deck", deck={
            "track_title": "An Artist - A title too long for the decks page",
        })
        host = _deck_host(track)

        def wait(delay):
            nonlocal now
            now += delay
            if now >= 2:
                stopping.set()

        def write(data):
            if len(data) == 6 and data[-1] == 197:
                transfers.append((now, int.from_bytes(data[:5], "big")))
            return len(data)

        clock = SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None)
        with (patch.object(stopping, "wait", wait), patch("vcpi.presentation.turing_smart_screen.time", clock),
              patch("vcpi.presentation.screen_state.psutil.cpu_percent", side_effect=OSError),
              patch("vcpi.presentation.screen_state.psutil.virtual_memory", side_effect=OSError)):
            _show_dashboard(write, host, stopping)

        # After the initial pause, send only the title region at 4 Hz.
        full = (479 << 10) | 319
        self.assertEqual(transfers[0], (0, full))
        self.assertEqual([when for when, _ in transfers[1:]], [1.25, 1.5, 1.75])
        region = transfers[1][1]
        self.assertNotEqual(region, full)
        self.assertTrue(all(bounds == region for _, bounds in transfers[2:]))

    def test_cue_zoom_polls_faster_and_sends_only_changed_regions(self):
        stopping = Event()
        now = 0.0
        frames = [(now, [])]
        levels = bytes((130, 170, 20)) * 256
        deck = dict(track_title="Track", play=True, position=30, duration=120, waveform=levels)
        host = _deck_host(SimpleNamespace(name="Deck", source_type="deck", deck=deck))

        def wait(delay):
            nonlocal now
            now += delay
            match len(frames):
                case 1:
                    deck.update(play=False, waveform_detail=(levels, 0.5))
                case 2:
                    deck.update(position=30.15, waveform_detail=(levels, 0.54))
                case 3:
                    deck["waveform_detail"] = (levels[3:] + bytes((90, 130, 50)), 0.54)
                case 4:
                    pass  # The stationary sample should not write anything.
                case 5:
                    deck["play"] = True
                case 7:
                    stopping.set()
            frames.append((now, []))

        def write(data):
            if len(data) == 6 and data[-1] == 197:
                bounds = int.from_bytes(data[:5], "big")
                frames[-1][1].append(tuple((bounds >> shift) & 1023 for shift in (30, 20, 10, 0)))
            return len(data)

        def sleep(delay):
            nonlocal now
            now += delay

        clock = SimpleNamespace(monotonic=lambda: now, sleep=sleep)
        with (patch.object(stopping, "wait", wait), patch("vcpi.presentation.turing_smart_screen.time", clock),
              patch("vcpi.presentation.screen_state.psutil.cpu_percent", side_effect=OSError),
              patch("vcpi.presentation.screen_state.psutil.virtual_memory", side_effect=OSError)):
            _show_dashboard(write, host, stopping)

        self.assertEqual([round(when, 2) for when, _ in frames[:-1]], [0, 0.25, 0.35, 0.45, 0.55, 0.65, 0.90])
        self.assertEqual(frames[2][1], [(128, 250, 159, 254), (224, 256, 287, 313)])
        self.assertEqual(frames[3][1], [(32, 256, 447, 313)])
        self.assertEqual(frames[4][1], [])
        self.assertEqual(frames[6][1], [])
