"""Loop takes through the capture ring, daemon commands, and deck playback."""

import io
from pathlib import Path
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import patch

import numpy as np

from vcpi.audio.backend import require_native
from vcpi.commands.cli import HostCLI
from vcpi.deck_bank import make_catalog
from vcpi.host import VcpiCore


class LoopRecordingTests(unittest.TestCase):
    root: Path
    native: Any
    rate = 8000
    bpm = 384
    duration = 16 * 60 / bpm

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vcpi-loop-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.native = require_native()

    def test_rec_pins_focus_for_both_takes_and_keeps_mixer_and_session_state(self):
        block = 1024
        host = VcpiCore(sample_rate=self.rate, buffer_size=block,
                        session_path=str(self.root / "session.json"))
        self.addCleanup(host.shutdown, save=False)
        host.loop_recorder.directory = self.root / "loops"
        output = io.StringIO()
        cli = HostCLI(host, stdout=output, owns_host=False)

        cli.onecmd("track 1 loop")
        cli.onecmd('track 2 loop --name "Synth loop"')
        cli.onecmd("focus 2")
        cli.onecmd("rec")
        self.assertIn("Loop track 2 has no active input", output.getvalue())
        self.assertEqual(host._loaded_track(1).deck["state"], "empty")
        host.engine.set_track_state(1, gain=0.36, eq_mid=2)
        worker = host._loaded_track(1).worker_pid

        path = str(self.root / "capture")
        writer = self.native.CueBuffer(path, block, True)
        adc = self.native.MultiOutput([], self.rate, block, [(writer, (2, 1))])
        pcm = np.full((block, 2), 0.25, dtype=np.float32)
        pcm[:, 1] = -0.5

        def drive_until(predicate):
            deadline = time.monotonic() + 3
            while True:
                adc.capture_block(pcm)
                host.loop_recorder.poll()
                track = host._loaded_track(1)
                if predicate(track):
                    return track
                self.assertLess(time.monotonic(), deadline, host.loop_recorder.status)
                time.sleep(0.01)

        with (patch.object(host.outputs, "loop_capture_path", side_effect={0: path, 1: path}.get),
              patch.object(host.timeline, "clock_timeline",
                           side_effect=lambda: (self.bpm, 3.99999, time.monotonic()))):
            cli.onecmd("focus 3")
            cli.onecmd("rec")
            self.assertIn("Focused track 3 is not a loop track", output.getvalue())
            cli.onecmd("focus 2")
            host.loop_recorder.request_from_midi()
            cli.onecmd("focus 1")
            host.loop_recorder.poll()
            self.assertIn("armed for track 2", host.loop_recorder.status)
            cli.onecmd("focus 2")
            cli.onecmd("rec")
            self.assertIn("Next take queued for track 2", output.getvalue())
            cli.onecmd("focus 1")
            for bars in ("4 bars", "3 bars", "2 bars", "1 bar"):
                message = f"Recording track 2: {bars} left."
                drive_until(lambda _: message in host.loop_recorder.status)
                output.seek(0)
                output.truncate()
                cli.onecmd("rec status")
                self.assertIn(message, output.getvalue())
            first = drive_until(lambda track: track.deck["play"])
            pcm *= 0.5
            first_file = Path(first.deck["tracks"][0]["path"])
            second = drive_until(lambda track: track.deck["tracks"][0]["path"] != str(first_file))
            second_file = Path(second.deck["tracks"][0]["path"])

        self.assertEqual(set(host.loop_recorder.directory.iterdir()), {first_file, second_file})
        self.assertEqual(host._loaded_track(0).deck["state"], "empty")
        self.assertAlmostEqual(second.deck["duration"], self.duration)
        self.assertAlmostEqual(second.deck["bpm"], self.bpm)
        self.assertEqual((second.worker_pid, second.name, second.source_type), (worker, "Synth loop", "loop"))
        self.assertAlmostEqual(second.gain, 0.36)
        self.assertAlmostEqual(second.eq_mid, 2)
        cli.onecmd("rec status")
        self.assertIn(second_file.name, output.getvalue())

        host.save_session()
        host.restore_session(start_audio=False)
        empty, restored = host._loaded_track(0), host._loaded_track(1)
        self.assertEqual(restored.source_type, "loop")
        self.assertTrue(restored.deck["play"])
        self.assertEqual(restored.deck["tracks"][0]["path"], str(second_file))
        self.assertEqual((empty.source_type, empty.deck["state"]), ("loop", "empty"))

    def test_empty_deck_promotes_in_place_and_wraps_the_whole_take(self):
        block = 256
        plugin = self.native.Plugin(make_catalog("empty", [], loop_source=True), self.rate, block, "deck")
        transport = self.native.Transport(str(self.root / "transport"), block, True)
        runner = self.native.TrackRunner(transport, plugin, self.rate, block)
        self.addCleanup(runner.shutdown)
        np.testing.assert_array_equal(runner.render_once(), 0)

        path = self.root / "loop.wav"
        entry = {"id": "take", "path": str(path), "title": "Take", "loop_bpm": self.bpm}
        catalog = make_catalog("take", [entry], loop_source=True, play=True)
        with self.assertRaises((ValueError, RuntimeError)):
            plugin.update_deck_catalog(catalog)
        np.testing.assert_array_equal(runner.render_once(), 0)
        samples = np.full((round(self.rate * self.duration), 2), 0.25, dtype=np.float32)
        self.native.save_loop(str(path), samples, self.rate, self.bpm)
        plugin.update_deck_catalog(catalog)
        before = plugin.deck_status()
        self.assertEqual((before["track_id"], before["position"], before["beat_offset"]), ("take", 0, 0))
        for _ in range(len(samples) // block * 3):
            runner.render_once()
        self.assertGreater(plugin.deck_status()["song_wraps"], 1)
        audio = runner.render_once()
        self.assertGreater(float(audio.min()), 0.2)
        self.assertLess(float(audio.max()), 0.3)
