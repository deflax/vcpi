"""Exercise the device callback's routing and finished cue mix without hardware."""
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from vcpi.audio.backend import require_native
from vcpi.deck_bank import make_catalog


class NativeOutputRoutingTests(unittest.TestCase):
    def test_sparse_reversed_outputs_and_cue_only_clock(self):
        native = require_native()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        rate, frames = 44100, 64
        path = root / "stereo.wav"
        with wave.open(str(path), "wb") as sample:
            sample.setnchannels(2)
            sample.setsampwidth(2)
            sample.setframerate(rate)
            sample.writeframes(struct.pack("<hh", 8192, -4096) * rate)
        catalog = make_catalog("routing", [{"id": "stereo", "path": str(path)}],
                               sync=False, sync_filter=False, play=True)
        plugin = native.Plugin(catalog, rate, frames, "deck")
        transport = native.Transport(str(root / "track.mmap"), frames, True)
        runner = native.TrackRunner(transport, plugin, rate, frames)
        self.addCleanup(runner.shutdown)
        engine = native.Engine(rate, frames)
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
        physical_peak = float(np.abs(shared).max())  # The direct cue is louder than master.
        self.assertAlmostEqual(engine.stats()["output_peak"], physical_peak)

        cue_only = render(None, (4, 2))
        np.testing.assert_allclose(cue_only[:, [3, 1]], cue, atol=1e-6)
        np.testing.assert_array_equal(cue_only[:, [0, 2]], 0)
        engine.set_cue(-1, 0.5, 1)
        np.testing.assert_array_equal(render(None, (4, 2)), 0)

        # Silencing the clock device must not silence post-master preview on
        # independently clocked phones, nor leak preview onto the clock device.
        buffer = native.CueBuffer(str(root / "phones.mmap"), frames, True)
        engine.attach_cue(buffer)
        engine.set_master_gain(2)  # The remote phones are now louder than that physical peak.
        engine.set_cue(0, 0.5, 1)
        for _ in range(4):
            np.testing.assert_array_equal(render(None, None), 0)
        remote = buffer.read_block(frames, channels=5, pair=(4, 2))
        np.testing.assert_allclose(remote[:, [3, 1]], reference * 0.5, atol=1e-6)
        self.assertGreater(float(np.abs(remote).max()), physical_peak)
        self.assertAlmostEqual(engine.stats()["output_peak"], physical_peak)
        np.testing.assert_array_equal(remote[:, [0, 2, 4]], 0)
