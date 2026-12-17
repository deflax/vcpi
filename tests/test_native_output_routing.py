"""Exercise the device callback's routing and finished cue mix without hardware."""
import multiprocessing as mp
import resource
import signal
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from vcpi.audio.backend import require_native
from vcpi.audio.control import AudioEngine
from vcpi.deck_bank import make_catalog
from vcpi.models import InstrumentTrack


def reject_oversized_mappings(root):
    # Isolate the process-wide file limit (and any fatal mapping fault).
    native = require_native()
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))
    for kind in (native.Transport, native.CueBuffer):
        try:
            kind(str(root / kind.__name__), 64, True)
        except RuntimeError:
            continue
        raise AssertionError(f"{kind.__name__} accepted an unbacked mapping")


class NativeOutputRoutingTests(unittest.TestCase):
    rate, frames = 44100, 64

    def setUp(self):
        self.native = require_native()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        path = self.root / "stereo.wav"
        with wave.open(str(path), "wb") as sample:
            sample.setnchannels(2)
            sample.setsampwidth(2)
            sample.setframerate(self.rate)
            sample.writeframes(struct.pack("<hh", 8192, -4096) * self.rate)
        self.catalog = make_catalog("routing", [{"id": "stereo", "path": str(path)}],
                                    sync=False, sync_filter=False, play=True)

    def test_mapping_reservation_failure_rejects_staging(self):
        child = mp.get_context("spawn").Process(target=reject_oversized_mappings, args=(self.root,))
        child.start()
        child.join(10)
        if child.is_alive():
            child.kill()
            child.join()
        self.assertEqual(child.exitcode, 0)
        self.assertFalse((self.root / "CueBuffer").exists())

    def test_timing_restart_excludes_pending_request_from_new_baseline(self):
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        path = str(self.root / "timing.mmap")
        transport = self.native.Transport(path, self.frames, True)
        engine.attach(0, transport)
        transport.set_timing_enabled(True)
        engine.render_block()
        transport.set_timing_enabled(False)
        transport.set_timing_enabled(True)
        baseline = transport.stats()["timing"]
        self.assertTrue(baseline["coherent"])

        # Delay the renderer until the new interval has already started.
        plugin = self.native.Plugin(self.catalog, self.rate, self.frames, "deck")
        peer = self.native.Transport(path, self.frames, False)
        runner = self.native.TrackRunner(peer, plugin, self.rate, self.frames)
        self.addCleanup(runner.shutdown)
        runner.barrier()
        self.assertEqual(transport.stats()["submitted"], 1)
        self.assertEqual(transport.stats()["timing"], baseline)
        engine.render_block()
        runner.barrier()
        self.assertEqual(transport.stats()["timing"]["count"], baseline["count"] + 1)

    def test_transport_failure_truncated_mid_character_remains_readable(self):
        transport = self.native.Transport(str(self.root / "failed.mmap"), self.frames, True)
        prefix = "é" * 255  # One remaining byte in the NUL-terminated failure record.
        transport.set_failure(prefix + "é")
        self.assertEqual(transport.stats()["failure"], prefix + "\ufffd")

    def track(self, index):
        plugin = self.native.Plugin(self.catalog, self.rate, self.frames, "deck")
        transport = self.native.Transport(str(self.root / f"track-{index}.mmap"), self.frames, True)
        runner = self.native.TrackRunner(transport, plugin, self.rate, self.frames)
        self.addCleanup(runner.shutdown)
        return transport, runner

    def test_render_progress_does_not_require_a_python_health_refresh(self):
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        signals = mp.RawArray("Q", 2)
        engine.set_shared_signals(signals)
        for expected in range(1, 4):
            engine.render_block()
            self.assertEqual(signals[0], expected)

    def test_signal_export_is_pinned_until_engine_teardown(self):
        engine = self.native.Engine(self.rate, self.frames)
        storage = bytearray(16)
        signals = memoryview(storage).cast("Q")
        engine.set_shared_signals(signals)
        with self.assertRaises(BufferError):
            signals.release()
        replacement = memoryview(bytearray(16)).cast("Q")
        with self.assertRaises(RuntimeError):
            engine.set_shared_signals(replacement)
        replacement.release()
        engine.render_block()
        self.assertEqual(signals[0], 1)
        del engine
        signals.release()

    def test_priority_disarm_rejects_delayed_cue_commands_but_not_replacement(self):
        transport, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        signals = mp.RawArray("Q", 2)
        engine.set_shared_signals(signals)
        engine.attach(0, transport)

        def listen():
            audio = engine.render_block(None, (1, 2), output_rate=48000)
            runner.barrier()
            return audio

        engine.set_cue(0, 1, 0, 1)
        for _ in range(16):
            previous = listen()
        self.assertGreater(float(previous[:, 0].min()), 0.1)
        self.assertGreater(engine.route_peaks()[0][0], 0.1)
        signals[1] = 4
        np.testing.assert_array_equal(listen(), 0)
        self.assertEqual(engine.route_peaks()[0][0], 0)
        engine.set_cue(0, 1, 0, 2)
        np.testing.assert_array_equal(listen(), 0)
        engine.set_cue(0, 1, 0, 4)
        listen()
        engine.set_cue(-1, 0, 0, 3)
        self.assertGreater(float(listen()[:, 0].min()), 0.1)

    def test_sparse_reversed_outputs_and_cue_only_clock(self):
        transport, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, transport)

        def render(*routes):
            block = engine.render_block(*routes)
            runner.barrier()  # The next block consumes this request.
            return block

        for _ in range(16):  # Settle the deck startup ramp.
            render(None, None)
        self.assertEqual(engine.stats()["output_peak"], 0)  # The unrouted master was not heard.
        engine.set_master_gain(0.125)
        reference = render() / 0.125
        self.assertGreater(float(reference[:, 0].min()), 0.1)
        self.assertLess(float(reference[:, 1].max()), -0.05)

        engine.set_track(0, 0.5, False, False)
        engine.set_master_gain(0.25)
        engine.set_cue(0, 0.5, 0.25)
        master = reference * 0.125
        cue = 0.5 * (reference * 0.75 + master * 0.25)
        shared = render((5, 2), (4, 1))
        np.testing.assert_allclose(shared[:, [4, 1]], master, atol=1e-6)
        np.testing.assert_allclose(shared[:, [3, 0]], cue, atol=1e-6)
        np.testing.assert_array_equal(shared[:, 2], 0)
        self.assertAlmostEqual(engine.route_peaks()[0][0], float(np.abs(reference).max()) * 0.375)
        physical_peak = float(np.abs(shared).max())  # The direct cue is louder than master.
        self.assertAlmostEqual(engine.stats()["output_peak"], physical_peak)

        cue_only = render(None, (4, 2))
        np.testing.assert_allclose(cue_only[:, [3, 1]], cue, atol=1e-6)
        np.testing.assert_array_equal(cue_only[:, [0, 2]], 0)
        engine.set_cue(-1, 0.5, 1)
        np.testing.assert_array_equal(render(None, (4, 2)), 0)

        # Silencing the clock device must not silence post-master preview on
        # independently clocked phones, nor leak preview onto the clock device.
        buffer = self.native.CueBuffer(str(self.root / "phones.mmap"), self.frames, True)
        engine.attach_cue(buffer)
        engine.set_master_gain(2)  # The remote phones are now louder than that physical peak.
        engine.set_cue(0, 0.5, 1)
        for _ in range(4):
            np.testing.assert_array_equal(render(None, None), 0)
        remote = buffer.read_block(self.frames, channels=5, pair=(4, 2))
        np.testing.assert_allclose(remote[:, [3, 1]], reference * 0.5, atol=1e-6)
        self.assertGreater(float(np.abs(remote).max()), physical_peak)
        self.assertAlmostEqual(engine.stats()["output_peak"], physical_peak)
        self.assertEqual(engine.route_peaks()[0][0], 0)  # No focus in master-only preview.
        np.testing.assert_array_equal(remote[:, [0, 2, 4]], 0)

    def test_direct_is_pre_eq_and_independent_of_master_cue_mute_and_solo(self):
        source, runner = self.track(0)
        other, second = self.track(15)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, source)

        def render(*args, **kwargs):
            block = engine.render_block(*args, **kwargs)
            runner.barrier()
            second.barrier()
            return block

        for _ in range(16):
            reference = render()
        self.assertGreater(float(reference[:, 0].min()), 0.1)
        engine.attach(0, source, gain=0.25, eq=(6, 0, 0))
        engine.set_master_gain(0.5)
        engine.set_cue(0, 1, 0)
        for _ in range(32):
            block = render((1, 2), (5, 6), direct_channels={0: (8, 3)})
        np.testing.assert_allclose(block[:, [7, 2]], reference, atol=1e-6)
        np.testing.assert_array_equal(block[:, [3, 6]], 0)
        np.testing.assert_allclose(block[:, 4:6], reference * 10 ** (6 / 20), atol=1e-5)
        np.testing.assert_allclose(block[:, :2], block[:, 4:6] * 0.125, atol=1e-6)

        engine.set_track(0, 0, True, False)
        engine.set_cue(0, 0.5, 0.25)
        muted = render((1, 2), (5, 6), direct_channels={0: (3, 4)})
        np.testing.assert_array_equal(muted[:, :2], 0)
        np.testing.assert_allclose(muted[:, 2:4], reference, atol=1e-6)
        np.testing.assert_allclose(muted[:, 4:6], block[:, 4:6] * 0.375, atol=1e-5)
        cue, direct = engine.route_peaks()
        self.assertEqual(engine.track_peaks()[0], 0)
        self.assertAlmostEqual(cue[0], float(np.abs(muted[:, 4:6]).max()))
        self.assertAlmostEqual(direct[0], float(np.abs(reference).max()))
        engine.set_track(0, 1, False, False)
        engine.attach(15, other, gain=0, solo=True)
        routes = {0: (1, 2), 15: (3, 4)}
        first = render(None, direct_channels=routes)
        np.testing.assert_allclose(first[:, :2], reference, atol=1e-6)
        np.testing.assert_array_equal(first[:, 2:], 0)
        cue, direct = engine.route_peaks()
        self.assertEqual(cue, [0] * 16)
        self.assertEqual(direct[15], 0)  # Routed, but not yet producing audio.
        for _ in range(16):
            both = render(None, direct_channels=routes)
        np.testing.assert_allclose(both[:, :2], reference, atol=1e-6)
        np.testing.assert_allclose(both[:, 2:], reference, atol=1e-6)
        self.assertEqual(engine.track_peaks()[0], 0)
        self.assertAlmostEqual(engine.route_peaks()[1][15], float(np.abs(reference).max()))
        engine.attach(0, source, enabled=False)
        self.assertEqual(engine.route_peaks()[1][0], 0)
        disabled = render(None, direct_channels=routes)
        np.testing.assert_array_equal(disabled[:, :2], 0)
        np.testing.assert_allclose(disabled[:, 2:], reference, atol=1e-6)
        other.set_failure("source failed")
        np.testing.assert_array_equal(engine.render_block(None, direct_channels=routes), 0)
        self.assertEqual(engine.route_peaks()[1][15], 0)

    def test_signed_track_and_independent_output_delays(self):
        self.check_impulse_routes(secondary=False)

    def test_signed_track_and_independent_secondary_delays(self):
        self.check_impulse_routes(secondary=True)

    def check_impulse_routes(self, *, secondary):
        path = self.root / "click.wav"
        audio = np.zeros((self.rate, 2), dtype="<i2")
        audio[1031] = (16384, -8192)
        with wave.open(str(path), "wb") as sample:
            sample.setnchannels(2)
            sample.setsampwidth(2)
            sample.setframerate(self.rate)
            sample.writeframes(audio.tobytes())
        self.catalog = make_catalog("click", [{"id": "click", "path": str(path)}],
                                    sync=False, sync_filter=False, play=True)
        early, first = self.track(0)
        late, second = self.track(15)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, early, muted=True, delay_ms=-1.25)
        engine.attach(15, late, gain=0.5, delay_ms=0.75)
        engine.set_cue(15, 0.5, 0.5)
        engine.set_master_gain(0.5)
        calibrations = {-2: 1.75, -1: 0.25, 15: 0.65}
        engine.set_output_delays(calibrations)
        routes = ((2, 1), (3, 4), None, {0: (5, 6), 15: (8, 7)})
        if secondary:
            paths = {i: str(self.root / f"bus-{i}") for i in (-2, -1, 0, 15)}
            engine.attach_output_buses(paths)
            readers = [(self.native.CueBuffer(paths[i], self.frames, False), pair)
                       for i, pair in zip(paths, ((2, 1), (3, 4), (5, 6), (8, 7)))]
            sink = self.native.MultiOutput(readers, self.rate, self.frames)
            self.addCleanup(sink.stop)

        flat = (0, 0, 0)
        settings = [(1, False, False, flat, True, -1000)] * 16  # Empty slots don't count.
        settings[0] = (1, True, False, flat, True, -1.25)
        settings[15] = (0.5, False, False, flat, True, 0.75)
        blocks = []
        for i in range(30):
            # Republishing unchanged settings must not flush a pending click.
            engine.set_mixer(settings, 0.5)
            engine.set_output_delays(calibrations)
            if secondary:
                engine.render_block(None, None)
                if i >= 2:  # The independent reader primes at three graph blocks.
                    blocks.append(sink.render_block())
            else:
                blocks.append(engine.render_block(*routes))
            first.barrier()
            second.barrier()
        output = np.concatenate(blocks)
        reference = output[:, 4:6]  # Earliest loaded strip, pre-mute and undelayed.
        self.assertGreater(reference[:, 0].max(), 0.25)
        self.assertLess(reference[:, 1].min(), -0.125)
        track_frames = round(2.0 * self.rate / 1000)
        for role, pair, gain in ((-2, [1, 0], 0.25), (-1, [2, 3], 0.3125), (15, [7, 6], 1)):
            shift = track_frames + round(calibrations[role] * self.rate / 1000)
            expected = np.zeros_like(reference)
            expected[shift:] = reference[:-shift] * gain
            with self.subTest(role=role):
                np.testing.assert_allclose(output[:, pair], expected, atol=1e-6)
        cue, direct = engine.route_peaks()
        peak = float(np.abs(reference).max())
        self.assertAlmostEqual(cue[15], peak * 0.25)  # The remaining 0.0625 is preview.
        self.assertAlmostEqual(direct[0], peak)
        self.assertAlmostEqual(direct[15], peak)
        # Continue submitting real silent blocks, not transport misses.
        sends = (None, None) if secondary else routes
        for _ in range(self.rate // (2 * self.frames) + 1):
            engine.render_block(*sends)
            first.barrier()
            second.barrier()
        self.assertEqual(engine.route_peaks(), ([0] * 16, [0] * 16))

    def test_track_delay_membership_and_missing_blocks(self):
        source, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, source)

        def listen():
            block = engine.render_block()
            runner.barrier()
            return block

        for _ in range(16):
            reference = listen()
        self.assertGreater(reference[:, 0].min(), 0.1)
        other = self.native.Transport(str(self.root / "disabled"), self.frames, True)
        delay = 40 * 1000 / self.rate
        engine.attach(1, other, enabled=False, delay_ms=-delay)
        block = listen()
        np.testing.assert_array_equal(block[:40], 0)
        np.testing.assert_allclose(block[40:], reference[:24], atol=1e-6)
        engine.attach(1, None)
        np.testing.assert_allclose(listen(), reference, atol=1e-6)

        engine.attach(0, source, delay_ms=delay, eq=(6, 0, 0))
        engine.set_output_delays({-2: delay})
        for _ in range(32):
            steady = listen()
        runner.shutdown()
        engine.render_block()  # Last submitted block.
        np.testing.assert_allclose(engine.render_block(), steady, atol=1e-5)
        tail = engine.render_block()
        np.testing.assert_allclose(tail[:16], steady[:16], atol=1e-5)
        np.testing.assert_array_equal(tail[16:], 0)  # No repeated audio or recursive EQ tail.
        np.testing.assert_array_equal(engine.render_block(), 0)

    def test_muted_ring_meters_follow_focus_and_calibrated_direct_send(self):
        source, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, source)
        for _ in range(16):
            reference = engine.render_block()
            runner.barrier()
        peak = float(np.abs(reference).max())
        self.assertGreater(peak, 0.1)
        engine.set_track(0, 0, True, False)
        engine.set_cue(0, 0.25, 0)
        engine.render_block(None, None)
        runner.barrier()
        self.assertEqual(engine.route_peaks(), ([0] * 16, [0] * 16))  # No destinations.

        engine.attach_output_buses({i: str(self.root / f"bus-{i}") for i in (-1, 0)})
        engine.set_output_delays({0: self.frames * 1000 / self.rate})
        engine.render_block(None, None)
        runner.barrier()
        focus, direct = engine.route_peaks()
        self.assertAlmostEqual(focus[0], peak * 0.25)  # Focus-only ring fast path.
        self.assertEqual(direct[0], 0)
        engine.set_cue(0, 0.25, 1)
        self.assertEqual(engine.route_peaks()[0], [0] * 16)
        engine.set_cue(0, 1, 0.5)
        engine.render_block(None, None)
        runner.barrier()
        focus, direct = engine.route_peaks()
        self.assertAlmostEqual(focus[0], peak * 0.5)
        self.assertAlmostEqual(direct[0], peak)
        self.assertEqual(engine.track_peaks()[0], 0)
        engine.set_cue(15, 1, 0)
        self.assertEqual(engine.route_peaks()[0], [0] * 16)
        engine.attach(0, None)
        self.assertEqual(engine.route_peaks()[1], [0] * 16)

    def test_delay_reset_on_route_changes_stop_and_source_failure(self):
        source, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, source)
        engine.set_cue(0, 1, 0)
        engine.set_output_delays({i: self.frames * 1000 / self.rate for i in (-2, -1, 0)})

        def listen(pair):
            block = engine.render_block((1, 2), (3, 4), direct_channels={0: pair})
            runner.barrier()
            return block

        for _ in range(16):
            reference = listen((5, 6))
        self.assertGreater(reference[:, ::2].min(), 0.1)
        changed = listen((6, 5))
        np.testing.assert_allclose(changed[:, :4], reference[:, :4], atol=1e-6)
        np.testing.assert_array_equal(changed[:, 4:], 0)
        self.assertEqual(engine.route_peaks()[1][0], 0)  # Calibration has not emitted the new send.
        engine.stop()
        self.assertEqual(engine.route_peaks(), ([0] * 16, [0] * 16))
        np.testing.assert_array_equal(listen((6, 5)), 0)
        np.testing.assert_allclose(listen((6, 5))[:, [0, 1, 2, 3, 5, 4]], reference, atol=1e-6)
        source.set_failure("no more audio")
        np.testing.assert_array_equal(engine.render_block((1, 2), (3, 4), direct_channels={0: (6, 5)}), 0)
        self.assertEqual(engine.route_peaks(), ([0] * 16, [0] * 16))

    def test_reject_invalid_delays_without_partial_publication(self):
        source, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, source)
        for _ in range(16):
            reference = engine.render_block()
            runner.barrier()
        for bad in (-1000.1, 1000.1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                engine.attach(0, None, delay_ms=bad)
            with self.assertRaises(ValueError):
                engine.set_mixer([(1, False, False, (0, 0, 0), True, bad)] * 16, 0)
        for role, bad in ((-3, 0), (16, 0), (0, -0.1), (15, 1001), (-1, float("nan"))):
            with self.assertRaises(ValueError):
                engine.set_output_delays({-2: 1000, role: bad})
        np.testing.assert_allclose(engine.render_block(), reference, atol=1e-6)

    def test_direct_requires_disjoint_pairs_and_graph_clock_even_with_cue(self):
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        for routes in ({-1: (5, 6)}, {16: (5, 6)}, {0: (1, 5)}, {0: (5, 4)},
                       {0: (5, 6), 1: (7, 5)}, {0: (5, 5)}, {0: (0, 5)}):
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                engine.render_block((1, 2), (3, 4), direct_channels=routes)
        for cue in (None, (3, 4)):
            with self.subTest(cue=cue), self.assertRaisesRegex(ValueError, "graph sample rate"):
                engine.render_block(None, cue, 48000, {0: (1, 2)})

    def test_secondary_pairs_share_one_device_and_reset_only_replaced_rings(self):
        source, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, source)
        for _ in range(16):
            reference = engine.render_block()
            runner.barrier()
        engine.set_track(0, 0.5, False, False)
        engine.set_master_gain(12)
        engine.set_cue(0, 0.5, 0.25)
        master = np.clip(reference * 6, -1, 1)
        cue = 0.5 * (reference * 0.75 + master * 0.25)
        paths = {i: str(self.root / f"bus-{i}.mmap") for i in (-2, -1, 0, 15)}
        engine.attach_output_buses(paths)
        buffers = {i: self.native.CueBuffer(path, self.frames, False) for i, path in paths.items()}
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.native.MultiOutput([(buffers[0], (1, 2)), (buffers[-1], (3, 2))], self.rate, self.frames)
        sink = self.native.MultiOutput([
            (buffers[-2], (7, 2)), (buffers[-1], (1, 4)),
            (buffers[0], (5, 3)), (buffers[15], (8, 9)),
        ], self.rate, self.frames)
        self.addCleanup(sink.stop)

        def prime():
            for _ in range(4):
                np.testing.assert_array_equal(engine.render_block(None, None), 0)
                runner.barrier()

        prime()
        audio = sink.render_block()
        np.testing.assert_allclose(audio[:, [6, 1]], master, atol=1e-6)
        np.testing.assert_allclose(audio[:, [0, 3]], cue, atol=1e-6)
        np.testing.assert_allclose(audio[:, [4, 2]], reference, atol=1e-6)
        np.testing.assert_array_equal(audio[:, [5, 7, 8]], 0)
        focus, direct = engine.route_peaks()
        peak = float(np.abs(reference).max())
        self.assertAlmostEqual(focus[0], peak * 0.375)
        self.assertAlmostEqual(direct[0], peak)
        self.assertEqual(direct[15], 0)

        # Unchanged readers must keep playing from their queued frames.
        engine.attach_output_buses({i: path for i, path in paths.items() if i != 0})
        self.assertEqual(engine.route_peaks()[1][0], 0)
        remaining = sink.render_block()
        np.testing.assert_allclose(remaining[:, [6, 1]], master, atol=1e-6)
        np.testing.assert_allclose(remaining[:, [0, 3]], cue, atol=1e-6)
        np.testing.assert_array_equal(remaining[:, [4, 2]], 0)
        engine.attach_output_buses(paths)
        prime()
        np.testing.assert_allclose(sink.render_block()[:, [4, 2]], reference, atol=1e-6)
        engine.stop()
        np.testing.assert_array_equal(sink.render_block(), 0)
        prime()
        engine.shutdown()
        np.testing.assert_array_equal(sink.render_block(), 0)

    def test_device_capture_selects_pairs_without_monitoring_into_playback(self):
        def ring(name):
            path = str(self.root / name)
            return (self.native.CueBuffer(path, self.frames, True),
                    self.native.CueBuffer(path, self.frames, False))

        _, playback = ring("playback")
        first, first_reader = ring("capture-first")
        second, second_reader = ring("capture-second")
        device = self.native.MultiOutput(
            [(playback, (1, 2))], self.rate, self.frames,
            [(first, (4, 2)), (second, (2, 1))])
        block = np.tile(np.array([0.125, -0.25, 0.75, 0.5], dtype=np.float32), (self.frames, 1))
        with self.assertRaises(ValueError):
            device.capture_block(block[:, :3].copy())
        for _ in range(4):
            device.capture_block(block)
        np.testing.assert_array_equal(first_reader.read_block(self.frames), block[:, [3, 1]])
        np.testing.assert_array_equal(second_reader.read_block(self.frames), block[:, [1, 0]])
        np.testing.assert_array_equal(device.render_block(), 0)

    def test_missing_block_silences_master_and_cue_and_interrupts_eq_history(self):
        transport, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, transport, eq=(6, 0, 0))
        engine.set_cue(0, 1, 0)
        routes = ((1, 2), (3, 4), None, {0: (5, 6)})
        for _ in range(16):
            engine.render_block(*routes)
            runner.barrier()
        runner.shutdown()  # One submitted block remains, then a deterministic gap.
        last = engine.render_block(*routes)
        self.assertGreater(float(last[:, 0].min()), 0.4)
        np.testing.assert_array_equal(last[:, :2], last[:, 2:4])
        self.assertGreater(float(last[:, 4].min()), 0.1)
        before = transport.stats()
        np.testing.assert_array_equal(engine.render_block(*routes), 0)
        after = transport.stats()
        self.assertEqual(after["misses"], before["misses"] + 1)
        self.assertEqual(after["sequence"], before["sequence"] + 1)
        self.assertEqual(engine.stats()["eligible_tracks"], 1)
        self.assertGreater(engine.track_peaks()[0], 0.4)
        cue, direct = engine.route_peaks()
        self.assertGreater(cue[0], 0.4)
        self.assertGreater(direct[0], 0.1)
        for _ in range(self.rate // (2 * self.frames) + 1):
            engine.render_block(*routes)
        self.assertEqual(engine.track_peaks()[0], 0)
        self.assertEqual(engine.route_peaks(), ([0] * 16, [0] * 16))

        # A real, silent block after the gap must not revive the old EQ tail.
        paused = self.native.Plugin(self.catalog, self.rate, self.frames, "deck")
        paused.set_parameter("play", False)
        successor = self.native.TrackRunner(transport, paused, self.rate, self.frames)
        self.addCleanup(successor.shutdown)
        successor.barrier()
        misses = transport.stats()["misses"]
        np.testing.assert_array_equal(engine.render_block(*routes), 0)
        self.assertEqual(transport.stats()["misses"], misses)

    def test_only_graph_driving_cue_period_must_fit_one_graph_block(self):
        engine = self.native.Engine(192000, 4)
        self.addCleanup(engine.shutdown)
        # One 44.1 kHz frame spans more than four graph frames. At 48 kHz
        # a single device frame fits exactly and is a valid callback period.
        with self.assertRaisesRegex(ValueError, "Unsupported sample rate"):
            engine.render_block(None, (1, 2), output_rate=44100)
        block = engine.render_block(None, (1, 2), output_rate=48000)
        self.assertEqual(block.shape, (1, 2))
        self.assertAlmostEqual(engine.stats()["block_period_ms"], 1000 / 48000)

        # A separate 44.1 kHz reader needs more than a graph block even
        # for one output frame, but does not request work from the graph.
        phones = self.native.CueBuffer(str(self.root / "phones.mmap"), 4, True)
        engine.stop()
        engine.attach_cue(phones)
        transport = self.native.Transport(str(self.root / "small.mmap"), 4, True)
        plugin = self.native.Plugin(self.catalog, 192000, 4, "deck")
        runner = self.native.TrackRunner(transport, plugin, 192000, 4)
        self.addCleanup(runner.shutdown)
        engine.attach(0, transport)
        engine.set_cue(0, 1, 0)
        for _ in range(32):
            engine.render_block()
            runner.barrier()
        frame = phones.read_block(1, ratio=192000 / 44100)
        self.assertGreater(frame[0, 0], 0)
        self.assertLess(frame[0, 1], 0)

    def test_cue_only_resamples_finished_mix_without_reclocking_tracks(self):
        transport, runner = self.track(0)
        engine = self.native.Engine(self.rate, self.frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, transport)
        for _ in range(16):
            reference = engine.render_block()
            runner.barrier()
        self.assertGreater(float(reference[:, 0].min()), 0.1)
        start = transport.stats()["sequence"]
        sink_rate = 48000
        engine.set_cue(0, 0.5, 0.5)
        engine.set_output_delays({-1: 2.5})
        for cue in (None, (3, 4)):
            with self.subTest(cue=cue), self.assertRaisesRegex(ValueError, "graph sample rate"):
                engine.render_block((1, 2), cue, output_rate=sink_rate)

        # Alternate master-preview levels on graph boundaries. Fractional
        # crossings must interpolate, not restart the phase at each callback.
        periods = []
        requested = 0
        for _ in range(160):
            engine.set_master_gain(0.25 if requested % 2 else 1)
            periods.append(engine.render_block(None, (4, 2), output_rate=sink_rate))
            runner.barrier()
            requested = transport.stats()["sequence"] - start
        audio = np.concatenate(periods)
        self.assertEqual(requested, 1 + (len(audio) - 1) * self.rate // (self.frames * sink_rate))
        self.assertEqual(transport.stats()["misses"], 0)
        self.assertAlmostEqual(engine.stats()["block_period_ms"], len(periods[0]) * 1000 / sink_rate)
        np.testing.assert_array_equal(audio[:, [0, 2]], 0)
        # Calibrate in graph frames before device-rate interpolation, which
        # adds its own silent frame of history at startup.
        graph = np.concatenate([np.zeros((1 + round(2.5 * self.rate / 1000), 2)), *(
            reference * (0.3125 if i % 2 else 0.5) for i in range(requested)
        )])
        positions = np.arange(len(audio)) * self.rate / sink_rate
        for source, channel in enumerate((3, 1)):
            expected = np.interp(positions, np.arange(len(graph)), graph[:, source])
            np.testing.assert_allclose(audio[:, channel], expected, atol=1e-6)

        engine.set_cue(-1, 0.5, 0.5)
        np.testing.assert_array_equal(engine.render_block(None, (4, 2), output_rate=sink_rate), 0)
        runner.barrier()
        engine.stop()
        engine.set_master_gain(1)
        np.testing.assert_allclose(engine.render_block(), reference, atol=1e-6)

    def test_disabled_solo_is_silent_on_attach_and_live_mixer_updates(self):
        engine = AudioEngine(self.rate, self.frames)
        runners = []
        for index in (0, 1):
            transport, runner = self.track(index)
            runners.append(runner)
            engine.publish_track(index, InstrumentTrack(
                "deck", "", None, source_type="deck", gain=1 if index == 0 else 0.25,
                enabled=index == 0, solo=index == 1, render_owner=SimpleNamespace(transport=transport)))
        self.addCleanup(engine.shutdown)
        engine.set_cue(1, 1, 0)

        def listen():
            block = engine._native.render_block((1, 2), (3, 4))
            for runner in runners:
                runner.barrier()
            return block[:, :2], block[:, 2:]

        for _ in range(16):
            master, phones = listen()
        self.assertGreater(float(master[:, 0].min()), 0.1)
        np.testing.assert_array_equal(phones, 0)
        self.assertFalse(engine.any_solo())
        self.assertEqual(engine._native.track_peaks()[1], 0)
        self.assertEqual(engine.tracks[1].render_owner.transport.stats()["submitted"], 16)

        engine.set_track_state(1, enabled=True)
        solo, phones = listen()
        np.testing.assert_allclose(solo, master * 0.25, atol=1e-6)
        np.testing.assert_allclose(phones, master, atol=1e-6)
        self.assertGreater(engine._native.route_peaks()[0][1], 0.1)
        engine.enqueue_track_change(1, enabled=False)
        engine.enqueue_track_change(1, gain=0.5)
        engine.flush_controls()
        restored, phones = listen()
        np.testing.assert_allclose(restored, master, atol=1e-6)
        np.testing.assert_array_equal(phones, 0)
        self.assertEqual(engine._native.track_peaks()[1], 0)
        self.assertEqual(engine._native.route_peaks()[0][1], 0)
        engine.set_track_state(1, enabled=True)
        np.testing.assert_allclose(listen()[0], master * 0.5, atol=1e-6)
