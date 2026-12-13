"""Track supervision must outlast the native plugin, not just its render thread."""

import multiprocessing as mp
import tempfile
import unittest
import wave
from functools import partial
from pathlib import Path
from unittest.mock import patch

import psutil

from vcpi.audio.backend import require_native
from vcpi.audio.track_client import TrackWorker
from vcpi.audio.track_owner import _track_owner
from vcpi.deck_bank import make_catalog


def _observe_teardown(report, sample, rate, frames, index, operation, arguments,
                      transport, control, lifeline, output, status):
    backend = require_native()
    runner_type = backend.TrackRunner
    close = lifeline.close
    process = psutil.Process()
    retained = []

    def reader_open():
        return any(file.path == sample for file in process.open_files())

    def make_runner(*args):
        runner = runner_type(*args)
        # A reference to a retired runner must not retain its plugin.
        retained.append(runner)
        report.send(reader_open())
        return runner

    def close_lifeline():
        report.send(reader_open())
        close()

    with report, patch.object(backend, "TrackRunner", make_runner), \
            patch.object(lifeline, "close", close_lifeline):
        _track_owner(rate, frames, index, operation, arguments,
                     transport, control, lifeline, output, status)


class TrackTeardownTests(unittest.TestCase):
    def test_native_deck_reader_released_before_lifeline_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory).resolve() / "audio.wav"
            with wave.open(str(sample), "wb") as audio:
                audio.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
                audio.writeframes(bytes(8192))
            catalog = make_catalog("teardown", [{"id": "audio", "path": str(sample),
                                                  "title": "Audio"}], sync=False, sync_filter=False)
            for teardown in ("shutdown", "eof"):
                observed, report = mp.get_context("spawn").Pipe(duplex=False)
                with self.subTest(teardown=teardown), observed, report:
                    target = partial(_observe_teardown, report, str(sample))
                    with patch("vcpi.audio.track_client._track_owner", target):
                        worker = TrackWorker(44100, 64, 0, "load_deck", {"catalog": catalog})
                    try:
                        if teardown == "eof":
                            worker._control.close()
                            worker._process.join(5)
                    finally:
                        worker.shutdown()
                    self.assertEqual(worker._process.exitcode, 0)
                    self.assertTrue(observed.poll(1), "no reader observation at startup")
                    self.assertTrue(observed.recv(), "native deck did not open the sample")
                    self.assertTrue(observed.poll(1), "no reader observation at teardown")
                    self.assertFalse(observed.recv(), "plugin retained after supervision stopped")
