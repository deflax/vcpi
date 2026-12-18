"""Hardware-free BeatStep bytes through focused routing and typed control APIs."""

from dataclasses import replace
import io
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.commands.cli import HostCLI
from vcpi.controllers.beatstep_pro import BeatStepProController, BeatStepProProfile
from vcpi.deps import HAS_MIDO
from vcpi.models import NUM_TRACKS, InstrumentTrack, ScreenPages, TrackFocus
from vcpi.link import LinkSync
from vcpi.timeline import MusicalTimeline


def deck(generation=7):
    plugin = PluginSnapshot(1, values={"index": 1})
    track = InstrumentTrack("Deck", "", plugin, source_type="deck", generation=generation)
    track.deck = {"track_id": "0", "sync_filter": False, "sync": False, "pitch": 0.0, "position": 12.0,
                  "duration": 127.0, "tracks": [{"id": str(n)} for n in range(4)]}
    return track


class RecordingEngine:
    def __init__(self):
        synth = InstrumentTrack("Synth", "", PluginSnapshot(9), source_type="vcv", generation=9)
        self.tracks = [deck(), deck(8), synth, deck(), deck(8)] + [None] * 11
        # Deliberately misleading generic map: BeatStep must never consult it.
        self.channel_map = {0: 2, 1: 7, 9: 1, 15: 4}
        self.commands = []
        self.midi = []

    def enqueue_midi(self, index, message, *, generation):
        self.midi.append((index, message, generation))

    def enqueue_deck_command(self, index, action, value=0, *, generation,
                             expected_song_id=None, expected_bank_id=None):
        self.commands.append((index, action, value, None, generation))

    def enqueue_param_change(self, index, name, value, *, generation, fx_index=None,
                             fx_token=None):
        self.commands.append((index, name, value, fx_index, generation))

    def enqueue_deck_selection(self, index, slot, song_id, *, generation):
        self.enqueue_param_change(index, "index", slot, generation=generation)

    def enqueue_track_change(self, index, *, generation, **fields):
        self.commands.append((index, "mixer", fields, None, generation))


class TrackFocusTests(unittest.TestCase):
    def test_selection_revisions_change_only_with_the_selected_track(self):
        focus = TrackFocus()
        self.assertEqual(focus.snapshot(), (0, 0))
        for index in range(NUM_TRACKS):
            focus.select(index)
            self.assertEqual(focus.snapshot(), (index, index))
            focus.select(index)
            self.assertEqual(focus.snapshot(), (index, index))
        focus.select(0)
        self.assertEqual(focus.snapshot(), (0, NUM_TRACKS))

    def test_invalid_selection_preserves_index_and_revision(self):
        focus = TrackFocus()
        focus.select(7)
        before = focus.snapshot()
        for index in (-1, NUM_TRACKS, True, False, 1.0, "1", None):
            with self.subTest(index=index):
                with self.assertRaises(ValueError):
                    focus.select(index)
                self.assertEqual(focus.snapshot(), before)


