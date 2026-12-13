"""Runtime logging changes affect emitted records without replacing handlers."""

from collections import deque
import io
import logging
import os
import pickle
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from vcpi.audio.owner import _OwnerRuntime
from vcpi.audio.protocol import UPDATE_LIMIT
from vcpi.logging_setup import set_log_level
from vcpi.models import InstrumentTrack


class RuntimeLoggingTests(unittest.TestCase):
    def test_debug_enable_disable_preserves_handlers_info_and_warnings(self):
        root = logging.getLogger()
        previous_level = root.level
        previous_environment = os.environ.get("LOG_LEVEL")
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        logger = logging.getLogger("vcpi.runtime_logging_test")
        root.addHandler(handler)
        try:
            set_log_level("INFO")
            logger.debug("hidden-before")
            logger.info("info-before")
            logger.warning("warning-before")
            set_log_level("DEBUG")
            logger.debug("visible-debug")
            self.assertEqual(os.environ["LOG_LEVEL"], "DEBUG")
            set_log_level("INFO")
            logger.debug("hidden-after")
            logger.info("info-after")
            logger.warning("warning-after")
            self.assertEqual(os.environ["LOG_LEVEL"], "INFO")
            self.assertEqual(output.getvalue().splitlines(),
                             ["info-before", "warning-before", "visible-debug",
                              "info-after", "warning-after"])
            self.assertIn(handler, root.handlers)
        finally:
            root.removeHandler(handler)
            root.setLevel(previous_level)
            if previous_environment is None:
                os.environ.pop("LOG_LEVEL", None)
            else:
                os.environ["LOG_LEVEL"] = previous_environment

    def test_invalid_level_leaves_logging_and_worker_inheritance_unchanged(self):
        root = logging.getLogger()
        previous_level = root.level
        previous_environment = os.environ.get("LOG_LEVEL")
        with self.assertRaises(ValueError):
            set_log_level("not-a-level")
        self.assertEqual(root.level, previous_level)
        self.assertEqual(os.environ.get("LOG_LEVEL"), previous_environment)


