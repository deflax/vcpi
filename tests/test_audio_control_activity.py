"""Screen-follow activity at the CLI/MIDI audio control boundary."""

import pickle
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.cue import HeadphoneCue
from vcpi.audio.protocol import AudioProcessError
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot, TrackSnapshot


class AudioControlActivityTests(unittest.TestCase):
    def setUp(self):
        engine = self.engine = RemoteAudioEngine.__new__(RemoteAudioEngine)
        engine.tracks = [TrackSnapshot("Deck", "", PluginSnapshot(1), source_type="deck", generation=2),
                         TrackSnapshot("Patch", "", PluginSnapshot(2), source_type="pd", generation=3), None]
        engine._closed = engine._closing = False
        engine._failure = None
        engine._health = [0.0] * 8 + [10.0]
        engine._process = SimpleNamespace(exitcode=None, pid=None)
        engine._rpc_lock = threading.Lock()
        engine._input_lock = threading.Lock()
        engine._state_condition = threading.Condition()
        engine._events = queue.Queue(maxsize=32)
        engine._last_input = 0
        engine._exchange = Mock(return_value=None)  # No owner process or hardware.
        self.pages = []

        def activity(page, track, control):
            self.assertFalse(engine._rpc_lock.locked())
            self.assertFalse(engine._input_lock.locked())
            self.pages.append((page, track, control.name) if control else page if track is None else (page, track))

        engine.on_control_activity = activity

    def test_only_enabled_strips_participate_in_solo(self):
        track = self.engine.tracks[0]
        track.solo = True
        track.enabled = False
        self.assertFalse(self.engine.any_solo())
        track.enabled = True
        track.muted = True
        self.assertTrue(self.engine.any_solo())

    def test_saturated_integrated_cue_disarms_without_waiting_for_a_barrier(self):
        engine = self.engine
        engine._signals = [0, 0]
        engine._events = queue.Queue(maxsize=2)
        cue = HeadphoneCue(engine, SimpleNamespace(snapshot=lambda: (0,)))
        cue.open("shared", integrated=True, armed=True)
        cue.set_mix(0.5)
        cue.arm(False)
        self.assertIn("queue full", cue.snapshot().error)
        self.assertIsNone(cue.snapshot().route)
        for _ in range(2):
            stale = pickle.loads(engine._events.get_nowait())
            self.assertLess(stale[0], engine._signals[1])
        cue.open("new", integrated=True, armed=True)
        replacement = pickle.loads(engine._events.get_nowait())
        self.assertGreaterEqual(replacement[0], engine._signals[1])
        self.assertTrue(cue.snapshot().armed)
        self.assertIsNone(engine.failure)

    def test_successful_audio_mixer_and_deck_requests(self):
        engine = self.engine
        engine.start()
        engine.stop()
        engine.set_master_gain(0.75)
        for field in ("gain", "trim_db", "eq_low", "eq_mid", "eq_high", "muted", "solo"):
            engine.set_track_state(1, **{field: 1})
        engine.request("load_deck", track_index=0, catalog={})
        engine.request("update_deck_catalog", track_index=0, catalog={})
        engine.request("sort_deck", track_index=0)
        engine.deck_command(0, "cue")
        engine.set_parameter(0, "index", 2)
        self.assertEqual(self.pages, ["overview"] * 2 + ["mixer"] * 8 + ["decks"] * 4 + [("playlist", 0)])

    def test_failed_requests_and_unrelated_edits_do_not_follow(self):
        engine = self.engine
        engine._exchange.side_effect = ValueError("owner rejected command")
        with self.assertRaises(ValueError):
            engine.start()
        with self.assertRaises(ValueError):
            engine.deck_command(0, "loop_toggle")
        engine._exchange.side_effect = None
        engine.set_parameter(0, "mix", 1, fx_index=0)
        engine.set_parameter(None, "mix", 1, fx_index=0)
        engine.set_parameter(1, "pitch", 1)
        engine.set_track_state(0, name="Deck A")
        engine.request("diagnose")
        engine._exchange.return_value = {"values": {}, "errors": {"bad": "unknown parameter"}}
        engine.set_parameters(0, {"bad": 1})
        self.assertEqual(self.pages, [])

    def test_queue_acceptance_follows_only_current_control_targets(self):
        engine = self.engine
        engine.enqueue_deck_command(0, "play_toggle", generation=2)
        engine.enqueue_deck_selection(0, 1, "song", generation=2)
        engine.enqueue_param_change(0, "pitch", 1)
        engine.enqueue_param_change(0, "loop_bars", 8)
        engine.enqueue_deck_command(0, "loop_toggle", generation=2)
        engine.enqueue_track_change(0, generation=2, trim_db=2)
        engine.enqueue_master_gain(0.5)
        engine.enqueue_track_change(0, generation=1, gain=1)
        engine.enqueue_deck_command(0, "cue", generation=1)
        engine.enqueue_deck_command(0, "loop_toggle", generation=1)
        engine.enqueue_deck_command(1, "cue", generation=3)
        engine.enqueue_param_change(1, "pitch", 2)
        engine.enqueue_param_change(0, "mix", 0.5, fx_index=0)
        engine.enqueue_track_change(2, gain=0.5)
        engine.enqueue_track_change(0, name="Deck A")
        engine.tracks[0].worker_failure = "worker exited"
        engine.enqueue_param_change(0, "pitch", 2)
        engine.enqueue_deck_selection(0, 1, "song", generation=2)
        self.assertEqual(self.pages, [
            "decks", ("playlist", 0), "decks", ("session", 0), ("session", 0), "mixer", "mixer",
        ])

    def test_nudge_release_and_cleanup_do_not_steal_screen_focus(self):
        self.engine.enqueue_deck_command(0, "k2_nudge_start", -1, generation=2)
        self.pages.append("track")  # The user selected another track while holding the pad.
        self.engine.enqueue_deck_command(0, "k2_nudge", 1, generation=2)
        self.engine.enqueue_deck_command(0, "k2_nudge_end", generation=2)
        self.assertEqual(self.pages, ["decks", "track"])

    def test_instrument_knob_and_cli_parameter_follow_but_inserts_and_stale_knobs_do_not(self):
        engine = self.engine
        engine.tracks[1].plugin = PluginSnapshot(8, parameters={"cutoff": ParameterSnapshot()})
        engine.enqueue_param_change(1, "cutoff", 0.2, generation=2)
        engine.enqueue_param_change(1, "cutoff", 0.2, generation=3, fx_index=0, fx_token=8)
        self.assertEqual(self.pages, [])
        engine.enqueue_param_change(1, "cutoff", 0.4, generation=3)
        engine.set_parameter(1, "cutoff", 0.7)
        self.assertEqual(self.pages, [("track", 1, "cutoff"), ("track", 1, "cutoff")])

    def test_full_queue_does_not_report_discarded_control(self):
        engine = self.engine
        engine._events = queue.Queue(maxsize=1)
        engine.enqueue_track_change(1, muted=True)
        with self.assertLogs("vcpi.audio.client", level="ERROR"), self.assertRaises(AudioProcessError):
            engine.enqueue_deck_command(0, "cue")
        self.assertEqual(self.pages, ["mixer"])

    def test_clock_packets_notes_and_background_updates_do_not_follow(self):
        engine = self.engine
        engine._events = queue.Queue(maxsize=2)
        self.assertTrue(engine.enqueue_deck_clock(0, 120, 1, 2))
        self.assertFalse(engine.enqueue_deck_clock(0, 120, 2, 3))
        engine.enqueue_midi(1, SimpleNamespace(dict=lambda: {"type": "note_on", "note": 60}))
        engine.set_deck_clock(0, 120, 2, 3)
        engine._epoch = 0
        engine._apply_updates(0, 1, [("master_gain", 0.7)])
        self.assertEqual(self.pages, [])
