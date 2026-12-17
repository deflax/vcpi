"""Focused signal-path diagnostics without any MIDI ports or audio owners."""

from threading import RLock
from types import SimpleNamespace
import unittest

from vcpi.audio.routes import AudioRoute
from vcpi.audio.cue import CueStatus
from vcpi.audio_state import PluginSnapshot
from vcpi.models import InstrumentTrack, NUM_TRACKS, TrackFocus
from vcpi.presentation.screen_signal_check import signal_check_state
from vcpi.sequencer import SequenceBank


class SignalCheckTests(unittest.TestCase):
    def setUp(self):
        self.track = InstrumentTrack("Bass", "", PluginSnapshot(1, name="Cardinal"),
                                     source_type="vcv", vcv_patch_path="/patches/Pulse.vcv")
        tracks = [None] * NUM_TRACKS
        tracks[5] = self.track
        # No running/failure getters, RPCs, or serialization methods on this cache.
        self.engine = SimpleNamespace(tracks=tracks, state_lock=RLock(), master_effects=[],
                                      master_gain=1.0, _closed=False, _failure=None, _health=[1, 0],
                                      audio_output_name="Stage Box", audio_output_index=3)
        self.host = SimpleNamespace(engine=self.engine, track_focus=TrackFocus(),
                                    outputs=SimpleNamespace(master_route=AudioRoute("Stage Box", "ALSA"),
                                                            route_is_active=lambda route, *, running: running,
                                                            cue=SimpleNamespace(snapshot=CueStatus)),
                                    channel_map={}, sequencer=SimpleNamespace(banks=[]),
                                    midi=SimpleNamespace(inputs=[], beatstep=SimpleNamespace(input_port_name=None)))
        self.host.track_focus.select(5)

    def assert_notice(self, text, severity):
        state = signal_check_state(self.host)
        self.assertEqual((state.notice, state.severity), (text, severity))
        return state

    def test_missing_generic_midi_route_or_input_is_not_proof_of_silence(self):
        clean = self.assert_notice("No known blocker", "neutral")
        self.assertEqual((clean.number, clean.name), (6, "Bass"))
        self.assertIn("No generic route", dict(clean.stages)["MIDI input"])
        self.host.channel_map.update({0: 0, 3: 5, 15: 5})
        self.host.midi.inputs = [SimpleNamespace(port_name=None)]
        disconnected = self.assert_notice("No known blocker", "neutral")
        midi = dict(disconnected.stages)["MIDI input"]
        self.assertIn("Ch 4,16", midi)
        self.assertIn("no generic input open", midi)
        self.host.midi.inputs[0].port_name = "Keys"
        self.host.sequencer.banks = [None, SequenceBank(linked_track=5)]
        self.host.midi.beatstep = SimpleNamespace(input_port_name="BeatStep Pro",
                                             profile=SimpleNamespace(sequence_channels=(4, 5, 6)))
        connected = self.assert_notice("No known blocker", "neutral")
        midi = dict(connected.stages)["MIDI input"]
        for path in ("Ch 4,16", "Keys", "seq bank 2", "BeatStep ch 6"):
            self.assertIn(path, midi)
        self.assertNotIn("open", midi)

    def test_deck_internal_playback_needs_neither_instrument_nor_midi(self):
        self.track.source_type = "deck"
        self.track.plugin = None
        self.track.deck = {"play": True, "track_id": "first", "track_title": "first.wav",
                           "song_labels": {"first": "DJ - Opening"}}
        state = self.assert_notice("No known blocker", "neutral")
        stages = dict(state.stages)
        self.assertIn("Internal playback", stages["MIDI input"])
        self.assertIn("MIDI optional", stages["MIDI input"])
        self.assertEqual(stages["Source"], "Deck: DJ - Opening")
        self.track.deck["play"] = False
        self.assert_notice("Deck paused", "warning")

    def test_failed_selection_keeps_current_song_eligible(self):
        self.track.source_type = "deck"
        self.track.deck = {"track_id": "first", "track_title": "Opening", "requested_track_id": "second",
                           "play": True, "ready": True, "error": "Cannot open second song"}
        state = self.assert_notice("No known blocker", "neutral")
        self.assertEqual(dict(state.stages)["Source"], "Deck selection failed; still on Opening")
        self.track.deck["play"] = False
        self.assert_notice("Deck paused", "warning")
        self.track.deck.update(ready=False, error="Read failed")
        self.assert_notice("Deck error: Read failed", "error")

    def test_known_failures_outrank_stopped_and_muted(self):
        self.engine._failure = "device lost"
        self.engine._health[0] = 0
        self.track.worker_failure = "patch crashed"
        self.track.source_type = "deck"
        self.track.deck = {"error": "Cannot decode A; invalid frame", "play": True}
        self.track.muted = True
        self.assert_notice("Audio owner failed: device lost", "error")
        self.engine._failure = None
        self.assert_notice("Worker failed: patch crashed", "error")
        self.track.worker_failure = None
        self.assert_notice("Deck error: Cannot decode A; invalid frame", "error")
        del self.track.deck["error"]
        state = self.assert_notice("Audio stopped", "warning")
        self.assertIn("Stopped", dict(state.stages)["Output"])
        self.engine._health[0] = 1
        self.assert_notice("Muted", "warning")

    def test_running_cue_does_not_unblock_the_focused_master_path(self):
        self.host.outputs.master_route = None
        self.host.outputs.cue.snapshot = lambda: CueStatus(route=AudioRoute("Phones", "ALSA"), armed=True)
        state = self.assert_notice("Master output closed", "warning")
        self.assertEqual(dict(state.stages)["Output"], "Stopped: closed")

    def test_mute_and_solo_block_the_focused_track_not_every_track(self):
        self.engine.tracks[0] = InstrumentTrack("Keys", "", None, source_type="deck", solo=True, enabled=False)
        self.assert_notice("No known blocker", "neutral")
        self.engine.tracks[9] = InstrumentTrack("Drums", "", None, source_type="deck", solo=True)
        self.track.muted = True
        self.assert_notice("Muted", "warning")
        self.track.muted = False
        self.assert_notice("Solo on track 10: Drums", "warning")
        self.track.solo = True
        self.assert_notice("No known blocker", "neutral")

    def test_missing_source_and_zero_gain_are_reported(self):
        self.engine.master_gain = 0
        self.track.gain = 0
        self.track.plugin = None
        self.assert_notice("No instrument", "warning")
        self.track.plugin = PluginSnapshot(2, name="Cardinal")
        self.assert_notice("Track gain zero", "warning")
        self.track.gain = 0.8
        self.assert_notice("Master gain zero", "warning")
        self.host.track_focus.select(15)
        state = self.assert_notice("Empty track", "warning")
        self.assertEqual((state.number, state.name), (16, "Empty"))
        self.assertEqual(dict(state.stages)["Source"], "Empty")

    def test_focused_source_track_and_master_chains_keep_signal_order(self):
        self.track.effects = [PluginSnapshot(2, name="Delay"), PluginSnapshot(3, name="Reverb")]
        self.engine.master_effects = [PluginSnapshot(4, path_to_plugin_file="/plugins/EQ.vst3"),
                                      PluginSnapshot(5, name="Limiter")]
        self.engine.master_gain = 0.5
        state = signal_check_state(self.host)
        self.assertEqual([label for label, _ in state.stages],
                         ["MIDI input", "Source", "Track FX", "Master", "Output"])
        stages = dict(state.stages)
        self.assertEqual(stages["Source"], "VCV: Pulse / Cardinal")
        self.assertEqual(stages["Track FX"], "Delay -> Reverb; gain 0.8")
        self.assertEqual(stages["Master"], "EQ -> Limiter; gain 0.5")
        self.assertEqual(stages["Output"], "Running: Stage Box (ALSA) ch 1 2")