class WorkerDiagnosticTests(unittest.TestCase):
    def test_oversized_worker_failure_does_not_block_mixer_updates(self):
        prefix = "parameter update failed: "
        cause = "Deck loop needs a playing deck with a beat grid and shared clock"
        worker = Mock(pid=123, misses=0, realtime={},
                      failure=prefix * (UPDATE_LIMIT // len(prefix) + 1) + cause)
        track = InstrumentTrack("Lead", "", None, source_type="vcv", render_owner=worker)
        engine = SimpleNamespace(tracks=[track], _applied_updates=deque(),
                                 refresh_health=Mock(), output_realtime={},
                                 control_error=None, buffer_size=64)
        updates = Mock()
        with patch("vcpi.audio.backend.discover_devices", return_value=[]):
            runtime = _OwnerRuntime(SimpleNamespace(engine=engine), None, None, updates,
                                    SimpleNamespace(value=False))
        with patch("vcpi.audio.owner.time.monotonic", return_value=10):
            runtime.publish_track_health()
        engine._applied_updates.append(("master_gain", 0.5))
        runtime.send_updates()

        messages = [pickle.loads(call.args[0]) for call in updates.send_bytes.call_args_list]
        payload = [update for _, _, _, batch in messages for update in batch]
        failure, = [update[2]["worker_failure"] for update in payload if update[0] == "track"]
        self.assertTrue(failure.startswith(prefix))
        self.assertTrue(failure.endswith(cause))
        self.assertIn("[truncated]", failure)
        self.assertIn(("master_gain", 0.5), payload)


class AppliedKnobLoggingTests(unittest.TestCase):
    def runtime(self):
        track = SimpleNamespace(plugin=None, effects=[], deck={})
        worker = Mock(track=track, failure=None)
        worker.request.return_value = {"result": 0.75}
        track.render_owner = worker
        engine = SimpleNamespace(tracks=[track] + [None] * 7, _applied_updates=deque(),
                                 control_error=None, clear_track=Mock(return_value=track))
        with patch("vcpi.audio.backend.discover_devices", return_value=[]):
            runtime = _OwnerRuntime(SimpleNamespace(engine=engine), None, None, Mock(),
                                    SimpleNamespace(value=False))
        runtime.generations[0] = 1
        return runtime, worker

    def test_failed_and_retired_knob_changes_never_report_success(self):
        runtime, worker = self.runtime()
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            with patch("vcpi.audio.owner.time.monotonic", return_value=10):
                worker.request.side_effect = ValueError("rejected")
                runtime.pending_parameters.append((1, 0, 1, "cutoff", 100, "parameter", None, None))
                runtime.apply_track_parameters()
                self.assertIsNone(worker.failure)
                worker.request.side_effect = None
                runtime.pending_parameters.append((2, 0, 1, "cutoff", 100, "parameter", None, None))
                runtime.apply_track_parameters()
                runtime.generations[0] = 2
                runtime.pending_parameters.append((3, 0, 1, "attack", 800, "parameter", None, None))
                runtime.apply_track_parameters()
                runtime._flush_parameter_logs(force=True)
        self.assertEqual(captured.output, [
            "WARNING:vcpi.audio.owner:track 1 cutoff control failed: rejected"])

    def test_manual_and_automatic_changes_share_a_quiet_period(self):
        runtime, worker = self.runtime()
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            with patch("vcpi.audio.owner.time.monotonic") as clock:
                clock.return_value = 10
                runtime.track_request(0, "set_parameter", name="cutoff", value=1)
                self.assertEqual(captured.records, [])
                clock.return_value = 10.2
                worker.request.return_value = {"result": 0.5}
                runtime.pending_parameters.append(
                    (1, 0, 1, "cutoff", 0.5, "parameter", None, None))
                runtime.apply_track_parameters()
                clock.return_value = 10.4
                runtime._flush_parameter_logs()
                self.assertEqual(captured.records, [])
                clock.return_value = 10.6
                runtime._flush_parameter_logs()
                self.assertEqual([record.args for record in captured.records],
                                 [("track 1", "cutoff", 0.5)])
                runtime._flush_parameter_logs(force=True)
                self.assertEqual(len(captured.records), 1)

    def test_batch_logs_only_accepted_values_and_keeps_targets_separate(self):
        runtime, worker = self.runtime()
        worker.request.return_value = {
            "result": {"values": {"mix": 0.25}, "errors": {"invalid": "rejected"}}}
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            with patch("vcpi.audio.owner.time.monotonic", return_value=10):
                runtime.track_request(
                    0, "set_parameters", fx_index=1, params={"mix": 2, "invalid": 1})
                runtime._cache_master_updates([
                    ("parameter", None, 0, "mix", 0.75, None, None)])
                self.assertEqual(captured.records, [])
            with patch("vcpi.audio.owner.time.monotonic", return_value=11):
                runtime._flush_parameter_logs()
        self.assertEqual([record.args for record in captured.records],
                         [("track 1 fx 2", "mix", 0.25),
                          ("master fx 1", "mix", 0.75)])

    def test_deck_toggle_and_direct_parameter_report_one_final_state(self):
        runtime, worker = self.runtime()
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            with patch("vcpi.audio.owner.time.monotonic") as clock:
                clock.return_value = 10
                worker.request.return_value = {"deck": {"play": True}}
                runtime.track_request(0, "deck_command", action="play_toggle")
                clock.return_value = 10.2
                worker.request.return_value = {"result": False, "deck": {"play": False}}
                runtime.track_request(0, "set_parameter", name="play", value=False)
                clock.return_value = 10.4
                runtime._flush_parameter_logs()
                self.assertEqual(captured.records, [])
                clock.return_value = 10.6
                runtime._flush_parameter_logs()
        self.assertEqual([r.getMessage() for r in captured.records],
                         ["track 1 play -> False"])

    def test_deck_seek_waits_for_commit_and_skips_failed_or_superseded_requests(self):
        runtime, worker = self.runtime()
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            with patch("vcpi.audio.owner.time.monotonic") as clock:
                clock.return_value = 10
                for request_id, position in ((1, 0.2), (2, 0.4), (3, 0.6)):
                    worker.request.return_value = {
                        "result": position,
                        "deck": {"request_id": request_id, "loading": True},
                    }
                    runtime.track_request(0, "set_parameter", name="seek", value=position)
                runtime._observe_deck_log(0, {
                    "request_id": 2, "loading": False, "error": "", "position": 0.4})
                runtime._observe_deck_log(0, {
                    "request_id": 3, "loading": False, "error": "read failed"})
                worker.request.return_value = {"deck": {"request_id": 4, "loading": True}}
                runtime.track_request(0, "deck_command", action="seek", value=20)
                clock.return_value = 11
                runtime._flush_parameter_logs()
                self.assertEqual(captured.records, [])
                runtime._observe_deck_log(0, {
                    "request_id": 4, "loading": False, "error": "", "position": 2.5})
                clock.return_value = 12
                runtime._flush_parameter_logs()
        self.assertEqual([r.getMessage() for r in captured.records],
                         ["track 1 seek -> 2.5"])

    def test_jog_logs_seek_only_after_it_lands_or_phase_when_playing(self):
        runtime, worker = self.runtime()
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            worker.request.return_value = {"result": True, "deck": {"request_id": 1, "loading": True}}
            runtime.track_request(0, "deck_command", action="jog", value=(1, 1))
            runtime._flush_parameter_logs(force=True)
            self.assertEqual(captured.records, [])
            status = {"request_id": 1, "loading": False, "error": "", "position": 0.25}
            runtime._observe_deck_log(0, status)
            worker.request.return_value = {"result": False, "deck": {**status, "phase_offset": 0}}
            runtime.track_request(0, "deck_command", action="jog", value=(1, 1))
            runtime._flush_parameter_logs(force=True)
            self.assertEqual([r.getMessage() for r in captured.records], ["track 1 seek -> 0.25"])

            worker.request.return_value = {"result": None, "deck": {**status, "phase_offset": 0.5}}
            runtime.track_request(0, "deck_command", action="jog", value=(1, 1))
            runtime._flush_parameter_logs(force=True)
        self.assertEqual([r.getMessage() for r in captured.records],
                         ["track 1 seek -> 0.25", "track 1 phase_offset -> 0.5"])

    def test_deck_index_logs_the_committed_song_title(self):
        runtime, worker = self.runtime()
        loading = {"request_id": 1, "loading": True, "error": "",
                   "index": 1, "track_title": "First Song"}
        with self.assertLogs("vcpi.audio.owner", level="INFO") as captured:
            worker.request.return_value = {"result": 1, "deck": loading}
            runtime.track_request(0, "set_parameter", name="index", value=2)
            runtime._flush_parameter_logs(force=True)
            self.assertEqual(captured.records, [])

            runtime._observe_deck_log(0, {
                **loading, "loading": False, "index": 2, "track_title": "Second Song"})
            runtime._flush_parameter_logs(force=True)
        self.assertEqual([r.getMessage() for r in captured.records],
                         ["track 1 index -> 2 (Second Song)"])



if __name__ == "__main__":
    unittest.main()