@unittest.skipUnless(HAS_MIDO, "mido required for channel MIDI parsing")
class BeatStepProTests(unittest.TestCase):
    def setUp(self):
        self.engine = RecordingEngine()
        self.now = 10.0
        self.timeline = MusicalTimeline(LinkSync(), clock=lambda: self.now)
        self.track_focus = TrackFocus()
        self.screen_pages = ScreenPages()
        self.controller = BeatStepProController(
            self.engine, self.timeline, self.track_focus, self.screen_pages)
        self.addCleanup(self.controller.close)
        self.output = io.StringIO()
        self.cli = HostCLI(SimpleNamespace(track_focus=self.track_focus, engine=self.engine),
                           stdout=self.output, owns_host=False)

    def execute(self, command):
        self.output.seek(0)
        self.output.truncate()
        self.cli.onecmd(command)
        return self.output.getvalue()

    def send(self, *raw):
        self.controller.on_midi((list(raw), 0.012))

    def button(self, ordinal, value=127):
        self.send(0xBF, self.controller.profile.button_numbers[ordinal], value)

    def press(self, ordinal):
        self.button(ordinal)
        self.button(ordinal, 0)

    def rotary(self, ordinal, value):
        self.send(0xBF, self.controller.profile.rotary_ccs[ordinal], value)

    def pad(self, ordinal, value=127, *, note_off=False):
        profile = self.controller.profile
        if profile.pad_type == "cc":
            self.send(0xB0 | profile.control_channel, profile.pad_numbers[ordinal], value)
        else:
            status = 0x80 if note_off else 0x90
            self.send(status | profile.control_channel, profile.pad_numbers[ordinal], value)

    def tap_pad(self, ordinal):
        self.pad(ordinal)
        self.pad(ordinal, 0)

    def configure(self, **fields):
        self.controller.close()
        self.controller = BeatStepProController(
            self.engine, self.timeline, self.track_focus, self.screen_pages,
            profile=replace(BeatStepProProfile(), **fields))
        self.addCleanup(self.controller.close)

    def synth(self, count, *, generation=30):
        return InstrumentTrack("Synth", "", PluginSnapshot(
            generation, parameters={
                f"p{n}": ParameterSnapshot(range=(0, 127)) for n in range(count)}),
            source_type="vcv", generation=generation)

    def load_sequence_sources(self):
        for index, generation in enumerate((9, 10, 11), start=4):
            self.engine.tracks[index] = self.synth(1, generation=generation)

    def test_queued_endpoint_clock_uses_receipt_deltas_and_reanchors_after_reopen(self):
        self.timeline.stop()  # A stable clock can acquire immediately while stopped.
        self.timeline.select_source("beatstep")
        for bpm in (100, 145):
            period = 60 / bpm / 24
            events = [([0xF8], 0)] + [event for _ in range(24) for event in
                                       (([0xB6, 9, 0], period * .75), ([0xF8], period * .25))]
            stream = iter(events)
            endpoint = Mock(get_message=lambda: next(stream, None),
                            get_port_count=lambda: 1, get_port_name=lambda _: "BSP")
            def open_port(_):
                self.now += period * 24  # The entire burst is already queued at dispatch.
            endpoint.open_port = open_port
            received = Event()
            timestamps = []
            def dispatch(event, timestamp):
                self.controller.on_midi(event, timestamp)
                if event[0] == [0xF8]:
                    timestamps.append(timestamp)
                    if len(timestamps) == 25:
                        received.set()
            self.now += 20
            start = self.now
            with patch("vcpi.midi.monotonic", lambda: self.now), patch("vcpi.midi.HAS_RTMIDI", True), \
                    patch("vcpi.midi.rtmidi", SimpleNamespace(MidiIn=lambda: endpoint)):
                self.controller._port.open_input_port("BSP", dispatch)
                self.assertTrue(received.wait(1))
                self.assertAlmostEqual(timestamps[0], start)
                self.assertAlmostEqual(timestamps[-1], self.now)
                self.assertEqual(self.timeline.active_source, "beatstep")
                self.assertAlmostEqual(self.timeline.bpm, bpm)
                self.controller.close()

    def test_missing_clock_intervals_recover_without_reopening_or_compressing_the_burst(self):
        self.timeline.stop()
        self.timeline.select_source("beatstep")
        period = 1 / 48
        stream = iter([([0xF8], 0), None] + [([0xF8], period)] * 25)
        received = Event()
        timestamps = []

        def dispatch(event, timestamp):
            self.controller.on_midi(event, timestamp)
            timestamps.append(timestamp)
            if len(timestamps) == 1:
                self.now += 3 + 25 * period  # Three seconds absent from RtMidi's deltas.
            elif len(timestamps) == 26:
                received.set()

        endpoint = Mock(get_message=lambda: next(stream, None),
                        get_port_count=lambda: 1, get_port_name=lambda _: "BSP")
        with patch("vcpi.midi.monotonic", lambda: self.now), patch("vcpi.midi.HAS_RTMIDI", True), \
                patch("vcpi.midi.rtmidi", SimpleNamespace(MidiIn=lambda: endpoint)):
            self.controller._port.open_input_port("BSP", dispatch)
            self.assertTrue(received.wait(1))
            self.assertEqual(self.timeline.active_source, "beatstep")
            for tick, timestamp in enumerate(timestamps[1:]):
                self.assertAlmostEqual(timestamp, self.now - (24 - tick) * period)

    def test_only_mmc_record_strobe_requests_a_take_without_starting_transport(self):
        recorded = []
        controller = BeatStepProController(
            self.engine, self.timeline, self.track_focus, self.screen_pages,
            on_record=lambda: recorded.append(self.timeline.running))
        self.addCleanup(controller.close)
        self.timeline.stop()
        for raw in (
            [0xF0, 0x7E, 0x7F, 0x06, 0x06, 0xF7],  # non-realtime
            [0xF0, 0x7F, 0x7F, 0x06, 0x07, 0xF7],  # Record Exit
            [0xF0, 0x7F, 0x7F, 0x06, 0x06],        # incomplete
            [0xF0, 0x7F, 0x7F, 0x06, 0x06, 0xF7],
            [0xF0, 0x7F, 0x01, 0x06, 0x06, 0xF7],
        ):
            controller.on_midi((raw, 0))
        self.assertEqual(recorded, [False, False])
        self.assertFalse(self.timeline.running)
        self.assertEqual(self.engine.commands, [])

    def test_mmc_stop_and_resume_preserve_unknown_external_position(self):
        for _ in range(110):
            self.now += 1 / 48
            self.send(0xF8)
        self.assertEqual(self.timeline.active_source, "beatstep")
        self.assertFalse(self.timeline.position_confirmed)
        self.send(0xF0, 0x7F, 0x7F, 0x06, 0x01, 0xF7)
        stopped = self.timeline.snapshot()
        self.now += 1
        self.assertFalse(self.timeline.running)
        self.assertAlmostEqual(self.timeline.snapshot().beat, stopped.beat)
        self.send(0xF0, 0x7F, 0x7F, 0x06, 0x02, 0xF7)
        self.assertTrue(self.timeline.running)
        self.assertFalse(self.timeline.position_confirmed)
        self.assertAlmostEqual(self.timeline.snapshot().beat, stopped.beat)
        self.assertEqual(self.engine.commands, [])

    def test_mmc_play_after_local_stop_resumes_but_paired_play_is_redundant(self):
        activity = self.timeline.on_clock_activity = Mock()
        self.send(0xFA)
        self.send(0xF0, 0x7F, 0x7F, 0x06, 0x02, 0xF7)
        activity.assert_called_once_with()
        self.now += .75
        for command in (0x02, 0x03):
            self.timeline.stop()
            self.now += 1
            self.send(0xF0, 0x7F, 0x7F, 0x06, command, 0xF7)
            self.assertTrue(self.timeline.running)
            self.assertAlmostEqual(self.timeline.snapshot().beat, 1.5)

    def test_ignored_start_does_not_suppress_mmc_play_after_authority_change(self):
        self.timeline.select_source("internal")
        self.timeline.stop()
        self.send(0xFA)
        self.assertFalse(self.timeline.running)
        self.timeline.select_source("auto")
        self.send(0xF0, 0x7F, 0x7F, 0x06, 0x02, 0xF7)
        self.assertTrue(self.timeline.running)

    def test_realtime_transport_leaves_decks_alone(self):
        self.send(0xFC)
        self.assertFalse(self.timeline.running)
        self.send(0xFB)
        self.assertTrue(self.timeline.running)
        self.send(0xFC)
        self.send(0xFA)
        self.assertTrue(self.timeline.running)
        self.assertEqual(self.engine.commands, [])

    def test_repeated_realtime_start_restarts_even_without_intervening_stop(self):
        self.send(0xFA)
        self.now += .25
        self.assertGreater(self.timeline.snapshot().beat, .4)
        self.send(0xFA)
        self.assertEqual(self.timeline.snapshot().beat, 0)
        self.assertTrue(self.timeline.position_confirmed)

    def test_debug_reports_received_midi_before_routing_without_clock_ticks(self):
        with self.assertLogs("vcpi.controllers.beatstep_pro", level="DEBUG") as captured:
            self.send(0xBF, 20, 127)
            self.send(0xB6, 99, 0)  # Unrouted channel.
            self.send(0x9F, 44, 100)
            self.send(0x8F, 44, 64)
            self.send(0xFA)
            self.send(0xF8)
        self.assertEqual([record.getMessage() for record in captured.records], [
            "MIDI ch 16 CC 20 value=127",
            "MIDI ch 7 CC 99 value=0",
            "MIDI ch 16 note_on note=44 velocity=100",
            "MIDI ch 16 note_off note=44 velocity=64",
            "MIDI transport raw=[250]",
        ])

    def test_sequences_route_to_tracks_five_six_seven_independently(self):
        self.load_sequence_sources()
        for channel in (0, 1, 9):
            self.send(0x90 | channel, 60, 100)
            self.send(0x90 | channel, 60, 0)
        self.assertEqual([index for index, _, _ in self.engine.midi], [4, 4, 5, 5, 6, 6])
        self.assertEqual([message.type for _, message, _ in self.engine.midi],
                         ["note_on", "note_off"] * 3)
        self.assertEqual(self.engine.commands, [])
        self.send(0x92, 60, 100)
        self.assertEqual(len(self.engine.midi), 6)

    def test_seq1_and_control_pad_can_play_the_same_note_independently(self):
        self.load_sequence_sources()
        self.send(0xBF, 23, 127)
        self.send(0xBF, 23, 0)
        self.send(0xBF, 10, 127)
        self.send(0x90, 44, 100)
        self.send(0x9F, 44, 127)
        self.send(0xAF, 44, 70)
        self.send(0x80, 44, 0)
        self.send(0x8F, 44, 64)
        self.assertEqual(self.engine.commands, [
            (3, "mixer", {"gain": 1.0}, None, 7),
            (3, "cue_jump", 0, None, 7)])
        self.assertEqual([(index, message.type, message.note)
                          for index, message, _ in self.engine.midi],
                         [(4, "note_on", 44), (4, "note_off", 44)])

    def test_page_pads_wrap_once_per_press_without_changing_the_focused_track(self):
        for index, note, expected in ((15, 48, "signal"), (2, 49, "overview"),
                                      (0, 49, "decks"), (0, 48, "overview")):
            self.press(index)
            focus = self.track_focus.snapshot()
            self.send(0x9F, note, 100)
            self.assertEqual(self.screen_pages.page, expected)
            self.send(0x9F, note, 110)
            self.send(0xAF, note, 127)
            self.send(0x9F if note == 49 else 0x8F, note, 0)
            self.assertEqual(self.screen_pages.page, expected)
            self.assertEqual(self.track_focus.snapshot(), focus)
        self.assertEqual(self.engine.commands, [])
        self.assertEqual(self.engine.midi, [])

    def test_page_pads_only_handle_notes_on_the_configured_control_channel(self):
        self.configure(control_channel=14)
        self.load_sequence_sources()
        self.send(0xBE, 48, 127)
        self.send(0x9F, 49, 100)
        self.send(0xAE, 49, 100)
        self.send(0x90, 48, 100)
        self.send(0x80, 48, 64)
        self.assertEqual(self.screen_pages.page, "overview")
        self.assertEqual([(index, message.type, message.note)
                          for index, message, _ in self.engine.midi],
                         [(4, "note_on", 48), (4, "note_off", 48)])
        self.send(0x9E, 49, 100)
        self.assertEqual(self.screen_pages.page, "decks")
        rows = {b.message: (b.target, b.value, b.track) for b in self.controller.control_bindings()}
        self.assertEqual(rows["ch 15 NOTE 48"], ("Previous screen page", "decks", None))
        self.assertEqual(rows["ch 15 NOTE 49"], ("Next screen page", "decks", None))

    def test_holding_track_step_shifts_page_and_cue_pads_to_deck_navigation(self):
        self.engine.tracks[1].deck.update(bpm=120, bank_id="one")
        self.button(1)
        for note in (48, 49, 44):
            self.send(0x9F, note, 100)
            self.send(0x9F, note, 110)
            self.send(0x8F, note, 64)
        self.assertEqual(self.screen_pages.page, "overview")
        self.assertEqual(self.track_focus.snapshot()[0], 1)
        rows = {row.message: row.target for row in self.controller.control_bindings()}
        self.assertEqual(rows["ch 16 CC 21 + NOTE 48"], "Track 2: previous phrase")
        self.assertEqual(rows["ch 16 CC 21 + NOTE 49"], "Track 2: next phrase")
        self.assertEqual(rows["ch 16 CC 21 + NOTE 44"], "Track 2: rewind to start")
        self.button(1, 0)
        self.send(0x9F, 49, 100)
        self.send(0x9F, 49, 0)
        self.tap_pad(1)
        self.assertEqual(self.screen_pages.page, "decks")
        self.assertEqual(self.engine.commands, [
            (1, action, 0, None, 8) for action in ("phrase_previous", "phrase_next", "rewind", "cue_jump")
        ])

    def test_step_shift_does_not_follow_external_focus_or_survive_disconnect(self):
        self.button(1)
        self.track_focus.select(0)
        self.track_focus.select(1)
        self.tap_pad(1)
        self.button(1, 0)
        self.button(1)
        self.controller.release_input_holds()
        self.tap_pad(1)
        self.button(2)
        self.send(0x9F, 49, 100)
        self.send(0x8F, 49, 64)
        self.tap_pad(1)
        self.assertEqual(self.engine.commands, [(1, "cue_jump", 0, None, 8)] * 2)
        self.assertEqual(self.screen_pages.page, "decks")

    def test_custom_note_pads_and_steps_keep_priority_over_page_controls(self):
        profile = self.controller.profile
        self.configure(button_type="note", button_numbers=(49, *profile.button_numbers[1:]),
                       pad_numbers=(48, *profile.pad_numbers[1:]))
        self.track_focus.select(3)
        self.send(0x9F, 49, 100)
        self.send(0x9F, 48, 100)
        self.assertEqual(self.track_focus.snapshot()[0], 0)
        self.assertEqual(self.engine.commands, [(0, "play_toggle", 0, None, 7)])
        self.assertEqual(self.screen_pages.page, "overview")
        targets = [b.target for b in self.controller.control_bindings()
                   if b.message in ("ch 16 NOTE 48", "ch 16 NOTE 49")]
        self.assertCountEqual(targets, ["Focus track 1", "Track 1: play_toggle"])

    def test_slice_edges_follow_the_original_deck_and_ignore_duplicate_edges(self):
        self.press(3)
        self.send(0x9F, 37, 100)
        self.send(0x9F, 37, 110)
        self.press(4)
        self.send(0x9F, 42, 100)
        self.send(0x8F, 37, 0)
        self.send(0x8F, 37, 0)
        self.controller.clear_deck_holds()
        self.assertEqual(self.engine.commands, [
            (3, "slice_press", 1, None, 7), (4, "slice_press", 6, None, 8),
            (3, "slice_release", 1, None, 7), (4, "slice_release", 6, None, 8)])

    def test_generation_safe_note_releases_and_close_sustain_cleanup(self):
        self.load_sequence_sources()
        self.send(0x90, 60, 100)
        self.send(0xB0, 64, 127)
        self.engine.tracks[4] = replace(self.engine.tracks[4], generation=99)
        self.send(0x80, 60, 0)
        self.assertEqual(self.engine.midi[-1][2], 9)
        self.controller.close()
        self.assertEqual(self.engine.midi[-1][1].dict(), {
            "type": "control_change", "time": 0, "channel": 0, "control": 64, "value": 0})
        self.assertEqual(self.engine.midi[-1][2], 9)

    def test_failed_input_close_releases_holds_and_clock(self):
        self.load_sequence_sources()
        for _ in range(110):
            self.now += 1 / 48
            self.send(0xF8)
        self.assertEqual(self.timeline.active_source, "beatstep")
        self.send(0x90, 60, 100)
        self.send(0xB0, 64, 127)
        self.pad(4)
        self.pad(8)
        with patch.object(self.controller._port, "close", side_effect=OSError("unplugged")):
            with self.assertRaisesRegex(OSError, "unplugged"):
                self.controller.close()
        self.assertEqual(self.timeline.active_source, "internal")
        self.assertEqual([(i, msg.bytes(), gen) for i, msg, gen in self.engine.midi[2:]], [
            (4, [0x80, 60, 64], 9), (4, [0xB0, 64, 0], 9)])
        self.assertEqual(self.engine.commands[2:], [
            (0, "nudge", 0, None, 7), (0, "slice_release", 1, None, 7)])

    def test_lifecycle_hook_releases_only_selected_track_notes(self):
        self.load_sequence_sources()
        self.send(0x90, 60, 100)
        self.send(0x91, 61, 100)
        self.controller.clear_deck_holds(track_index=4)
        self.assertEqual(self.engine.midi[-1][0], 4)
        self.assertEqual(self.engine.midi[-1][1].type, "note_off")
        self.send(0x81, 61, 0)
        self.assertEqual(self.engine.midi[-1][0], 5)

    def test_focus_starts_on_track_one_and_all_sixteen_steps_only_select(self):
        self.assertEqual(self.track_focus.snapshot(), (0, 0))
        self.engine.tracks[15] = deck(80)
        for index, cc in enumerate((*range(20, 32), *range(52, 56))):
            self.send(0xBF, cc, 127)
            self.assertEqual(self.track_focus.snapshot()[0], index)
            self.send(0xBF, cc, 0)
            self.assertEqual(self.track_focus.snapshot()[0], index)
        self.assertEqual(self.engine.commands, [])
        self.rotary(0, 127)
        self.tap_pad(0)
        self.assertEqual(self.engine.commands, [
            (15, "mixer", {"gain": 1.0}, None, 80),
            (15, "play_toggle", 0, None, 80)])

    def test_empty_track_remains_selected_without_commands(self):
        self.press(14)
        for ordinal in range(16):
            self.rotary(ordinal, 127)
        for ordinal in range(8):
            self.tap_pad(ordinal)
        self.assertEqual(self.track_focus.snapshot()[0], 14)
        self.assertEqual(self.engine.commands, [])
        self.assertEqual(self.engine.midi, [])

    def test_external_focus_routes_rotaries_and_pads_without_step_buttons(self):
        self.track_focus.select(4)
        self.rotary(0, 127)
        self.tap_pad(0)
        self.track_focus.select(3)
        self.rotary(3, 0)
        self.tap_pad(1)
        self.assertEqual(self.engine.commands, [
            (4, "mixer", {"gain": 1.0}, None, 8), (4, "play_toggle", 0, None, 8),
            (3, "pitch", -16, None, 7), (3, "cue_jump", 0, None, 7)])

    def test_midi_focus_is_visible_to_cli_query_without_mutation(self):
        for index in (0, 1, 15):
            with self.subTest(index=index):
                self.press(index)
                before = self.track_focus.snapshot()
                self.assertEqual(before[0], index)
                self.assertEqual(self.execute("focus").splitlines(), [f"Focused track: {index + 1}"])
                self.assertIn("  .focus = on", self.execute(f"get {index + 1} .focus"))
                self.assertEqual(self.track_focus.snapshot(), before)
        self.assertEqual(self.engine.commands, [])
        self.assertEqual(self.engine.midi, [])

    def test_cli_focus_routes_midi_controls_to_both_track_boundaries(self):
        self.engine.tracks[15] = deck(80)
        self.execute("set 16 .focus on")
        self.assertEqual(self.track_focus.snapshot()[0], 15)
        self.rotary(0, 127)
        self.tap_pad(0)
        self.execute("focus 1")
        self.assertEqual(self.track_focus.snapshot()[0], 0)
        self.rotary(0, 0)
        self.tap_pad(1)
        self.assertEqual(self.engine.commands, [
            (15, "mixer", {"gain": 1.0}, None, 80),
            (15, "play_toggle", 0, None, 80),
            (0, "mixer", {"gain": 0.0}, None, 7),
            (0, "cue_jump", 0, None, 7)])

    def test_cli_can_focus_empty_track_without_changing_transport_or_routing(self):
        self.load_sequence_sources()
        self.send(0xFA)
        before = self.timeline.snapshot()
        channel_map = dict(self.engine.channel_map)
        self.assertEqual(self.execute("focus 16").splitlines(), ["Focused track: 16"])
        self.assertEqual(self.track_focus.snapshot(), (15, 1))
        self.rotary(0, 127)
        self.tap_pad(0)
        self.assertEqual(self.engine.commands, [])
        self.assertTrue(self.timeline.running)
        self.assertEqual(self.timeline.snapshot().beat, before.beat)
        self.assertEqual(self.engine.channel_map, channel_map)
        for channel in (0, 1, 9):
            self.send(0x90 | channel, 60, 100)
            self.send(0x80 | channel, 60, 0)
        self.assertEqual([index for index, _, _ in self.engine.midi],
                         [4, 4, 5, 5, 6, 6])

    def test_invalid_cli_focus_preserves_shared_state_and_control_destinations(self):
        self.execute("focus 5")
        before = self.track_focus.snapshot()
        self.assertEqual(before, (4, 1))
        for argument in ("0", "17", "-1", "1.5", "nan", "true", "master", "track",
                         "1 2", "1 extra", '"1'):
            with self.subTest(argument=argument):
                text = self.execute("focus " + argument)
                self.assertIn("Error:", text)
                self.assertIn("Usage:", text)
                self.assertEqual(self.track_focus.snapshot(), before)
                self.assertEqual(self.engine.commands, [])
                self.assertEqual(self.engine.midi, [])
        self.rotary(0, 127)
        self.tap_pad(0)
        self.assertEqual(self.engine.commands, [
            (4, "mixer", {"gain": 1.0}, None, 8), (4, "play_toggle", 0, None, 8)])

    def test_pad_edges_actions_and_rapid_sync_toggle(self):
        self.press(3)
        self.send(0x9F, 36, 100)
        self.send(0x9F, 36, 100)
        self.send(0x8F, 36, 64)
        for note in (44, 45, 46, 47, 47, 48, 49):
            self.send(0x9F, note, 100)
            self.send(0x8F, note, 64)
        self.assertEqual(self.engine.commands, [
            (3, "play_toggle", 0, None, 7), (3, "cue_jump", 0, None, 7),
            (3, "cue_set", 0, None, 7), (3, "phase_reset", 0, None, 7),
            (3, "sync_toggle", 0, None, 7), (3, "sync_toggle", 0, None, 7)])

    def test_sync_pad_toggles_applied_state_after_external_change(self):
        track = self.engine.tracks[0]
        self.tap_pad(3)
        # Another controller turned Sync back off before BeatStep saw an echo.
        self.engine.enqueue_param_change(0, "sync", False, generation=track.generation)
        self.pad(3)
        self.pad(3)  # Duplicate note-on is not a second toggle.
        self.pad(3, 0)
        self.assertEqual(self.engine.commands[2:], [(0, "sync_toggle", 0, None, 7)])

    def test_blues_pad_toggles_once_per_press_on_focused_deck(self):
        self.press(3)
        self.send(0x9F, 50, 100)
        self.send(0x9F, 50, 110)
        self.press(4)
        self.send(0x8F, 50, 0)
        self.send(0x9F, 50, 100)
        self.assertEqual(self.engine.commands, [
            (3, "loop_toggle", 0, None, 7), (4, "loop_toggle", 0, None, 8)])
        self.engine.tracks[4].deck["loop_state"] = "exit queued"
        bindings = {binding.control: binding for binding in self.controller.control_bindings()}
        self.assertEqual(bindings["Pad 8"].value, "exit queued")

    def test_opposed_nudges_release_original_track_after_focus_change(self):
        self.press(3)
        self.send(0x9F, 51, 127)  # Oct+/User: nudge down
        self.send(0x9F, 43, 127)  # C/1/32: nudge up
        self.press(5)  # Releases must still reach the deck while a sequencer track is focused.
        self.send(0x9F, 51, 0)
        self.send(0x8F, 43, 0)
        self.assertEqual(self.engine.commands, [
            (3, "nudge", -1, None, 7), (3, "nudge", 0, None, 7),
            (3, "nudge", 1, None, 7), (3, "nudge", 0, None, 7)])
        self.press(4)
        self.pad(4)
        self.controller.clear_deck_holds(channel=15)
        self.assertEqual(self.engine.commands[-2:], [
            (4, "nudge", -1, None, 8), (4, "nudge", 0, None, 8)])

    def test_nudge_release_does_not_change_replaced_source(self):
        self.press(3)
        self.pad(4)
        self.engine.tracks[3] = deck(77)
        self.rotary(0, 127)  # Observe replacement before the old physical release.
        self.engine.commands.clear()
        self.pad(4, 0)
        self.assertEqual(self.engine.commands, [])
        self.pad(4)
        self.assertEqual(self.engine.commands[-1], (3, "nudge", -1, None, 77))
        self.controller.close()
        self.assertEqual(self.engine.commands[-1], (3, "nudge", 0, None, 77))

    def test_nudge_release_after_cli_focus_ignores_retired_generation(self):
        self.execute("focus 4")
        self.pad(4)
        self.execute("focus 5")
        self.engine.tracks[3] = deck(77)
        self.assertEqual(self.engine.commands, [(3, "nudge", -1, None, 7)])
        self.pad(4, 0, note_off=True)
        self.tap_pad(4)
        self.assertEqual(self.engine.commands, [
            (3, "nudge", -1, None, 7),
            (4, "nudge", -1, None, 8), (4, "nudge", 0, None, 8)])

    def test_deck_rotaries_cover_gain_phase_pitch_and_both_seek_controls(self):
        self.press(1)
        for cc, value in ((10, 127), (71, 0), (71, 63), (71, 64), (71, 127),
                          (76, 0), (77, 64), (93, 64), (93, 65)):
            self.send(0xBF, cc, value)
        self.assertEqual(self.engine.commands, [
            (1, "mixer", {"gain": 1.0}, None, 8),
            (1, "phase_offset", -.5, None, 8), (1, "phase_offset", 0, None, 8),
            (1, "phase_offset", 0, None, 8), (1, "phase_offset", .5, None, 8),
            (1, "pitch", -16, None, 8), (1, "seek", 64, None, 8), (1, "seek", 64.1, None, 8)])

    def test_absolute_trim_picks_up_after_focus_and_source_change(self):
        self.engine.tracks[2].trim_db = 3.0
        for value in (127, 90, 0, 127):
            self.send(0xBF, 74, value)
        self.assertEqual(self.engine.commands, [(0, "mixer", {"trim_db": 6.0}, None, 7)])
        self.press(2)
        for value in (126, 80):
            self.send(0xBF, 74, value)
        self.assertEqual(len(self.engine.commands), 1)
        bindings = {row.control: row for row in self.controller.control_bindings()}
        self.assertEqual(bindings["Rotary 2"].value, "+3.00 dB")
        self.assertIn("pickup", bindings["Rotary 2"].mode)
        for value in (60, 0):
            self.send(0xBF, 74, value)
        self.assertEqual(self.engine.commands[1:], [
            (2, "mixer", {"trim_db": 60 * 6 / 127}, None, 9),
            (2, "mixer", {"trim_db": 0.0}, None, 9)])
        self.engine.tracks[2] = self.synth(1, generation=99)
        self.send(0xBF, 74, 127)
        self.assertEqual(len(self.engine.commands), 3)

    def test_relative_trim_uses_saved_value_accumulates_and_clamps(self):
        self.engine.tracks[0].trim_db = 3.0
        self.configure(rotary_modes=("offset",) * 16)
        for value in (65, 65, 127, 127, 127, 0, 0):
            self.rotary(1, value)
        first, second, limit, down, zero = [command[2]["trim_db"] for command in self.engine.commands]
        self.assertAlmostEqual(first, 3 + 6 / 127)
        self.assertAlmostEqual(second, 3 + 12 / 127)
        self.assertEqual((limit, zero), (6, 0))
        self.assertAlmostEqual(down, 6 - 64 * 6 / 127)

    def test_intermediate_trim_echo_preserves_later_detents_and_external_edits(self):
        track = self.engine.tracks[0]
        self.configure(rotary_modes=("offset",) * 16)
        self.rotary(1, 65)
        self.rotary(1, 65)
        track.trim_db = 6 / 127
        self.rotary(1, 65)
        self.assertAlmostEqual(self.engine.commands[-1][2]["trim_db"], 18 / 127)
        track.trim_db = 4
        self.rotary(1, 63)
        self.assertAlmostEqual(self.engine.commands[-1][2]["trim_db"], 4 - 6 / 127)

    def test_rotary_seven_selects_eleven_loop_sizes_and_reports_cached_selection(self):
        self.press(4)
        for value in (0, 12, 24, 35, 47, 59, 70, 82, 94, 105, 127):
            self.send(0xBF, 73, value)
        self.assertEqual(self.engine.commands, [
            (4, "loop_bars", bars, None, 8)
            for bars in (1/32, 1/16, 0.125, 0.25, 0.5, 1, 2, 4, 8, 16, 32)])
        self.engine.tracks[4].deck["loop_bars"] = 1/32
        bindings = {binding.control: binding for binding in self.controller.control_bindings()}
        self.assertEqual(bindings["Rotary 7"].value, "1/32 bars")

    def test_relative_rotary_seven_steps_and_clamps_loop_sizes(self):
        self.configure(rotary_modes=("offset",) * 16)
        for value in (65, 65) + (63,) * 12:
            self.rotary(6, value)
        self.assertEqual(self.engine.commands, [
            (0, "loop_bars", bars, None, 7)
            for bars in (32, 16, 8, 4, 2, 1, 0.5, 0.25, 0.125, 1/16, 1/32)])
        self.screen_pages.enable_follow()
        self.screen_pages.activity("decks")
        self.rotary(6, 64)  # Neutral relative message isn't a gesture.
        self.assertEqual(self.screen_pages.page, "decks")
        self.rotary(6, 63)  # Another detent at 1/32 still shows the length.
        self.assertEqual(self.screen_pages.display(0), ("session", 0, None))

    def test_rejected_loop_resize_does_not_pin_encoder_at_limit(self):
        self.configure(rotary_modes=("offset",) * 16)
        receipt = SimpleNamespace(applied=None)
        with patch.object(self.engine, "enqueue_param_change", return_value=receipt):
            self.rotary(6, 65)
        receipt.applied = False
        self.rotary(6, 65)
        self.assertEqual(self.engine.commands, [(0, "loop_bars", 32, None, 7)])

    def test_applied_loop_resize_then_external_reset_releases_encoder_limit(self):
        self.configure(rotary_modes=("offset",) * 16)
        receipt = SimpleNamespace(applied=None)
        with patch.object(self.engine, "enqueue_param_change", return_value=receipt):
            self.rotary(6, 65)  # 16 -> 32
        receipt.applied = True
        # Another controller restored 16 before the next detent.
        self.engine.tracks[0].deck["loop_bars"] = 16
        self.rotary(6, 65)
        self.assertEqual(self.engine.commands, [(0, "loop_bars", 32, None, 7)])

    def test_pending_loop_request_survives_coalesced_earlier_echo(self):
        self.configure(rotary_modes=("offset",) * 16)
        receipts = [SimpleNamespace(applied=None) for _ in range(3)]
        with patch.object(self.engine, "enqueue_param_change", side_effect=receipts):
            for _ in receipts:
                self.rotary(6, 63)  # 16 -> 8 -> 4 -> 2
        receipts[0].applied = receipts[1].applied = True
        self.engine.tracks[0].deck["loop_bars"] = 4
        self.rotary(6, 63)
        self.assertEqual(self.engine.commands, [(0, "loop_bars", 1, None, 7)])

    def test_failed_enqueue_does_not_advance_the_rotary(self):
        self.configure(rotary_modes=("offset",) * 16)
        with patch.object(self.engine, "enqueue_param_change", side_effect=BufferError("queue full")):
            with self.assertRaises(BufferError):
                self.rotary(6, 63)
        self.rotary(6, 63)
        self.assertEqual(self.engine.commands, [(0, "loop_bars", 8, None, 7)])

    def test_all_relative_encodings_use_signed_seek_deltas(self):
        for mode, positive, negative in (
                ("twos_complement", 1, 127), ("offset", 65, 63),
                ("sign_magnitude", 1, 65)):
            with self.subTest(mode=mode):
                self.configure(rotary_modes=(mode,) * 16)
                self.engine.commands.clear()
                self.rotary(4, positive)
                self.rotary(4, negative)
                self.rotary(5, positive)
                self.assertEqual([command[2] for command in self.engine.commands],
                                 [17, 12, 12.1])

    def test_neutral_relative_messages_leave_pending_load_and_pitch_untouched(self):
        self.engine.tracks[0].deck.update(loading=True, requested_track_id="1")
        for mode, neutral in (("offset", 64), ("twos_complement", 0),
                              ("sign_magnitude", 0), ("sign_magnitude", 64)):
            with self.subTest(mode=mode, neutral=neutral):
                self.configure(rotary_modes=(mode,) * 16)
                for rotary in range(8):
                    self.rotary(rotary, neutral)
                self.assertEqual(self.engine.commands, [])

    def test_stationary_absolute_fine_encoder_does_not_replace_song_load_with_seek(self):
        self.rotary(5, 64)
        self.engine.tracks[0].deck.update(loading=True, requested_track_id="1")
        self.rotary(5, 64)
        self.assertEqual(self.engine.commands, [])
        self.rotary(5, 65)
        self.assertEqual(self.engine.commands, [(0, "seek", 12.1, None, 7)])

    def test_seek_detents_follow_accepted_target_until_playback_commits(self):
        self.configure(rotary_modes=("offset",) * 16)
        deck = self.engine.tracks[0].deck
        deck.update(play=True, request_id=5)
        first = SimpleNamespace(applied=None)
        second = SimpleNamespace(applied=None)
        with patch.object(self.engine, "enqueue_param_change", side_effect=[first, second]) as send:
            self.rotary(4, 65)  # 12 -> 17
            deck["position"] = 12.2
            self.rotary(5, 65)  # Playhead advanced before either receipt.
            self.assertAlmostEqual(send.call_args.args[2], 17.1)
        first.applied = second.applied = True
        deck.update(loading=True, position=12.4, request_id=7, requested_seek=17.1)
        with patch.object(self.engine, "enqueue_param_change", return_value=SimpleNamespace(applied=True)) as send:
            self.rotary(5, 65)
            self.assertAlmostEqual(send.call_args.args[2], 17.2)
        deck.update(loading=False, position=17.5, request_id=8, requested_seek=None)
        self.rotary(5, 65)
        self.assertAlmostEqual(self.engine.commands[-1][2], 17.6)

    def test_seek_rebases_on_superseding_seek_rejection_and_song_change(self):
        self.configure(rotary_modes=("offset",) * 16)
        deck = self.engine.tracks[0].deck
        with patch.object(self.engine, "enqueue_param_change", return_value=SimpleNamespace(applied=True)):
            self.rotary(4, 65)
        deck.update(loading=True, requested_seek=0.0)  # Another control sought to the start.
        with patch.object(self.engine, "enqueue_param_change", return_value=SimpleNamespace(applied=False)) as send:
            self.rotary(5, 65)
            self.assertAlmostEqual(send.call_args.args[2], 0.1)
        self.rotary(4, 65)
        deck.update(loading=False, requested_seek=None, track_id="1", position=0.0)
        self.rotary(5, 65)
        self.assertEqual(self.engine.commands, [(0, "seek", 5, None, 7), (0, "seek", 0.1, None, 7)])

    def test_song_detents_advance_or_cancel_an_accepted_load(self):
        self.configure(rotary_modes=("offset",) * 16)
        deck = self.engine.tracks[0].deck
        for delta, slot in ((1, 3), (-1, 1)):
            with self.subTest(delta=delta):
                deck.update(loading=False, requested_track_id="0")
                with patch.object(self.engine, "enqueue_deck_selection", return_value=SimpleNamespace(applied=True)):
                    self.rotary(7, 65)
                deck.update(loading=True, requested_track_id="1")
                self.rotary(7, 64 + delta)
                self.assertEqual(self.engine.commands[-1], (0, "index", slot, None, 7))

    def test_failed_song_load_rebases_on_the_still_playing_song(self):
        self.configure(rotary_modes=("offset",) * 16)
        with patch.object(self.engine, "enqueue_deck_selection", return_value=SimpleNamespace(applied=True)):
            self.rotary(7, 65)
        self.engine.tracks[0].deck.update(loading=False, requested_track_id="1")
        self.rotary(7, 65)
        self.assertEqual(self.engine.commands, [(0, "index", 2, None, 7)])

    def test_song_steps_are_immediate_accumulate_and_clamp(self):
        self.send(0xBF, 75, 10)
        self.assertEqual(self.engine.commands, [])
        for value, expected in ((11, 2), (12, 3), (13, 4), (14, 4),
                                (13, 3), (12, 2), (11, 1), (10, 1)):
            self.send(0xBF, 75, value)
            self.assertEqual(self.engine.commands[-1], (0, "index", expected, None, 7))
        self.assertEqual(self.engine.tracks[0].plugin.values["index"], 1)
        self.engine.tracks[0] = deck(77)
        count = len(self.engine.commands)
        self.send(0xBF, 75, 10)
        self.assertEqual(len(self.engine.commands), count)
        self.send(0xBF, 75, 11)
        self.assertEqual(self.engine.commands[-1], (0, "index", 2, None, 77))

    def test_absolute_delta_controls_seed_again_after_focus_change(self):
        self.rotary(7, 64)
        self.rotary(5, 64)
        self.assertEqual(self.engine.commands, [])
        self.rotary(7, 65)
        self.rotary(5, 65)
        self.assertEqual(self.engine.commands, [
            (0, "index", 2, None, 7), (0, "seek", 12.1, None, 7)])
        self.press(1)
        self.rotary(7, 10)
        self.rotary(5, 10)
        self.assertEqual(len(self.engine.commands), 2)
        self.rotary(7, 11)
        self.rotary(5, 11)
        self.assertEqual(self.engine.commands[-2:], [
            (1, "index", 2, None, 8), (1, "seek", 12.1, None, 8)])
        self.press(0)
        self.rotary(7, 100)
        self.rotary(5, 100)
        self.assertEqual(len(self.engine.commands), 4)

    def test_external_focus_away_and_back_reseeds_absolute_delta_controls(self):
        self.rotary(7, 64)
        self.rotary(5, 64)
        self.track_focus.select(1)
        self.track_focus.select(0)
        self.rotary(7, 10)
        self.rotary(5, 10)
        self.assertEqual(self.engine.commands, [])
        self.rotary(7, 11)
        self.rotary(5, 11)
        self.assertEqual(self.engine.commands, [
            (0, "index", 2, None, 7), (0, "seek", 12.1, None, 7)])

    def test_reselecting_same_focus_preserves_absolute_delta_baselines(self):
        self.rotary(7, 64)
        self.rotary(5, 64)
        before = self.track_focus.snapshot()
        self.track_focus.select(0)
        self.execute("focus 1")
        self.press(0)
        self.assertEqual(self.track_focus.snapshot(), before)
        self.rotary(7, 65)
        self.rotary(5, 65)
        self.assertEqual(self.engine.commands, [
            (0, "index", 2, None, 7), (0, "seek", 12.1, None, 7)])

    def test_deck_inserts_flatten_eight_exposed_typed_parameters(self):
        self.engine.tracks[0].effects = [
            PluginSnapshot(20, name="plugdata-fx", manufacturer_name="plugdata", parameters={
                "volume": ParameterSnapshot(range=(0, 2)),
                "midi": ParameterSnapshot(label="MIDI CC 0|1"),
                "amount": ParameterSnapshot(range=(-2, 2)),
                "switch": ParameterSnapshot(kind="bool")}),
            PluginSnapshot(21, parameters={
                "mode": ParameterSnapshot(kind="enum", valid_values=("A", "B", "C")),
                "count": ParameterSnapshot(kind="int", range=(2, 10)),
                **{f"extra{n}": ParameterSnapshot(range=(0, 1)) for n in range(5)}})]
        for ordinal in range(8, 16):
            self.rotary(ordinal, 127)
        self.assertEqual(self.engine.commands, [
            (0, "amount", 2, 0, 7), (0, "switch", True, 0, 7),
            (0, "mode", "C", 1, 7), (0, "count", 10, 1, 7),
            *[(0, f"extra{n}", 1, 1, 7) for n in range(4)]])
        self.engine.tracks[0].effects = [PluginSnapshot(22, parameters={
            "new": ParameterSnapshot(range=(10, 20))})]
        self.rotary(8, 0)
        self.assertEqual(self.engine.commands[-1], (0, "new", 10, 0, 7))

    def test_non_deck_banks_have_thirteen_controls_and_clamp(self):
        self.engine.tracks[2] = self.synth(27)
        self.press(2)
        ccs = (71, 76, 77, 93, 73, 114, 18, 19, 16, 17, 91, 79, 72)
        for cc in ccs:
            self.send(0xBF, cc, 127)
        self.assertEqual([command[1] for command in self.engine.commands],
                         [f"p{n}" for n in range(13)])
        self.rotary(7, 10)
        self.rotary(7, 11)
        for cc in ccs:
            self.send(0xBF, cc, 0)
        self.assertEqual([command[1] for command in self.engine.commands[-13:]],
                         [f"p{n}" for n in range(13, 26)])
        self.rotary(7, 12)
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (2, "p26", 127, None, 30))
        count = len(self.engine.commands)
        self.rotary(3, 127)
        self.assertEqual(len(self.engine.commands), count)
        self.rotary(7, 10)
        self.rotary(2, 0)
        self.assertEqual(self.engine.commands[-1], (2, "p0", 0, None, 30))

    def test_banks_persist_per_track_clamp_on_metadata_and_reset_on_generation(self):
        self.engine.tracks[2] = self.synth(29)
        self.engine.tracks[3] = self.synth(29, generation=31)
        self.press(2)
        self.rotary(7, 10)
        self.rotary(7, 12)
        self.press(3)
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (3, "p0", 127, None, 31))
        self.press(2)
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (2, "p26", 127, None, 30))
        self.engine.tracks[2].plugin = self.synth(15).plugin
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (2, "p13", 127, None, 30))
        self.engine.tracks[2] = self.synth(29, generation=99)
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (2, "p0", 127, None, 99))

    def test_absolute_bank_delta_tracks_each_step_and_reseeds_on_external_focus(self):
        self.engine.tracks[2] = self.synth(43)
        self.press(2)
        self.rotary(7, 64)
        self.rotary(7, 65)
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (2, "p13", 127, None, 30))
        self.rotary(7, 66)
        self.rotary(2, 0)
        self.assertEqual(self.engine.commands[-1], (2, "p26", 0, None, 30))
        self.rotary(7, 67)
        self.rotary(2, 127)
        self.assertEqual(self.engine.commands[-1], (2, "p39", 127, None, 30))
        self.track_focus.select(0)
        self.track_focus.select(2)
        self.rotary(7, 10)
        self.rotary(2, 0)
        self.assertEqual(self.engine.commands[-1], (2, "p39", 0, None, 30))

    def test_applied_boolean_retains_fraction_across_threshold(self):
        self.configure(rotary_modes=("offset",) * 16)
        plugin = self.engine.tracks[2].plugin = PluginSnapshot(
            40, parameters={"switch": ParameterSnapshot(kind="bool")})
        self.press(2)
        receipt = SimpleNamespace(applied=True)
        with patch.object(self.engine, "enqueue_param_change", return_value=receipt) as send:
            self.rotary(2, 127)  # 63/127 is still off.
            self.rotary(2, 65)
            self.assertIs(send.call_args.args[2], True)
        plugin.values["switch"] = True
        self.rotary(2, 63)
        self.assertEqual(self.engine.commands, [(2, "switch", False, None, 9)])

    def test_relative_plugin_parameters_preserve_types_and_skip_global_volume(self):
        self.configure(rotary_modes=("twos_complement",) * 16)
        self.engine.tracks[2].plugin = PluginSnapshot(
            40, name="plugdata", manufacturer_name="plugdata", parameters={
                "volume": ParameterSnapshot(range=(0, 2)),
                "amount": ParameterSnapshot(range=(-2, 2)),
                "switch": ParameterSnapshot(kind="bool"),
                "mode": ParameterSnapshot(kind="enum", valid_values=("A", "B", "C")),
                "count": ParameterSnapshot(kind="int", range=(2, 10))})
        self.press(2)
        for ordinal in range(2, 6):
            for delta in (63, 63, 1):
                self.rotary(ordinal, delta)
        self.assertEqual(self.engine.commands[2::3], [
            (2, "amount", 2, None, 9), (2, "switch", True, None, 9),
            (2, "mode", "C", None, 9), (2, "count", 10, None, 9)])
        self.assertIs(type(self.engine.commands[5][2]), bool)
        self.assertIs(type(self.engine.commands[11][2]), int)
        for ordinal in range(2, 6):
            for delta in (64, 65):
                self.rotary(ordinal, delta)
        self.assertEqual(self.engine.commands[13::2], [
            (2, "amount", -2, None, 9), (2, "switch", False, None, 9),
            (2, "mode", "A", None, 9), (2, "count", 2, None, 9)])

    def test_sequence_tracks_with_synths_accept_parameters_but_not_performance_pads(self):
        self.load_sequence_sources()
        for index, generation in enumerate((9, 10, 11), start=4):
            self.press(index)
            self.rotary(0, 127)
            self.rotary(2, 127)
            self.tap_pad(0)
            self.assertEqual(self.engine.commands[-2:], [
                (index, "mixer", {"gain": 1.0}, None, generation),
                (index, "p0", 127, None, generation)])
        self.assertEqual(len(self.engine.commands), 6)

    def test_non_deck_pads_and_sequences_to_decks_do_not_trigger(self):
        self.engine.tracks[3] = self.synth(1)
        self.press(3)
        for ordinal in range(8):
            self.tap_pad(ordinal)
        for index, channel in enumerate((0, 1, 9), start=4):
            self.engine.tracks[index] = deck(90 + index)
            self.press(index)
            self.tap_pad(0)
            self.send(0x90 | channel, 60, 100)
        self.assertEqual(self.engine.commands, [
            (index, "play_toggle", 0, None, 90 + index) for index in range(4, 7)])
        self.assertEqual(self.engine.midi, [])

    def test_configurable_note_steps_cc_pads_and_channel_separation(self):
        self.load_sequence_sources()
        self.configure(button_type="note", button_numbers=tuple(range(80, 96)),
                       pad_type="cc", pad_numbers=tuple(range(60, 68)))
        self.send(0x9F, 83, 127)
        self.send(0x9F, 83, 0)
        self.assertEqual(self.track_focus.snapshot()[0], 3)
        self.pad(0)
        self.pad(0)
        self.pad(0, 0)
        self.tap_pad(0)
        self.assertEqual(self.engine.commands, [(3, "play_toggle", 0, None, 7)] * 2)
        self.send(0x90, 60, 127)
        self.assertEqual(self.engine.midi[-1][0], 4)
        with self.assertRaisesRegex(ValueError, "distinct MIDI channels"):
            BeatStepProProfile(control_channel=0)

    def filtered_track(self, index=0):
        track = self.engine.tracks[index]
        track.deck.pop("sync_filter", None)
        track.deck["tracks"] = [{"id": str(n)} for n in range(8)]
        track.deck["song_bpms"] = {
            "0": None, "1": 120.0, "2": 0.0, "3": 128.0, "6": 90.0,
        }
        track.plugin.values["index"] = 1
        track.deck["track_id"] = "0"
        return track

    def test_filtered_relative_steps_accumulate_across_gaps_and_clamp(self):
        for mode, positive, negative in (
                ("twos_complement", 1, 127), ("offset", 65, 63),
                ("sign_magnitude", 1, 65)):
            with self.subTest(mode=mode):
                track = self.filtered_track()
                self.configure(rotary_modes=(mode,) * 16)
                self.engine.commands.clear()
                for value in (positive,) * 4 + (negative,) * 4:
                    self.rotary(7, value)
                self.assertEqual(self.engine.commands, [
                    (0, "index", index, None, 7) for index in (7, 2, 4, 2, 7)])
                self.assertEqual(track.plugin.values["index"], 1)
                binding = next(binding for binding in self.controller.control_bindings()
                               if binding.control == "Rotary 8")
                self.assertEqual(binding.range, "1 .. 8")

    def test_filtered_absolute_delta_steps_count_eligible_entries(self):
        track = self.filtered_track()
        self.rotary(7, 64)
        self.assertEqual(self.engine.commands, [])
        for value in (65, 66, 68, 67, 65, 0):
            self.rotary(7, value)
        self.assertEqual(self.engine.commands, [
            (0, "index", index, None, 7) for index in (7, 2, 4, 2, 7)])
        self.assertEqual(track.plugin.values["index"], 1)

    def test_filtered_steps_start_from_unavailable_current_index(self):
        for current, delta, expected in (
                (3, 1, 7), (3, -1, 4), (3, 2, 2), (6, -2, 2)):
            with self.subTest(current=current, delta=delta):
                track = self.filtered_track()
                track.plugin.values["index"] = current
                track.deck["track_id"] = str(current - 1)
                self.configure(rotary_modes=("offset",) * 16)
                self.engine.commands.clear()
                self.rotary(7, 64 + delta)
                self.assertEqual(self.engine.commands, [(0, "index", expected, None, 7)])

    def test_filtered_steps_follow_updated_analysis_and_optimistic_index(self):
        track = self.filtered_track()
        self.rotary(7, 10)
        self.rotary(7, 12)
        self.assertEqual(self.engine.commands, [(0, "index", 2, None, 7)])
        track.deck["song_bpms"]["6"] = 140.0
        self.rotary(7, 13)
        self.assertEqual(self.engine.commands[-1], (0, "index", 4, None, 7))
        track.deck["song_bpms"]["3"] = 0.0
        self.rotary(7, 12)
        self.assertEqual(self.engine.commands[-1], (0, "index", 7, None, 7))
        self.assertEqual(track.plugin.values["index"], 1)
        track.deck["song_bpms"]["4"] = 125.0
        count = len(self.engine.commands)
        self.controller.control_bindings()
        self.assertEqual(len(self.engine.commands), count)
        self.rotary(7, 11)
        self.assertEqual(self.engine.commands[-1], (0, "index", 5, None, 7))

    def test_rotary_keeps_optimistic_song_when_the_playlist_is_renumbered(self):
        track = self.filtered_track()
        self.rotary(7, 64)
        self.rotary(7, 65)
        entries = track.deck["tracks"]
        track.deck["tracks"] = [entries[i] for i in (6, 1, 3, 0, 2, 4, 5, 7)]
        track.plugin.values["index"] = 4
        self.rotary(7, 66)
        self.assertEqual(self.engine.commands, [(0, "index", slot, None, 7) for slot in (7, 2)])

    def test_filtered_empty_selection_leaves_gain_transport_and_seek_available(self):
        self.press(3)
        track = self.filtered_track(3)
        track.deck["song_bpms"] = {"0": None, "1": 0.0}
        for value in (1, 127, 10):
            self.rotary(7, value)
        self.assertEqual(self.engine.commands, [])
        self.rotary(0, 127)
        self.tap_pad(0)
        self.rotary(4, 127)
        self.assertEqual(self.engine.commands, [
            (3, "mixer", {"gain": 1.0}, None, 7),
            (3, "play_toggle", 0, None, 7), (3, "seek", 127.0, None, 7)])

    def test_filter_optout_steps_include_pending_failed_and_missing_entries(self):
        track = self.filtered_track()
        track.deck["sync_filter"] = False
        track.plugin.values["index"] = 7
        track.deck["track_id"] = "6"
        for value in range(8):
            self.rotary(7, value)
        self.assertEqual(self.engine.commands, [
            (0, "index", index, None, 7) for index in (2, 4, 1, 3, 5, 6, 8)])
