"""Cached CLI/completion and actual routed MIDI bytes for native deck controls."""

import base64
from dataclasses import replace
import io
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from rich.console import Console

from vcpi.audio.control import AudioEngine
from vcpi.audio.cue import HeadphoneCue
from vcpi.controllers.akai_midimix import KNOB_CCS, MUTE_NOTES, SOLO_NOTES, MidiMixController
from vcpi.controllers.held_midi import HeldNudges
from vcpi.controllers.midi_input import MidiInputController
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot, apply_deck_status
from vcpi.commands.cli import HostCLI
from vcpi.presentation.client_display import display_response
from vcpi.commands.completion import complete_line
from vcpi.deps import HAS_MIDO
from vcpi.models import InstrumentTrack, TrackFocus
from vcpi.sessions.snapshot import snapshot


def deck_track(generation=7):
    plugin = PluginSnapshot(1, name="Deck", parameters={
        "index": ParameterSnapshot(kind="int", range=(1, 257)),
        "seek": ParameterSnapshot(range=(0, 100), units="s"),
        "nudge": ParameterSnapshot(range=(-1, 1)),
        "play": ParameterSnapshot(kind="bool", is_boolean=True),
        "pitch": ParameterSnapshot(range=(-16, 16), units="%"),
        "sync": ParameterSnapshot(kind="bool", is_boolean=True, range=(0, 1)),
        "phase_offset": ParameterSnapshot(range=(-0.5, 0.5), units="beats"),
        "loop": ParameterSnapshot(kind="bool", is_boolean=True, range=(0, 1)),
        "loop_bars": ParameterSnapshot(
            range=(1/32, 32), units="bars",
            valid_values=("1/32", "1/16", "1/8", "1/4", "1/2", "1", "2", "4", "8", "16", "32")),
    }, values={"index": 1, "seek": 12.5, "play": False, "pitch": 0.0,
               "nudge": 0.0, "sync": True, "phase_offset": 0.25})
    track = InstrumentTrack("Deck A", "/bank.json", plugin,
                            source_type="deck", generation=generation)
    track.deck = {
        "bank_path": "/bank.json", "bank_id": "set", "track_id": "first",
        "track_title": "Opening title", "requested_track_id": "second",
        "request_id": 4, "state": "loading", "play": False,
        "position": 12.5, "duration": 100, "cue": 2.0, "pitch": -1.25,
        "nudge": 0, "sync": False, "phase_offset": 0.25, "error": "",
        "sync_filter": False,
        "tracks": [{"id": str(i), "title": f"Title {i}", "path": f"/music/{i}.wav"}
                   for i in range(257)],
    }
    return track


