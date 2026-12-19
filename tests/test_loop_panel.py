"""Loop Recorder's socket API shares the live recorder without live devices."""

from concurrent.futures import Future
from dataclasses import replace
import json
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from _test_context import enter_context
from vcpi.audio.outputs import OutputRouting
from vcpi.audio.routes import AudioRoute
from vcpi.commands.loop_panel import LOOP_PANEL_REQUEST
from vcpi.loop_recording import LoopRecorder
from vcpi.models import InstrumentTrack, NUM_TRACKS, TrackFocus
from vcpi.server import VcpiServer


class LoopPanelTests(unittest.TestCase):
    outputs: OutputRouting
    host: SimpleNamespace
    route: AudioRoute
    recorder: LoopRecorder
    take: Future
    server: VcpiServer

    def setUp(self):
        tracks = [InstrumentTrack("Keys loop", "", None, source_type="loop", generation=3,
                                  deck={"play": True, "track_id": "previous"}),
                  InstrumentTrack("Bass loop", "", None, source_type="loop", generation=4)]
        engine = SimpleNamespace(tracks=tracks + [None] * (NUM_TRACKS - len(tracks)),
                                 running=True, _closed=False, _failure=None, _health=[1], state_lock=RLock())
        focus = TrackFocus()
        self.outputs = OutputRouting(engine, focus)
        self.host = SimpleNamespace(engine=engine, track_focus=focus, outputs=self.outputs,
                                    timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(bpm=120),
                                                             clock_timeline=lambda: (120, 0, 0)))
        self.route = AudioRoute("Stage Box", "ALSA", (3, 4))
        self.outputs._primary = (self.route.endpoint, None, None, {}, [])
        self.outputs.input_preferences.update({0: self.route, 1: self.route})
        self.outputs.input_routes.update(self.outputs.input_preferences)
        self.outputs._capture_paths.update({0: "capture-1", 1: "capture-2"})
        self.recorder = self.host.loop_recorder = LoopRecorder(self.host)
        self.addCleanup(self.recorder.close)
        self.take = Future()
        self.submit = enter_context(self, patch.object(self.recorder._worker, "submit", side_effect=[self.take, Future()]))
        self.server = VcpiServer(self.host, Path("unused.sock"))

    def request(self, **payload):
        output, _ = self.server._run_command(LOOP_PANEL_REQUEST + " " + json.dumps(payload), "loop-panel")
        return json.loads(output)

    def test_queued_capture_cancels_when_its_source_is_replaced(self):
        self.record()
        self.host.track_focus.select(1)
        self.assertEqual(self.record()["queued"], 2)
        self.host.engine.tracks[1].generation += 1
        self.take.set_result(None)
        self.recorder.poll()
        view = self.request()
        self.assertIsNone(view["queued"])
        self.assertIsNone(view["progress"])
        self.assertIn("track 2 changed", view["status"].lower())
        self.assertEqual(self.submit.call_count, 1)

    def record(self, preview=None):
        target = (preview or self.request())["target"]
        return self.request(action="record", **{key: target[key] for key in ("track", "revision", "generation", "capture")})

    def test_record_and_queue_keep_their_own_targets_and_prior_playback(self):
        view = self.request()
        self.assertIn("Stage Box", view["target"]["capture"])
        self.assertEqual(view["action"], "record")
        self.submit.assert_not_called()
        armed = self.record(view)
        self.assertEqual((armed["progress"]["track"], armed["progress"]["phase"]), (1, "armed"))
        self.assertTrue(self.host.engine.tracks[0].deck["play"])
        self.assertEqual(self.host.engine.tracks[0].deck["track_id"], "previous")

        self.host.track_focus.select(1)
        queued = self.record()
        self.assertEqual((queued["progress"]["track"], queued["queued"], queued["action"]), (1, 2, None))
        self.host.track_focus.select(0)
        self.assertEqual(self.record()["queued"], 2)
        self.assertEqual(self.submit.call_count, 1)
        self.take.set_result(None)
        self.recorder.poll()
        next_view = self.request()
        self.assertEqual((next_view["target"]["track"], next_view["progress"]["track"], next_view["queued"]), (1, 2, None))
        _, take, *_ = self.submit.call_args.args
        self.assertEqual(take.path, "capture-2")

    def test_stale_preview_does_not_record_a_new_focus_track_source_or_input(self):
        initial = self.request()
        self.host.track_focus.select(1)
        self.assertTrue(self.record(initial)["error"])
        self.host.track_focus.select(0)
        self.assertTrue(self.record(initial)["error"])
        current = self.request()
        self.host.engine.tracks[0].generation += 1
        self.assertTrue(self.record(current)["error"])
        current = self.request()
        changed = replace(self.route, channels=(5, 6))
        self.outputs.input_routes[0] = self.outputs.input_preferences[0] = changed
        self.assertTrue(self.record(current)["error"])
        self.assertEqual(self.request()["action"], "record")
        self.submit.assert_not_called()

    def test_readiness_distinguishes_waiting_capture_from_a_recordable_target(self):
        self.host.track_focus.select(2)
        view = self.request()
        self.assertIsNone(view["action"])
        self.assertIn("F7", view["blocker"])
        self.host.track_focus.select(0)
        preview = self.request()
        self.outputs.input_routes.pop(0)
        view = self.request()
        self.assertIn("Stage Box", view["target"]["capture"])
        self.assertIsNone(view["action"])
        self.assertIn("F2", view["blocker"])
        self.assertTrue(self.record(preview)["error"])
        self.outputs.input_routes[0] = self.route
        self.host.engine.running = self.host.engine._health[0] = False
        self.assertIsNone(self.request()["action"])
        self.host.engine.running = self.host.engine._health[0] = True
        self.host.timeline.cached_snapshot.bpm = 19
        view = self.request()
        self.assertIsNone(view["action"])
        self.assertIn("F9", view["blocker"])
        self.submit.assert_not_called()