class DeckCLITests(unittest.TestCase):
    def setUp(self):
        self.track = deck_track()
        self.engine = SimpleNamespace(
            tracks=[self.track] + [None] * 7, master_effects=[], channel_map={},
            deck_command=Mock(), set_parameter=Mock(return_value=2),
            request=Mock(side_effect=AssertionError("read must be cache-only")))
        self.host = SimpleNamespace(engine=self.engine, track_focus=TrackFocus(),
                                    outputs=SimpleNamespace(input_preference=lambda index: None,
                                                            output_preference=lambda target: None),
                                    prepare_deck_load=Mock(return_value=("catalog", None)),
                                    load_deck_catalog=Mock(return_value=self.track))
        self.output = io.StringIO()
        self.cli = HostCLI(self.host, stdout=self.output, owns_host=False)

    def test_invalid_transport_grammar_does_not_mutate_deck(self):
        for invalid in ("cue extra", "reanalyze extra", "seek", "seek xx", "seek 1 2",
                        "rewind extra", "phrase", "phrase next extra", "phrase sideways",
                        "phase", "phase extra", "phase reset extra", "loop extra"):
            self.cli.onecmd("track 1 deck " + invalid)
        self.engine.deck_command.assert_not_called()
        self.host.load_deck_catalog.assert_not_called()
        self.assertIn("Error:", self.output.getvalue())

    def test_phrase_jump_reports_whether_a_target_was_accepted(self):
        self.engine.deck_command.side_effect = (True, False)
        self.cli.onecmd("track 1 deck phrase next")
        self.engine.deck_command.assert_called_with(0, "phrase_next")
        self.cli.onecmd("track 1 deck phrase previous")
        self.engine.deck_command.assert_called_with(0, "phrase_previous")
        self.assertIn("phrase jump accepted", self.output.getvalue())
        self.assertIn("No phrase jump available", self.output.getvalue())

    def test_sort_bpm_reports_new_current_slot(self):
        self.engine.request = Mock(return_value=4)
        self.engine.tracks[2] = self.track
        self.cli.onecmd("track 3 deck sort bpm")
        self.engine.request.assert_called_once_with("sort_deck", track_index=2)
        self.assertIn("current slot: 4", self.output.getvalue())

    def test_sort_requires_literal_bpm_and_a_loaded_deck(self):
        for invalid in ("sort", "sort BPM", "sort title", "sort bpm extra"):
            with self.subTest(invalid=invalid):
                self.output.seek(0)
                self.output.truncate()
                self.cli.onecmd("track 1 deck " + invalid)
                self.assertIn("expected sort bpm", self.output.getvalue())
        self.cli.onecmd("track 2 deck sort bpm")
        self.assertIn("Track 2 is not a deck", self.output.getvalue())
        self.engine.request.assert_not_called()
        self.host.load_deck_catalog.assert_not_called()

    def test_loop_size_completion_set_and_cached_state(self):
        self.assertEqual(set(complete_line(self.cli, "set 1 loop_bars ")["matches"]),
                         {"1/32", "1/16", "1/8", "1/4", "1/2", "1", "2", "4", "8", "16", "32"})
        for text, bars in (("1/32", 1/32), ("1/16", 1/16), ("1/8", 0.125),
                           ("1/4", 0.25), ("1/2", 0.5)):
            with self.subTest(text=text):
                self.output.seek(0)
                self.output.truncate()
                self.engine.set_parameter.return_value = bars
                self.cli.onecmd(f"set 1 loop_bars {text}")
                self.engine.set_parameter.assert_called_with(0, "loop_bars", bars, fx_index=None)
                self.assertEqual(self.output.getvalue().strip(), f"loop_bars = {text}")
                apply_deck_status(self.track, {"loop_bars": bars})
                self.cli.onecmd("get 1 loop_bars")
                self.assertIn(f"loop_bars = {text} bars", self.output.getvalue())

    def test_loop_completes_and_reads_cached_request(self):
        self.assertEqual(set(complete_line(self.cli, "set 1 loop ")["matches"]),
                         {"true", "false"})
        for state, requested in (("armed", True), ("looping", True), ("resize queued", True),
                                 ("exit queued", False), ("off", False)):
            with self.subTest(state=state):
                self.output.seek(0)
                self.output.truncate()
                apply_deck_status(self.track, {"loop_state": state})
                self.cli.onecmd("get 1 loop")
                self.assertIn(f"loop = {requested}", self.output.getvalue())

    def test_deck_load_accepts_paths_with_spaces_and_preserves_quoted_whitespace(self):
        for path, expected in (
                ("/music/Live Set", "/music/Live Set"),
                ('"/music/Live  Set"', "/music/Live  Set"),
                ("'/music/Live  Set'", "/music/Live  Set"),
                (r"/music/Live\ Set", "/music/Live Set")):
            with self.subTest(path=path):
                self.output.seek(0)
                self.output.truncate()
                self.cli.onecmd(
                    f'track 1 deck {path} --name "Room A" --no-sync-filter --bpm-hint 174')
                self.assertIn("track 1 = Deck A", self.output.getvalue())
                self.host.prepare_deck_load.assert_called_once_with(
                    expected, bpm_hint=174, sync_filter=False)
                self.host.load_deck_catalog.assert_called_once_with(0, "catalog", "Room A")
                self.host.prepare_deck_load.reset_mock()
                self.host.load_deck_catalog.reset_mock()

    def test_malformed_analysis_hint_options_do_not_replace_loaded_deck(self):
        for suffix in ("--bpm-hint", "--bpm-hint nope",
                       "--bpm-hint --name DnB", "--bpm-hint 174 --bpm-hint 83",
                       "--bpm-hint 174 extra", "--bpm-hint 174 --unknown 1",
                       "--no-sync-filter --no-sync-filter", "--no-sync-filter false",
                       "--bpm-hint --no-sync-filter 174"):
            with self.subTest(suffix=suffix):
                self.output.seek(0)
                self.output.truncate()
                self.cli.onecmd(f'track 1 deck "/music/Live Set" {suffix}')
                self.assertIn("Error:", self.output.getvalue())
                self.host.prepare_deck_load.assert_not_called()
                self.host.load_deck_catalog.assert_not_called()

    def test_get_follows_phase_changes_from_render_status(self):
        metadata = {name: replace(parameter)
                    for name, parameter in self.track.plugin.parameters.items()}
        metadata["phase_offset"].raw_value = 0.75  # Metadata predates the live correction.
        apply_deck_status(self.track, {"phase_offset": -0.125, "parameters": metadata})
        self.cli.onecmd("get 1 phase_offset")
        value = self.output.getvalue().split(" = ", 1)[1].split()[0]
        self.assertEqual(float(value), -0.125)
        self.assertEqual(self.track.plugin.parameters["phase_offset"].raw_value, 0.375)
        self.assertEqual(self.track.deck["phase_offset"], -0.125)
        self.engine.request.assert_not_called()

    def test_get_pitch_distinguishes_manual_setting_from_synced_speed(self):
        apply_deck_status(self.track, {"pitch": -1.25, "sync": True,
                                      "sync_active": True, "playback_speed": 1.25})
        for command in ("get 1 pitch", "get 1", "get 1 --all"):
            with self.subTest(command=command):
                self.output.seek(0)
                self.output.truncate()
                self.cli.onecmd(command)
                lines = self.output.getvalue().splitlines()
                pitch = next(line for line in lines if line.startswith("  pitch = "))
                self.assertIn("-1.25 % (manual; effective +25.00%)", pitch)
                rendered = io.StringIO()
                display_response(Console(file=rendered, width=140, color_system=None),
                                 command, lines)
                self.assertIn("effective +25.00%", rendered.getvalue())
        self.assertEqual(self.track.plugin.values["pitch"], -1.25)
        self.engine.request.assert_not_called()

    def test_get_and_completion_never_request_live_state(self):
        self.cli.onecmd("get 1")
        self.assertIn("deck", complete_line(self.cli, "track 1 ")["matches"])
        self.assertNotIn("status", complete_line(self.cli, "track 1 deck ")["matches"])
        self.assertEqual(complete_line(self.cli, "track 1 deck cue ")["matches"], ["set"])
        self.assertEqual(complete_line(self.cli, "set 1 play ")["matches"], ["false", "true"])
        self.assertIn("sync", complete_line(self.cli, "set 1 ")["matches"])
        self.assertEqual(complete_line(self.cli, "set 1 sync ")["matches"], ["false", "true"])
        self.assertIn("257", complete_line(self.cli, "set 1 index ")["matches"])
        self.engine.request.assert_not_called()
        self.engine.deck_command.assert_not_called()
        self.host.prepare_deck_load.assert_not_called()

    def test_get_lists_deck_and_mixer_controls_without_playlist_data(self):
        self.cli.onecmd("get 1")
        lines = self.output.getvalue().splitlines()
        source, mixer = self.output.getvalue().split("Mixer:\n", 1)
        names = [line.strip().split(" = ", 1)[0] for line in source.splitlines() if " = " in line]
        self.assertEqual(names, list(self.track.plugin.parameters))
        self.assertIn(".delay = 0.0 ms", mixer)
        rendered = io.StringIO()
        display_response(Console(file=rendered, width=140, color_system=None), "get 1", lines)
        text = rendered.getvalue()
        self.assertIn("index", text)
        self.assertIn("seek", text)
        self.assertIn("12.5 s", text)
        self.assertIn("Source controls:", text)
        self.assertIn("Mixer:", text)
        self.assertIn(".focus", text)
        self.assertNotIn("Opening title", text)
        self.assertNotIn("/music/", text)

    def test_sync_false_is_a_typed_parameter(self):
        self.cli.onecmd("set 1 sync false")
        self.engine.set_parameter.assert_called_once_with(0, "sync", False, fx_index=None)

    def test_deck_payload_omits_source_chunk_but_keeps_insert_chunks(self):
        self.track.effects = [PluginSnapshot(
            2, path_to_plugin_file="/delay.vst3", native_state=b"effect-state")]
        self.engine.state_lock = RLock()
        self.engine.master_gain = 1.0
        self.host.channel_map = {0: 0}
        self.host.outputs = SimpleNamespace(master_preference=None, direct_preferences={}, input_preferences={})
        self.host.midi = SimpleNamespace(preferred_inputs=[], preferred_beatstep_input=None)
        self.host.midi.preferred_midimix_ports = {"input": None, "output": None}
        self.host.midi.preferred_xonek2_ports = {"input": None, "output": None}
        self.host.sample_rate = 44100
        self.host.buffer_size = 256
        self.host.link_requested = False
        self.host.timeline = SimpleNamespace(bpm=120, source="auto")
        self.host.sequencer = SimpleNamespace(snapshot=lambda: [])
        self.host.track_focus = TrackFocus()
        self.host.outputs.cue = HeadphoneCue(self.engine, self.host.track_focus)
        saved = snapshot(self.host)["tracks"][0]
        self.assertNotIn("native_state", saved)
        self.assertEqual(base64.b64decode(saved["effects"][0]["native_state"]), b"effect-state")


class RecordingDeckEngine:
    def __init__(self):
        self.tracks = [deck_track(), deck_track(8)] + [None] * 6
        self.channel_map = {0: 0, 1: 1}
        self.commands = []
        self.midi = []

    def enqueue_param_change(self, index, name, value, *, generation):
        if self.tracks[index].generation == generation:
            self.commands.append((index, name, value, generation))

    def enqueue_deck_selection(self, index, slot, song_id, *, generation):
        self.enqueue_param_change(index, "index", slot, generation=generation)

    def enqueue_deck_command(self, index, action, value=0, *, generation,
                             expected_song_id=None, expected_bank_id=None):
        self.commands.append((index, action, value, generation))

    def enqueue_midi(self, index, message, *, generation):
        self.midi.append((index, message, generation))

    def enqueue_track_change(self, index, **fields):
        self.commands.append((index, "track", fields))
        return SimpleNamespace(applied=None)

    def enqueue_master_gain(self, gain):
        self.commands.append(("master", gain))


@unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
class DeckMidiTests(unittest.TestCase):
    def setUp(self):
        self.engine = RecordingDeckEngine()
        self.controller = MidiInputController(self.engine)
        self.addCleanup(self.controller.close)

    def send(self, status, data1, data2):
        self.controller.on_midi(([status, data1, data2], 0.0))

    def filtered_track(self):
        track = self.engine.tracks[0]
        track.deck.pop("sync_filter")
        # Original indexes 2, 5 and 257 are ready; the rest are pending,
        # unavailable, or absent from the cached analysis map.
        track.deck["song_bpms"] = {"0": None, "1": 120.0, "2": 0.0,
                                   "4": 128.0, "256": 90.0}
        return track

    def test_generic_selection_scales_across_ready_songs_by_bpm(self):
        track = self.filtered_track()
        for value in (0, 31, 32, 63, 64, 95, 96, 127):
            self.send(0xB0, 21, value)
        self.assertEqual(self.engine.commands, [
            (0, "index", index, 7) for index in (257, 257, 2, 2, 2, 2, 5, 5)])
        self.assertEqual(track.plugin.parameters["index"].range, (1, 257))
        track.deck["song_bpms"]["1"] = None
        self.send(0xB0, 21, 32)
        self.assertEqual(self.engine.commands[-1], (0, "index", 257, 7))
        track.deck["sync_filter"] = False
        for value in (0, 64, 127):
            self.send(0xB0, 21, value)
        self.assertEqual(self.engine.commands[-3:], [
            (0, "index", index, 7) for index in (257, 129, 256)])

    def test_generic_empty_selection_keeps_transport_and_pitch_available(self):
        track = self.filtered_track()
        track.deck["song_bpms"] = {"0": None, "1": 0.0}
        for value in (0, 64, 127):
            self.send(0xB0, 21, value)
        self.assertEqual(self.engine.commands, [])
        self.send(0xB0, 20, 127)
        self.send(0x90, 60, 127)
        self.assertEqual(self.engine.commands, [
            (0, "pitch", 16.0, 7), (0, "play_toggle", 0, 7)])

    def test_loop_button_uses_press_edges_and_knob_selects_eleven_sizes(self):
        for velocity in (100, 127, 0, 100):
            self.send(0x91, 65, velocity)
        for value in (0, 12, 24, 35, 47, 59, 70, 82, 94, 105, 127):
            self.send(0xB1, 22, value)
        self.assertEqual(self.engine.commands, [(1, "loop_toggle", 0, 8)] * 2 + [
            (1, "loop_bars", bars, 8)
            for bars in (1/32, 1/16, 0.125, 0.25, 0.5, 1, 2, 4, 8, 16, 32)])

    def test_phrase_buttons_act_once_per_press_on_the_routed_deck(self):
        for note in (67, 66):
            self.send(0x91, note, 100)
            self.send(0x91, note, 127)
            self.send(0x81, note, 64)
        self.send(0x91, 67, 90)
        self.send(0x91, 67, 0)
        self.assertEqual(self.engine.commands, [
            (1, "phrase_next", 0, 8), (1, "phrase_previous", 0, 8), (1, "phrase_next", 0, 8)])

    def test_midimix_deck_knobs_eq_even_when_no_songs_are_selectable(self):
        track = self.filtered_track()
        track.deck["song_bpms"] = {"0": None, "1": 0.0}
        track.eq_mid = -3.5
        controller = MidiMixController(self.engine, TrackFocus())
        self.addCleanup(controller.close)
        for knob, band in enumerate(("high", "mid", "low")):
            for value in (0, 63, 64, 127):
                controller.on_midi(([0xB0, KNOB_CCS[0][knob], value], 0.0))
            self.assertEqual(self.engine.commands[-4:], [
                (0, "track", {"generation": 7, f"eq_{band}": db})
                for db in (-24, 0, 0, 6)])
        rows = {row.control: row for row in controller.control_bindings()}
        self.assertEqual(rows["Track 1 knob 1"].target, "Track 1 high EQ")
        self.assertEqual(rows["Track 1 knob 2"].value, "-3.5 dB")
        self.assertEqual(rows["Track 1 knob 3"].target, "Track 1 low EQ")
        self.assertEqual(rows["Track 1 knob 3"].range, "-24 .. +6 dB")

    def test_channel_filter_release_and_velocity_zero_isolate_decks(self):
        self.send(0x92, 64, 127)  # unrouted channel
        self.assertEqual(self.engine.commands, [])
        self.send(0x90, 64, 127)
        self.send(0x91, 63, 127)
        self.send(0x80, 64, 64)
        self.send(0x91, 63, 0)
        self.assertEqual(self.engine.commands, [
            (0, "nudge", 1.0, 7), (1, "nudge", -1.0, 8),
            (0, "nudge", 0.0, 7), (1, "nudge", 0.0, 8)])
        self.assertEqual(self.engine.midi, [])

    def test_releasing_old_opposed_holds_does_not_nudge_the_next_song(self):
        self.send(0x90, 63, 1)
        self.send(0x90, 64, 1)
        self.engine.tracks[0].deck["track_id"] = "second"
        self.send(0x80, 63, 0)
        self.send(0x90, 63, 1)
        self.send(0x80, 64, 0)
        self.send(0x80, 63, 0)
        self.assertEqual(self.engine.commands, [(0, "nudge", v, 7) for v in (-1, 0, -1, 0)])

    def test_opposite_holds_and_edge_triggered_transport(self):
        for raw in ((0x90, 63, 1), (0x90, 64, 1), (0x80, 63, 0), (0x80, 64, 0)):
            self.send(*raw)
        self.assertEqual([command[2] for command in self.engine.commands], [-1, 0, 1, 0])
        self.engine.commands.clear()
        for note, action in ((60, "play_toggle"), (61, "cue"), (62, "cue_set")):
            self.send(0x90, note, 127)
            self.send(0x90, note, 127)  # repeated press is not another toggle
            self.send(0x90, note, 0)
        self.assertEqual(self.engine.commands, [(0, action, 0, 7)
                                               for action in ("play_toggle", "cue", "cue_set")])

    def test_pitch_selection_and_non_deck_forwarding(self):
        for cc in (20, 21):
            self.send(0xB0, cc, 0)
            self.send(0xB0, cc, 127)
        self.assertEqual(self.engine.commands, [
            (0, "pitch", -16, 7), (0, "pitch", 16, 7),
            (0, "index", 1, 7), (0, "index", 257, 7)])
        self.engine.tracks[1] = replace(self.engine.tracks[1], source_type="vcv")
        self.send(0x91, 64, 127)
        self.send(0x91, 64, 0)
        self.assertEqual([msg.type for _, msg, _ in self.engine.midi], ["note_on", "note_off"])
        self.assertTrue(all((index, generation) == (1, 8) for index, _, generation in self.engine.midi))

    def test_generic_note_off_preserves_release_velocity_on_the_original_channel(self):
        self.engine.tracks[1] = replace(self.engine.tracks[1], source_type="pd")
        self.send(0x91, 67, 109)
        self.send(0x81, 67, 23)
        self.send(0x91, 68, 109)
        self.send(0x91, 68, 0)
        self.assertEqual([msg.bytes() for _, msg, _ in self.engine.midi], [
            [0x91, 67, 109], [0x81, 67, 23], [0x91, 68, 109], [0x81, 68, 0]])

    def test_failed_deck_can_be_unrouted_and_reassigned_without_worker_rpc(self):
        routes = AudioEngine.__new__(AudioEngine)
        failed = SimpleNamespace(source_type="deck", midi_channels={0, 1},
                                 render_owner=Mock(request=Mock(side_effect=RuntimeError("failed"))))
        target = SimpleNamespace(midi_channels=set())
        routes.tracks = [failed, target]
        routes.channel_map = {0: 0, 1: 0}
        routes.unroute(0)
        routes.route(1, 1)
        self.assertEqual(routes.channel_map, {1: 1})
        self.assertEqual((failed.midi_channels, target.midi_channels), (set(), {1}))

    def test_unrouting_one_input_preserves_other_inputs_held_nudge(self):
        self.engine.channel_map[1] = 0
        shared = HeldNudges(self.engine)
        first = MidiInputController(self.engine, nudges=shared)
        second = MidiInputController(self.engine, nudges=shared)
        first.on_midi(([0x90, 63, 1], 0))
        second.on_midi(([0x91, 64, 1], 0))
        with first.route_change(0), second.route_change(0):
            del self.engine.channel_map[0]
        second.close()
        self.assertEqual(self.engine.commands, [(0, "nudge", v, 7) for v in (-1, 0, 1, 0)])

    def test_all_notes_off_releases_only_this_inputs_channel_nudges_and_toggles(self):
        self.engine.channel_map[1] = 0
        self.send(0x90, 60, 127)
        self.send(0x90, 63, 127)
        self.send(0x91, 64, 127)
        self.send(0xB0, 123, 0)
        self.send(0x90, 60, 127)
        self.send(0xB1, 123, 0)
        self.assertEqual(self.engine.commands, [
            (0, "play_toggle", 0, 7), (0, "nudge", -1, 7), (0, "nudge", 0, 7),
            (0, "nudge", 1, 7), (0, "play_toggle", 0, 7), (0, "nudge", 0, 7)])

    def test_all_notes_off_retires_duplicate_notes_but_keeps_damper_and_other_channels(self):
        self.engine.tracks[0] = replace(self.engine.tracks[0], source_type="pd")
        self.engine.channel_map[1] = 0
        for status, value in [(0x90, 60), (0x90, 60), (0xB0, 64), (0x91, 60)]:
            self.send(status, value, 127)
        self.engine.midi.clear()
        self.send(0xB0, 123, 0)
        self.send(0x80, 60, 0)
        self.assertEqual([msg.bytes() for _, msg, _ in self.engine.midi], [[0xB0, 123, 0]])
        self.controller.close()
        self.assertEqual([msg.bytes() for _, msg, _ in self.engine.midi], [
            [0xB0, 123, 0], [0xB0, 64, 0], [0x81, 60, 64]])

    def test_reroute_flushes_each_note_and_pedal_only_on_retired_channel(self):
        for index in (0, 1):
            self.engine.tracks[index] = replace(self.engine.tracks[index], source_type="pd")
        for status, value in [(0x90, 60), (0x90, 60), (0xB0, 64), (0x91, 61)]:
            self.send(status, value, 127)
        self.engine.midi.clear()
        with self.controller.route_change(0):
            self.engine.channel_map[0] = 1
        self.send(0x80, 60, 0)
        self.send(0xB0, 64, 0)
        self.controller.close()
        self.assertEqual([(i, msg.bytes(), g) for i, msg, g in self.engine.midi], [
            (0, [0x80, 60, 64], 7), (0, [0x80, 60, 64], 7),
            (0, [0xB0, 64, 0], 7), (1, [0x81, 61, 64], 8)])

    def test_late_note_and_damper_releases_keep_their_original_generation(self):
        self.engine.tracks[0] = replace(self.engine.tracks[0], source_type="pd")
        self.send(0x90, 70, 127)
        self.send(0xB0, 64, 127)
        self.engine.tracks[0] = replace(self.engine.tracks[0], generation=100)
        self.send(0x90, 70, 0)
        self.send(0xB0, 64, 0)
        self.assertEqual([(i, msg.type, g) for i, msg, g in self.engine.midi[-2:]],
                         [(0, "note_off", 7), (0, "control_change", 7)])

    def test_disconnect_route_removal_and_replacement_clear_holds(self):
        self.send(0x90, 64, 127)
        self.controller.close()
        self.assertEqual(self.engine.commands[-1], (0, "nudge", 0, 7))
        self.send(0x90, 63, 127)
        self.controller.clear_deck_holds(channel=0)
        self.engine.channel_map.pop(0)
        self.assertEqual(self.engine.commands[-1], (0, "nudge", 0, 7))
        self.engine.channel_map[0] = 0
        self.send(0x90, 64, 127)
        self.controller.clear_deck_holds(track_index=0)
        self.engine.tracks[0] = deck_track(9)
        self.send(0x90, 63, 127)
        self.assertEqual(self.engine.commands[-1], (0, "nudge", -1, 9))

    def test_midimix_mute_press_and_release_are_not_nudge(self):
        controller = MidiMixController(self.engine, TrackFocus())
        self.addCleanup(controller.close)
        controller.on_midi(([0x90, MUTE_NOTES[0], 127], 0.0))
        self.assertEqual(self.engine.commands[-1][1], "track")
        count = len(self.engine.commands)
        controller.on_midi(([0x80, MUTE_NOTES[0], 0], 0.0))
        self.assertEqual(len(self.engine.commands), count)
        self.assertFalse(any(command[1] == "nudge" for command in self.engine.commands))

    def test_midimix_unrelated_updates_preserve_pending_mute_and_solo_independently(self):
        controller = MidiMixController(self.engine, TrackFocus())
        self.addCleanup(controller.close)
        port = controller._out_port = Mock(is_open=True)
        controller.open_output("LEDs")
        for note in (MUTE_NOTES[0], SOLO_NOTES[0]):
            controller.on_midi(([0x90, note, 127], 0.0))
        port.send.reset_mock()
        self.engine.tracks[0].gain = 0.5
        controller.refresh_leds([0])
        controller.refresh_leds()
        port.send.assert_not_called()
        self.engine.tracks[0].muted = True
        controller.refresh_leds([0])
        for note in (SOLO_NOTES[0], MUTE_NOTES[0]):
            controller.on_midi(([0x90, note, 127], 0.0))
        self.assertEqual(self.engine.commands, [
            (0, "track", {"generation": 7, "muted": True}),
            (0, "track", {"generation": 7, "solo": True}),
            (0, "track", {"generation": 7, "solo": False}),
            (0, "track", {"generation": 7, "muted": False}),
        ])
        self.assertEqual([call.args[0] for call in port.send.call_args_list],
                         [[0x90, 2, 0], [0x90, 1, 0]])
        self.engine.tracks[0] = deck_track(9)
        self.engine.tracks[0].muted = True
        controller.on_midi(([0x90, MUTE_NOTES[0], 127], 0.0))
        self.assertEqual(self.engine.commands[-1], (0, "track", {"generation": 9, "muted": False}))

    def test_midimix_factory_solo_chord_and_rec_arm_focus_with_led_feedback(self):
        focus = TrackFocus()
        controller = MidiMixController(self.engine, focus)
        self.addCleanup(controller.close)
        port = Mock(is_open=True)
        controller._out_port = port
        controller.open_output(0)
        self.assertIn(([0x90, 3, 127],), [call.args for call in port.send.call_args_list])
        port.send.reset_mock()
        for event in ([0x90, 27, 127], [0x90, 2, 127], [0x80, 2, 127],
                      [0x90, 27, 0], [0x90, 1, 127], [0x90, 6, 127]):
            controller.on_midi((event, 0.0))
        self.assertEqual(self.engine.commands, [
            (0, "track", {"generation": 7, "solo": True}),
            (0, "track", {"generation": 7, "muted": True}),
        ])
        self.assertEqual(focus.snapshot()[0], 1)
        self.assertEqual([call.args[0] for call in port.send.call_args_list],
                         [[0x90, 2, 127], [0x90, 1, 127], [0x90, 3, 0], [0x90, 6, 127]])
        port.send.reset_mock()
        self.engine.tracks[0].solo = self.engine.tracks[0].muted = True
        controller.refresh_leds([0])
        port.send.assert_not_called()
        focus.select(15)
        port.send.assert_called_once_with([0x90, 6, 0])
        controller.on_midi(([0x90, 24, 127], 0.0))  # Focus an empty strip.
        self.assertEqual(focus.snapshot()[0], 7)
        self.assertEqual(port.send.call_args.args[0], [0x90, 24, 127])
        self.assertEqual(len(self.engine.commands), 2)
        rows = {row.control: row for row in controller.control_bindings()}
        self.assertEqual(rows["Track 1 Solo + Mute"].message, "Note 2")
        self.assertIn("Red LED off", rows["Track 2 Rec Arm"].feedback)

    def test_midimix_banks_remap_strips_and_pick_up_gain_without_changing_focus(self):
        self.engine.tracks += [deck_track(9)] + [None] * 6 + [deck_track(16)]
        self.engine.tracks[8].gain = 0.5
        self.engine.tracks[8].muted = True
        self.engine.tracks[8].solo = True
        focus = TrackFocus()
        controller = MidiMixController(self.engine, focus)
        self.addCleanup(controller.close)
        port = Mock(is_open=True)
        controller._out_port = port
        controller.open_output(0)

        def send(status, control, value):
            controller.on_midi(([status, control, value], 0.0))

        self.assertIn(([0x90, 25, 127],), [call.args for call in port.send.call_args_list])
        send(0xB0, 19, 10)  # Known physical position before switching.
        self.assertEqual(self.engine.commands, [(0, "track", {"generation": 7, "gain": 10 / 127})])
        self.engine.commands.clear()
        port.send.reset_mock()
        send(0x90, 26, 127)
        send(0x80, 26, 127)
        self.assertEqual(focus.snapshot()[0], 0)
        self.assertEqual(self.engine.commands, [])
        self.assertEqual([call.args[0] for call in port.send.call_args_list],
                         [[0x90, 1, 127], [0x90, 2, 127], [0x90, 3, 0],
                          [0x90, 25, 0], [0x90, 26, 127]])

        send(0xB0, 19, 50)  # Still below track 9's gain.
        self.assertEqual(self.engine.commands, [])
        send(0xB0, 19, 65)  # Cross the target between MIDI values.
        send(0x90, 26, 127)  # Selecting the current bank doesn't reset pickup.
        send(0xB0, 19, 55)
        send(0xB0, 17, 127)  # Strip 1 mid EQ.
        send(0xB0, 60, 0)  # Strip 8 low EQ.
        send(0xB0, 62, 100)
        send(0x90, 1, 127)
        send(0x90, 2, 127)
        send(0x90, 24, 127)
        self.assertEqual(self.engine.commands, [
            (8, "track", {"generation": 9, "gain": 65 / 127}),
            (8, "track", {"generation": 9, "gain": 55 / 127}),
            (8, "track", {"generation": 9, "eq_mid": 6.0}),
            (15, "track", {"generation": 16, "eq_low": -24.0}),
            ("master", 100 / 127),
            (8, "track", {"generation": 9, "muted": False}),
            (8, "track", {"generation": 9, "solo": False}),
        ])
        self.assertEqual(focus.snapshot()[0], 15)
        port.send.assert_called_with([0x90, 24, 127])

        port.send.reset_mock()
        send(0x90, 25, 127)
        self.assertEqual(focus.snapshot()[0], 15)
        self.assertEqual([call.args[0] for call in port.send.call_args_list],
                         [[0x90, 24, 0], [0x90, 25, 127], [0x90, 26, 0]])
        self.engine.commands.clear()
        send(0xB0, 19, 70)  # Pickup is armed again, now for track 1.
        self.assertEqual(self.engine.commands, [])
        send(0xB0, 19, 102)
        self.assertEqual(self.engine.commands, [(0, "track", {"generation": 7, "gain": 102 / 127})])

    def test_deck_status_refreshes_live_seek_range(self):
        track = self.engine.tracks[0]
        metadata = {name: replace(parameter) for name, parameter in track.plugin.parameters.items()}
        metadata["seek"].range = (0, 250)
        apply_deck_status(track, {"duration": 250, "position": 25, "parameters": metadata})
        self.assertEqual(track.plugin.parameters["seek"].range, (0, 250))
        self.assertEqual(track.plugin.values["seek"], 25)
        self.assertAlmostEqual(track.plugin.parameters["seek"].raw_value, 0.1)

