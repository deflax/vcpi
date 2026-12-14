"""Exercise the K2's red-layer wire map without MIDI or audio hardware."""

import unittest
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, call, patch

from vcpi.controllers.xone_k2 import XoneK2Controller
from vcpi.host import VcpiCore
from vcpi.link import LinkSync
from vcpi.midi import MidiOutPort
from vcpi.models import InstrumentTrack, NUM_TRACKS, ScreenPages, TrackFocus
from vcpi.presentation.screen_dashboard import Dashboard
from vcpi.presentation.screen_state import PlaylistState, screen_state
from vcpi.timeline import MusicalTimeline


class XoneK2Tests(unittest.TestCase):
    engine: SimpleNamespace
    focus: TrackFocus
    pages: ScreenPages
    k2: XoneK2Controller

    def setUp(self):
        self.engine = SimpleNamespace(
            tracks=[None] * NUM_TRACKS, enqueue_track_change=Mock(), enqueue_param_change=Mock(),
            enqueue_deck_command=Mock(), enqueue_deck_selection=Mock(), track_peak=lambda _: 0.0, master_peak=0.0)
        self.focus = TrackFocus()
        self.pages = ScreenPages()
        self.clock = Mock(return_value=0.0)
        self.timeline = MusicalTimeline(LinkSync(), clock=self.clock)
        self.timeline.on_clock_activity = lambda: self.pages.activity("overview")
        self.k2 = XoneK2Controller(self.engine, self.timeline, self.focus, self.pages)
        self.engine.tracks[0] = InstrumentTrack("One", "", None, source_type="deck", generation=2,
                                                gain=0.5, deck={"bank_id": "A", "track_id": "one", "loop_bars": 4,
                                                                "loop_state": "off"})
        self.engine.tracks[1] = InstrumentTrack("Two", "", None, source_type="deck", generation=3,
                                                deck={"bank_id": "B", "track_id": "two"})
        self.one = dict(generation=2, expected_bank_id="A", expected_song_id="one")
        self.two = dict(generation=3, expected_bank_id="B", expected_song_id="two")

    def midi(self, status, number, value):
        self.k2.on_midi(([status, number, value], 0))

    def cc(self, number, value):
        self.midi(0xBE, number, value)

    def tap(self, note):
        self.midi(0x9E, note, 127)
        self.midi(0x8E, note, 127)

    def test_strips_ignore_focus_other_layers_and_wrong_channel(self):
        self.tap(41)
        self.assertEqual(self.focus.snapshot()[0], 1)
        self.midi(0xBD, 4, 127)  # Wrong MIDI channel.
        self.cc(26, 127)         # Amber high pot.
        self.cc(48, 127)         # Green high pot.
        self.tap(76)            # Amber focus.
        self.cc(16, 12)          # Below pickup point: no gain jump.
        self.engine.enqueue_track_change.assert_not_called()
        self.assertEqual(self.focus.snapshot()[0], 1)

        self.cc(16, 90)          # Cross the saved gain in one move.
        self.cc(16, 92)
        self.cc(5, 127)
        self.cc(9, 0)
        self.cc(13, 63)
        self.cc(13, 64)
        self.assertEqual(self.engine.enqueue_track_change.call_args_list, [
            call(0, generation=2, gain=90 / 127), call(0, generation=2, gain=92 / 127),
            call(1, generation=3, eq_high=6.0), call(1, generation=3, eq_mid=-24.0),
            call(1, generation=3, eq_low=0.0), call(1, generation=3, eq_low=0.0),
        ])
        self.engine.enqueue_track_change.reset_mock()
        self.engine.tracks[0] = InstrumentTrack("Replacement", "", None, source_type="pd", generation=7, gain=0.25)
        self.cc(16, 40)  # Can't reuse either pickup or the old position across replacement.
        self.engine.enqueue_track_change.assert_not_called()
        self.cc(16, 30)
        self.engine.enqueue_track_change.assert_called_once_with(0, generation=7, gain=30 / 127)

    def test_fixed_strip_loop_and_focused_transport_are_independent(self):
        self.tap(41)
        self.cc(0, 1)
        self.cc(0, 1)  # A second detent before the audio owner publishes the first.
        self.cc(0, 127)
        self.tap(52)
        self.tap(36)
        self.tap(37)
        self.tap(38)
        self.tap(39)
        self.tap(39)
        self.tap(13)
        self.tap(28)  # I rewinds the focused song, not the strip whose loop was toggled.
        for note in (32, 35):  # E and H are free.
            self.tap(note)
        self.assertEqual(self.engine.enqueue_param_change.call_args_list, [
            call(0, "loop_bars", 8, generation=2), call(0, "loop_bars", 16, generation=2),
            call(0, "loop_bars", 8, generation=2),
        ])
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "loop_toggle", generation=2), call(1, "play_toggle", generation=3),
            call(1, "cue_jump", generation=3), call(1, "cue_set", **self.two),
            call(1, "sync_toggle", generation=3), call(1, "sync_toggle", generation=3),
            call(1, "phase_reset", generation=3), call(1, "rewind", **self.two),
        ])
        self.focus.select(15)
        self.tap(36)  # Empty focus doesn't route to another deck.
        self.tap(28)
        self.assertEqual(self.engine.enqueue_deck_command.call_count, 8)

    def test_phrase_pads_target_focused_song_once_per_press(self):
        self.engine.tracks[1].deck["bpm"] = 120
        self.tap(41)
        self.midi(0x9D, 33, 127)  # Wrong channel.
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=0) as clock:
            self.midi(0x9E, 33, 127)
            self.midi(0x9E, 33, 110)
            clock.return_value = 1
            self.k2.poll(0.0)
            self.midi(0x9E, 33, 0)
            self.tap(34)
        rows = {row.control: row for row in self.k2.control_bindings()}
        self.assertEqual((rows["Grid F"].message, rows["Grid F"].target), ("ch 15 Note 33", "Track 2: previous phrase"))
        self.assertEqual((rows["Grid G"].message, rows["Grid G"].target), ("ch 15 Note 34", "Track 2: next phrase"))
        self.focus.select(15)
        self.tap(34)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(1, "phrase_previous", **self.two), call(1, "phrase_next", **self.two),
        ])

    def test_intermediate_loop_echo_does_not_consume_later_detents(self):
        for _ in range(2):
            self.cc(0, 1)
        self.engine.tracks[0].deck["loop_bars"] = 8
        self.cc(0, 1)
        self.engine.enqueue_param_change.assert_called_with(0, "loop_bars", 32, generation=2)
        self.engine.tracks[0].deck["loop_bars"] = 0.25
        self.cc(0, 127)
        self.engine.enqueue_param_change.assert_called_with(0, "loop_bars", 0.125, generation=2)

    def test_rejected_loop_detent_rebases_on_the_applied_length(self):
        first = SimpleNamespace(applied=None)
        latest = SimpleNamespace(applied=None)
        self.engine.enqueue_param_change.side_effect = [first, SimpleNamespace(applied=None), latest, None]
        self.cc(0, 1)
        self.cc(0, 1)
        first.applied = False
        self.cc(0, 1)  # The second request is still in flight.
        self.engine.enqueue_param_change.assert_called_with(0, "loop_bars", 32, generation=2)
        latest.applied = False
        self.cc(0, 127)
        self.engine.enqueue_param_change.assert_called_with(0, "loop_bars", 2, generation=2)

    def test_loop_detent_at_limit_follows_the_strip_not_track_focus(self):
        self.tap(41)
        self.engine.tracks[0].deck["loop_bars"] = 32
        self.pages.enable_follow()
        self.pages.activity("mixer")
        self.cc(0, 0)
        self.assertEqual(self.pages.page, "mixer")
        self.cc(0, 1)
        focused, _ = self.focus.snapshot()
        self.assertEqual(self.pages.display(focused), ("session", 0, None))
        self.assertEqual(focused, 1)
        self.engine.enqueue_param_change.assert_not_called()

    def test_grid_jumps_target_only_the_focused_deck(self):
        self.tap(41)
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=0) as clock:
            for note in (29, 30):
                self.tap(note)
            self.midi(0x9E, 31, 127)
            for note in (29, 30):
                self.tap(note)
            self.midi(0x8E, 31, 127)
            clock.return_value = 1
            self.k2.poll(0.0)  # Tapping both pads does not leave a repeat armed.
        self.focus.select(4)
        self.tap(29)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(1, "beat_jump", beats, **self.two) for beats in (-4, 4, -16, 16)
        ])

    def test_held_jumps_accelerate_without_led_output_and_stop_on_release(self):
        for note, beats in ((29, -4), (30, 4), (29, -16), (30, 16)):
            with self.subTest(beats=beats), patch("vcpi.controllers.xone_k2.monotonic", return_value=0) as clock:
                commands = self.engine.enqueue_deck_command
                commands.reset_mock()
                if abs(beats) == 16:
                    self.midi(0x9E, 31, 127)
                self.midi(0x9E, note, 127)
                if abs(beats) == 16:
                    self.midi(0x8E, 31, 127)  # Repeats keep the size selected on press.
                clock.return_value = 0.1
                self.midi(0x9E, note, 127)  # Duplicate note-on does not restart the delay.
                for now, expected in ((0.34, 1), (0.35, 2), (0.60, 2), (0.62, 3),
                                      (0.81, 3), (0.83, 4), (0.98, 4), (1.00, 5),
                                      (1.15, 5), (1.17, 6), (4.00, 7), (4.01, 7)):
                    clock.return_value = now
                    self.k2.poll(0.0)
                    self.assertEqual(commands.call_count, expected, now)
                self.midi(0x9E, note, 0)
                clock.return_value = 5
                self.k2.poll(0.0)
                self.assertEqual(commands.call_args_list, [
                    call(0, "beat_jump", beats, **self.one)] * 7)

    def test_held_jump_waits_for_pending_seek_and_latest_pad_wins(self):
        deck = self.engine.tracks[0].deck
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=0) as clock:
            self.midi(0x9E, 29, 127)
            deck["loading"] = True
            clock.return_value = 1
            self.k2.poll(0.0)
            self.engine.enqueue_deck_command.assert_called_once_with(
                0, "beat_jump", -4, **self.one)
            deck["loading"] = False
            self.k2.poll(0.0)
            self.midi(0x9E, 30, 127)
            clock.return_value = 1.4
            self.k2.poll(0.0)
            self.midi(0x8E, 30, 127)
            clock.return_value = 2
            self.k2.poll(0.0)  # The earlier pad is still held but doesn't resume.
            self.midi(0x8E, 29, 127)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "beat_jump", beats, **self.one) for beats in (-4, -4, 4, 4)
        ])

    def test_held_jump_stops_when_its_target_or_input_changes(self):
        track = self.engine.tracks[0]
        for change in (
            lambda: (self.focus.select(1), self.focus.select(0)),
            lambda: setattr(track, "generation", 9),
            lambda: track.deck.update(track_id="next"),
            lambda: self.k2.clear_deck_holds(track_index=0),
            self.k2.close_input,
        ):
            with self.subTest(change=change), patch("vcpi.controllers.xone_k2.monotonic", return_value=0) as clock:
                track.generation = 2
                track.deck["track_id"] = "original"
                commands = self.engine.enqueue_deck_command
                commands.reset_mock()
                self.midi(0x9E, 30, 127)
                change()
                clock.return_value = 1
                self.k2.poll(0.0)
                self.midi(0x8E, 30, 127)
                commands.assert_called_once_with(0, "beat_jump", 4, **{**self.one, "expected_song_id": "original"})

    def test_failed_reader_cancels_holds_before_monitor_cleanup(self):
        self.engine.tracks[0].deck.update(play=True, bpm=120)
        with patch("vcpi.controllers.xone_k2.monotonic", self.clock):
            for note in (26, 30, 38, 25):
                self.midi(0x9E, note, 127)
            self.clock.return_value = 1
            with patch.object(self.k2, "_input", SimpleNamespace(reader_failed=True)):
                self.k2.poll(0.0)
                self.engine.tracks[0].deck["play"] = False
                self.k2.poll(0.0)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "k2_nudge_start", 1.0, **self.one),
            call(0, "beat_jump", 4, **self.one),
            call(0, "k2_nudge_end", generation=2, expected_bank_id="A"),
        ])

    def test_failed_input_close_cancels_repeats_nudges_and_tap_tempo(self):
        self.engine.tracks[0].deck["play"] = True
        with patch("vcpi.controllers.xone_k2.monotonic", self.clock):
            self.tap(15)
            self.midi(0x9E, 26, 127)
            self.midi(0x9E, 30, 127)
            with patch.object(self.k2._input, "close", side_effect=OSError("unplugged")):
                with self.assertRaisesRegex(OSError, "unplugged"):
                    self.k2.close_input()
            self.clock.return_value = 0.6
            self.k2.poll(0.0)
            self.tap(15)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "k2_nudge_start", 1.0, **self.one),
            call(0, "beat_jump", 4, **self.one),
            call(0, "k2_nudge_end", generation=2, expected_bank_id="A"),
        ])

    def test_cue_tap_sets_on_release_and_hold_clears_once_without_led_output(self):
        commands = self.engine.enqueue_deck_command
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=0.0) as clock:
            self.midi(0x9E, 38, 127)
            clock.return_value = 0.25
            self.k2.poll(0.0)
            commands.assert_not_called()
            self.midi(0x9E, 38, 0)
            commands.assert_called_once_with(0, "cue_set", **self.one)
            commands.reset_mock()

            clock.return_value = 2.0
            self.midi(0x9E, 38, 127)
            clock.return_value = 2.59
            self.midi(0x9E, 38, 127)  # Duplicate note-on does not restart the hold.
            self.k2.poll(0.0)
            commands.assert_not_called()
            clock.return_value = 2.6
            self.k2.poll(0.0)
            commands.assert_called_once_with(0, "cue_clear", **self.one)
            clock.return_value = 3.0
            self.k2.poll(0.0)
            self.midi(0x8E, 38, 127)
            commands.assert_called_once_with(0, "cue_clear", **self.one)

            commands.reset_mock()
            self.midi(0x9E, 38, 127)
            clock.return_value = 3.7
            self.midi(0x8E, 38, 127)  # A release before the next poll still clears.
            commands.assert_called_once_with(0, "cue_clear", **self.one)

    def test_cue_hold_never_applies_to_a_new_focus_song_or_track(self):
        track = self.engine.tracks[0]
        for change in (
            lambda: (self.focus.select(1), self.focus.select(0)),
            lambda: setattr(track, "generation", 9),
            lambda: track.deck.update(track_id="next"),
            lambda: track.deck.update(loading=True, requested_track_id="next"),
            lambda: self.k2.clear_deck_holds(track_index=0),
            self.k2.close_input,
        ):
            with self.subTest(change=change), patch("vcpi.controllers.xone_k2.monotonic", return_value=0.0) as clock:
                track.generation = 2
                track.deck.update(track_id="original", loading=False, requested_track_id="original")
                self.midi(0x9E, 38, 127)
                change()
                clock.return_value = 1.0
                self.k2.poll(0.0)
                self.midi(0x8E, 38, 127)
                self.engine.enqueue_deck_command.assert_not_called()

    def test_n_cycles_phase_and_left_encoder_press_resets_only_when_unshifted(self):
        self.tap(41)
        self.midi(0x9E, 25, 127)
        self.midi(0x9E, 25, 127)  # One cycle per physical press.
        self.midi(0x9E, 25, 0)
        self.tap(25)
        self.tap(25)
        self.tap(13)
        self.tap(27)
        self.tap(13)
        self.focus.select(4)
        self.tap(25)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(1, "phase_cycle", **self.two),
            call(1, "phase_cycle", **self.two),
            call(1, "phase_cycle", **self.two),
            call(1, "phase_reset", generation=3),
        ])
        self.engine.enqueue_param_change.assert_not_called()

    def test_grid_hold_cycles_once_only_on_the_original_paused_song(self):
        deck = self.engine.tracks[0].deck
        commands = self.engine.enqueue_deck_command
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=0.0) as clock:
            deck.update(track_id="one", bpm=87, play=False)
            self.midi(0x9E, 25, 127)
            clock.return_value = 0.6
            self.k2.poll(0.0)
            clock.return_value = 1.0
            self.k2.poll(0.0)
            self.midi(0x8E, 25, 127)
            commands.assert_called_once_with(0, "grid_cycle", **self.one)

            for changes, changed_song in (({"play": True}, False), ({"bpm": 0}, False),
                                          ({"loading": True, "requested_track_id": "two"}, False),
                                          ({}, True)):
                with self.subTest(changes=changes, changed_song=changed_song):
                    commands.reset_mock()
                    deck.update(track_id="one", bpm=87, play=False, loading=False)
                    deck.update(changes)
                    clock.return_value = 2.0
                    self.midi(0x9E, 25, 127)
                    if changed_song:
                        deck["track_id"] = "two"
                    clock.return_value = 2.7
                    self.midi(0x8E, 25, 127)
                    commands.assert_not_called()

    def test_jog_accelerates_by_detent_rate_and_returns_to_fine_steps(self):
        for channel, value, elapsed in (
            (0xBE, 1, 0.0),
            (0xBD, 1, 0.070),  # Ignored message, but its time still counts.
            (0xBE, 1, 0.020),
            (0xBE, 1, 0.060),
            (0xBE, 1, 0.020),
            (0xBE, 127, 0.020),  # Reversal starts fine.
            (0xBE, 125, 0.090),  # Three steps in 90 ms is fast.
            (0xBE, 127, 0.200),  # After a pause, fine again.
        ):
            self.k2.on_midi(([channel, 20, value], elapsed))
        self.tap(41)
        self.k2.on_midi(([0xBE, 20, 127], 0.020))  # Don't carry speed to another deck.
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "jog", (steps, scale), generation=2)
            for steps, scale in ((1, 1), (1, 1), (1, 4), (1, 10), (-1, 1), (-3, 10), (-1, 1))
        ] + [call(1, "jog", (-1, 1), generation=3)])

    def test_pitch_toggle_preserves_headphones_and_restores_phase_when_turned_off(self):
        cue = self.k2._cue = Mock()
        self.tap(41)
        self.tap(31)
        self.cc(20, 127)
        self.tap(13)
        self.tap(27)  # Phones Shift still wins with Encoder Shift on.
        self.cc(20, 2)
        self.tap(13)
        self.tap(27)
        self.focus.select(4)  # No deck: do not fall back to another track.
        self.cc(20, 1)
        self.tap(13)
        self.focus.select(1)
        self.tap(31)
        self.cc(20, 1)
        self.tap(13)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(1, "pitch_adjust", -0.1, generation=3), call(1, "pitch_adjust", 0, generation=3),
            call(1, "jog", (1, 1), generation=3), call(1, "phase_reset", generation=3),
        ])
        cue.adjust.assert_called_once_with("level", 0.04)

    def test_queued_taps_shifts_and_pad_holds_use_hardware_intervals(self):
        self.engine.tracks[0].deck.update(play=False, bpm=120)
        events = iter([
            ([0x9E, 15, 127], 0), ([0x8E, 15, 0], 0.1),
            ([0x9E, 15, 127], 0.65), ([0x8E, 15, 0], 0.1),
            ([0x9E, 31, 127], 0.1), ([0x8E, 31, 0], 0.4),
            ([0x9E, 13, 127], 0.1), ([0x8E, 13, 0], 0.1),
            ([0x9E, 38, 127], 0.1), ([0xBD, 20, 1], 0.4), ([0x8E, 38, 0], 0.3),
            ([0x9E, 25, 127], 0.1), ([0x8E, 25, 0], 0.7), None,
        ])
        drained = Event()

        def read():
            try:
                return next(events)
            except StopIteration:
                drained.set()

        endpoint = Mock(get_message=read, get_port_count=lambda: 1, get_port_name=lambda _: "K2")
        endpoint.open_port = lambda _: setattr(self.clock, "return_value", 5)
        self.addCleanup(self.k2.close_input)
        with (patch("vcpi.controllers.xone_k2.monotonic", self.clock),
              patch("vcpi.midi.monotonic", self.clock), patch("vcpi.midi.HAS_RTMIDI", True),
              patch("vcpi.midi.rtmidi", SimpleNamespace(MidiIn=lambda: endpoint))):
            self.k2.open_input("K2")
            self.assertTrue(drained.wait(1))
        self.assertEqual(self.timeline.cached_snapshot.bpm, 80)
        self.assertEqual(self.timeline.cached_snapshot.beat, 10)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "phase_reset", generation=2),
            call(0, "cue_clear", **self.one),
            call(0, "grid_cycle", **self.one),
        ])

    def test_poll_does_not_clear_a_backdated_cue_press_before_its_queued_release(self):
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=3.0):
            self.k2.on_midi(([0x9E, 38, 127], 0), timestamp=1.0)
            self.k2.poll(0.0)
            self.k2.on_midi(([0x8E, 38, 0], 0.1), timestamp=1.1)
        self.engine.enqueue_deck_command.assert_called_once_with(
            0, "cue_set", **self.one)

    def test_temporary_shifts_do_not_latch_or_reinterpret_rotary_release(self):
        cue = self.k2._cue = Mock()
        with patch("vcpi.controllers.xone_k2.monotonic", return_value=0.0) as clock:
            self.midi(0x9E, 31, 127)
            self.cc(20, 1)
            self.midi(0x8E, 31, 127)
            self.cc(20, 1)

            self.midi(0x9E, 27, 127)
            self.midi(0x9E, 31, 127)  # Cannot arm L under Phones Shift.
            self.cc(20, 1)
            self.midi(0x9E, 13, 127)
            self.midi(0x8E, 27, 127)
            self.midi(0x8E, 31, 127)
            self.midi(0x8E, 13, 127)  # No phase reset on release after leaving Phones Shift.

            self.midi(0x9E, 31, 127)
            clock.return_value = 0.4
            self.midi(0x8E, 31, 127)  # An unused long hold also leaves the shift off.
            self.tap(13)
        cue.adjust.assert_called_once_with("level", 0.02)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "pitch_adjust", 0.1, generation=2), call(0, "jog", (1, 1), generation=2),
            call(0, "phase_reset", generation=2),
        ])

    def test_accepted_navigation_flashes_the_matching_pad_once_or_twice(self):
        port = Mock(spec=MidiOutPort)
        port.name = "XONE:K2"
        self.k2._output = port
        self.focus.add_listener(self.k2.refresh_leds)
        self.k2.refresh_leds()
        self.k2.poll(0.5)

        with patch("vcpi.controllers.xone_k2.monotonic") as clock:
            for direction, note in ((-1, 29), (1, 30)):
                for bars in (1, 4):
                    with self.subTest(direction=direction, bars=bars):
                        clock.return_value = 10.0
                        port.send.reset_mock()
                        self.k2.flash_jump(0, 2, direction * bars * 4)
                        for now in (10.125, 10.25, 10.375, 10.5):
                            clock.return_value = now
                            self.k2.poll(0.5)
                        self.assertEqual(port.send.call_args_list,
                                         [call([0x9E, note, 127]), call([0x8E, note, 127])] * (1 if bars == 1 else 2))

            clock.return_value = 11.0
            self.k2.flash_jump(0, 2, 16)
            self.focus.select(1)
            self.assertIn(call([0x8E, 30, 127]), port.send.call_args_list)
            port.send.reset_mock()
            self.k2.flash_jump(0, 2, 16)  # Reply for the old focus.
            self.k2.flash_jump(1, 2, 16)  # Reply for a replaced generation.
            self.k2.poll(0.5)
            port.send.assert_not_called()

    def test_follow_playlist_and_cancel_staged_song_do_not_change_playback(self):
        deck = self.engine.tracks[0].deck
        deck.update(track_id="one", index=1, play=True, sync_filter=False, tracks=[
            {"id": song, "title": song, "path": f"/missing/{song}.wav"} for song in ("one", "two")
        ])
        host = cast(VcpiCore, SimpleNamespace(engine=self.engine, screen_pages=self.pages,
                                              track_focus=self.focus, midi=SimpleNamespace(xonek2=self.k2)))
        self.pages.select("decks")
        self.tap(14)
        self.assertEqual(self.pages.snapshot(), ("decks", "pinned"))
        self.pages.enable_follow()
        self.tap(14)
        self.assertEqual(self.pages.snapshot(), ("playlist", "follow"))
        self.pages.activity("decks")
        self.cc(21, 1)
        self.assertEqual(self.pages.snapshot(), ("playlist", "follow"))
        self.assertEqual([row.status for row in screen_state(host).rows], ["LOADED", "SELECT"])
        self.midi(0x9E, 31, 127)
        self.tap(14)  # Shifted push cancels rather than loading.
        self.midi(0x8E, 31, 127)
        self.assertEqual([row.status for row in screen_state(host).rows], ["LOADED", ""])
        self.tap(14)
        self.engine.enqueue_deck_command.assert_not_called()
        self.engine.enqueue_deck_selection.assert_not_called()
        self.assertEqual(self.focus.snapshot()[0], 0)

    def test_nudges_release_and_never_follow_focus_or_resume_after_pause(self):
        self.focus.add_listener(self.k2.refresh_leds)
        for track in self.engine.tracks[:2]:
            track.deck["play"] = True
        self.midi(0x9E, 24, 127)
        self.midi(0x9E, 26, 127)  # Opposing held nudges cancel.
        self.midi(0x9E, 26, 127)  # Duplicate note-on shouldn't retrigger a nudge.
        self.midi(0x9E, 24, 0)    # Note-on with zero velocity is a release.
        self.tap(41)               # Stops the other held nudge on deck 1.
        self.midi(0x9E, 24, 127)  # Fresh nudge on deck 2.
        self.tap(36)               # Stop the nudge before sending Pause.
        self.tap(36)               # A pad still held must not reactivate it.
        self.midi(0x8E, 24, 127)
        self.midi(0x8E, 26, 127)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "k2_nudge_start", -1.0, **self.one),
            call(0, "k2_nudge_start", 0.0, **self.one),
            call(0, "k2_nudge", 1.0, **self.one),
            call(0, "k2_nudge_end", generation=2, expected_bank_id="A"),
            call(1, "k2_nudge_start", -1.0, **self.two),
            call(1, "k2_nudge_end", generation=3, expected_bank_id="B"),
            call(1, "play_toggle", generation=3), call(1, "play_toggle", generation=3),
        ])

    def test_pending_song_switch_releases_nudge_even_if_the_switch_fails(self):
        deck = self.engine.tracks[0].deck
        deck["play"] = True
        self.midi(0x9E, 26, 127)
        deck.update(loading=True, requested_track_id="next")
        self.k2.poll(0.0)
        deck["loading"] = False  # Still playing the original song.
        self.k2.poll(0.0)
        self.midi(0x8E, 26, 127)
        self.assertEqual(self.engine.enqueue_deck_command.call_args_list, [
            call(0, "k2_nudge_start", 1.0, **self.one),
            call(0, "k2_nudge_end", generation=2, expected_bank_id="A"),
        ])

    def test_browse_does_not_load_and_tracks_song_identity_through_reorder(self):
        deck = self.engine.tracks[0].deck
        deck.update(track_id="slow", play=True, index=2, song_bpms={"slow": 100, "fast": 140},
                    tracks=[{"id": song, "title": song, "path": f"/missing/{song}.wav"}
                            for song in ("unknown", "slow", "fast")])
        host = cast(VcpiCore, SimpleNamespace(engine=self.engine, screen_pages=self.pages,
                                              track_focus=self.focus, midi=SimpleNamespace(xonek2=self.k2)))
        self.pages.enable_follow()
        self.cc(21, 1)
        self.engine.enqueue_deck_selection.assert_not_called()
        state = screen_state(host)
        assert isinstance(state, PlaylistState)
        self.assertEqual([(row.slot, row.status) for row in state.rows], [(2, "LOADED"), (3, "SELECT")])
        self.tap(41)
        self.tap(40)
        self.tap(14)  # Returning to the deck doesn't restore an old staged load.
        self.engine.enqueue_deck_selection.assert_not_called()

        self.cc(21, 1)
        deck["tracks"].reverse()
        self.tap(14)
        self.engine.enqueue_deck_selection.assert_called_once_with(0, 1, "fast", generation=2)

    def test_immediate_turns_advance_and_cancel_unacknowledged_song_loads(self):
        track = self.engine.tracks[0]
        track.deck.update(sync_filter=False, tracks=[{"id": s} for s in ("one", "two", "three")])
        select = self.engine.enqueue_deck_selection
        select.side_effect = [SimpleNamespace(applied=None) for _ in range(3)]
        for delta, song in ((1, "two"), (1, "three"), (126, "one")):
            self.cc(21, delta)
            self.assertEqual(self.k2.browsed_song_id(0, track), song)
            self.tap(14)
            self.assertIsNone(self.k2.browsed_song_id(0, track))
        self.assertEqual(select.call_args_list, [
            call(0, 2, "two", generation=2), call(0, 3, "three", generation=2),
            call(0, 1, "one", generation=2)])

    def test_rejected_song_request_rebases_browsing_on_the_loaded_song(self):
        track = self.engine.tracks[0]
        track.deck.update(sync_filter=False, tracks=[{"id": s} for s in ("one", "two", "three")])
        receipt = SimpleNamespace(applied=None)
        self.engine.enqueue_deck_selection.return_value = receipt
        self.cc(21, 1)
        self.tap(14)
        receipt.applied = False
        self.cc(21, 1)
        self.assertEqual(self.k2.browsed_song_id(0, track), "two")

    def test_browse_keeps_rows_in_place_until_crossing_a_page_edge(self):
        songs = range(1, 10)
        self.engine.tracks[0].deck.update(
            track_id="1", index=1,
            song_bpms={str(i): 100 + i for i in songs},
            tracks=[{"id": str(i), "title": f"Song {i}", "path": f"/missing/{i}.wav"} for i in songs],
        )
        host = cast(VcpiCore, SimpleNamespace(engine=self.engine, screen_pages=self.pages,
                                              track_focus=self.focus, midi=SimpleNamespace(xonek2=self.k2)))
        self.pages.enable_follow()
        self.pages.activity("playlist", 0)
        ui = Dashboard((480, 320))
        previous = screen_state(host)
        list(ui.updates(previous, now=0))
        last_slot = 1
        for direction, selections in ((1, [*range(2, 10), 9]), (127, [*range(8, 0, -1), 1])):
            for slot in selections:
                with self.subTest(direction=direction, slot=slot):
                    self.cc(21, direction)
                    state = screen_state(host)
                    assert isinstance(state, PlaylistState)
                    self.assertEqual([row.slot for row in state.rows],
                                     list(range(1, 8)) if slot <= 7 else [8, 9])
                    expected_status = {slot: "SELECT"}
                    if slot <= 7:
                        expected_status[1] = "SELECT / LOADED!" if slot == 1 else "LOADED"
                    self.assertEqual({row.slot: row.status for row in state.rows if row.status},
                                     expected_status)
                    updates = list(ui.updates(state, previous, now=0))
                    if (last_slot <= 7) == (slot <= 7):
                        self.assertLessEqual(len(updates), 2)
                    previous, last_slot = state, slot
        self.engine.enqueue_deck_selection.assert_not_called()

    def test_phones_shift_blocks_song_load_without_discarding_the_staged_song(self):
        track = self.engine.tracks[0]
        track.deck.update(track_id="one", sync_filter=False, tracks=[
            {"id": song, "title": song} for song in ("one", "two", "three")
        ])
        self.cc(21, 1)  # Stage two.
        self.pages.enable_follow()
        self.pages.activity("decks")
        self.midi(0x9E, 27, 127)
        self.midi(0x9E, 27, 127)  # Duplicate note-on does not toggle again.
        self.midi(0x9E, 27, 0)  # Releasing leaves the mode on.
        self.cc(21, 1)  # Does not browse to three, even without a cue device.
        self.tap(14)
        self.assertEqual(self.pages.snapshot(), ("overview", "follow"))
        self.engine.enqueue_deck_selection.assert_not_called()
        self.tap(27)  # Return to deck controls.
        self.tap(14)
        self.engine.enqueue_deck_selection.assert_called_once_with(0, 2, "two", generation=track.generation)

    def test_l_and_right_encoder_change_tempo_without_loading_or_browsing(self):
        track = self.engine.tracks[0]
        track.deck.update(track_id="one", sync_filter=False, tracks=[
            {"id": song, "title": song} for song in ("one", "two", "three")
        ])
        self.cc(21, 1)  # Stage two.
        self.pages.enable_follow()
        self.pages.activity("decks")
        self.tap(31)
        self.cc(21, 0)
        self.assertEqual(self.pages.page, "decks")
        self.cc(21, 3)
        self.cc(21, 127)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120.2)
        self.assertEqual(self.pages.snapshot(), ("overview", "follow"))
        self.engine.enqueue_deck_selection.assert_not_called()
        self.engine.enqueue_deck_command.assert_not_called()
        self.tap(31)
        self.tap(14)
        self.engine.enqueue_deck_selection.assert_called_once_with(0, 2, "two", generation=track.generation)

        self.focus.select(4)  # Global tempo still works without a focused deck.
        self.pages.select("decks")
        self.tap(31)
        self.cc(21, 1)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120.3)
        self.assertEqual(self.pages.snapshot(), ("decks", "pinned"))
        cue = self.k2._cue = Mock()
        self.tap(27)
        self.cc(21, 2)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120.3)
        cue.adjust.assert_called_once_with("mix", 0.1)
        self.tap(27)
        self.cc(21, 1)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120.4)

    def test_exit_setup_taps_shared_tempo_without_a_deck_or_led_output(self):
        self.focus.select(4)
        self.tap(31)
        self.tap(27)  # Neither shift changes the tempo pad.
        self.pages.enable_follow()
        self.pages.activity("mixer")

        self.midi(0x9E, 15, 127)
        self.clock.return_value = 0.25
        self.midi(0x9E, 15, 127)  # Held buttons do not register another tap.
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120)
        self.assertEqual(self.pages.page, "mixer")
        self.midi(0x9E, 15, 0)
        self.clock.return_value = 0.6
        self.tap(15)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 100)
        self.assertAlmostEqual(self.timeline.cached_snapshot.beat, 1.2)
        self.assertEqual(self.pages.page, "overview")
        self.clock.return_value = 0.925
        self.tap(33)  # F is now unused.
        self.assertEqual(self.timeline.cached_snapshot.bpm, 100)

        with patch.object(self.k2._input, "open_input_port"):
            self.k2.open_input(0)
        self.clock.return_value = 1.2
        self.tap(15)  # Reopened controls start a new tap sequence.
        self.assertEqual(self.timeline.cached_snapshot.bpm, 100)
        self.clock.return_value = 1.95
        self.tap(15)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 80)
        self.engine.enqueue_deck_command.assert_not_called()

    def test_shifted_headphone_rotaries_follow_overview_without_unpinning(self):
        cue = self.k2._cue = Mock()
        self.tap(27)
        self.pages.select("mixer")
        self.cc(20, 1)
        self.assertEqual(self.pages.snapshot(), ("mixer", "pinned"))
        self.pages.enable_follow()
        self.cc(20, 0)
        self.assertEqual(self.pages.snapshot(), ("mixer", "follow"))
        self.cc(20, 127)
        self.assertEqual(self.pages.snapshot(), ("overview", "follow"))
        self.pages.activity("decks")
        self.cc(21, 1)
        self.assertEqual(self.pages.snapshot(), ("overview", "follow"))
        self.assertEqual(cue.adjust.call_args_list, [call("level", 0.02), call("level", -0.02), call("mix", 0.05)])

    def test_red_feedback_reflects_applied_state_and_shared_focus(self):
        messages = []
        port = Mock(spec=MidiOutPort, name="K2 port")
        port.name = "XONE:K2"
        port.send.side_effect = messages.append
        self.k2._output = port
        self.focus.add_listener(self.k2.refresh_leds)
        self.k2.refresh_leds()
        self.assertIn([0x9E, 40, 127], messages)
        self.assertIn([0x8E, 41, 127], messages)
        messages.clear()
        self.focus.select(1)
        self.assertEqual(messages, [[0x8E, 40, 127], [0x9E, 41, 127]])
        messages.clear()
        self.engine.tracks[0].deck["loop_state"] = "armed"
        self.engine.tracks[1].deck.update(play=True, sync=True)
        self.k2.refresh_leds([0, 1])
        self.assertEqual(messages, [[0x9E, 52, 127], [0x9E, 36, 127], [0x9E, 39, 127]])
        messages.clear()
        self.focus.select(4)
        self.assertEqual(messages, [[0x8E, 41, 127], [0x8E, 36, 127], [0x8E, 39, 127]])
        messages.clear()
        self.tap(27)
        self.assertEqual(messages, [[0x9E, 27, 127]])
        messages.clear()
        self.tap(27)
        self.assertEqual(messages, [[0x8E, 27, 127]])
        messages.clear()
        self.tap(27)
        self.midi(0x9E, 31, 127)
        self.midi(0x9E, 31, 127)  # Duplicate note-on must not bypass Phones Shift.
        self.midi(0x8E, 31, 127)
        self.assertEqual(messages, [[0x9E, 27, 127]])
        messages.clear()
        with patch.object(self.k2._input, "open_input_port"):
            self.k2.open_input(0)
        self.assertEqual(messages, [[0x8E, 27, 127]])
        self.cc(21, 1)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120)
        messages.clear()
        self.k2.close_output()
        self.assertEqual(messages, [[0x8E, 52, 127]])

    def test_play_led_flashes_at_playback_bpm_then_twice_as_fast(self):
        messages = []
        port = Mock(spec=MidiOutPort)
        port.name = "XONE:K2"
        port.send.side_effect = lambda msg: messages.append(msg[0]) if msg[1] == 36 else None
        self.k2._output = port
        deck = self.engine.tracks[0].deck
        deck.update(play=True, duration=100, bpm=100, playback_speed=1.2)

        with patch("vcpi.controllers.xone_k2.monotonic") as clock:
            for now, changes, expected in (
                (10, {"position": 79.99}, [0x9E]),
                (11, {"position": 80}, [0x8E]),
                (11.24, {}, []),
                (11.25, {}, [0x9E]),
                (11.5, {"position": 89.99}, [0x8E]),
                (11.625, {}, []),
                (11.75, {}, [0x9E]),
                (12, {}, [0x8E]),
                (12, {"position": 90}, []),
                (12.125, {}, [0x9E]),
                (12.25, {}, [0x8E]),
                (12.26, {"position": 10}, [0x9E]),
                (13, {"position": 95}, [0x8E]),
                (13.125, {}, [0x9E]),
                (13.13, {"play": False}, [0x8E]),
                (13.5, {}, []),
                (14, {"play": True, "position": 80, "bpm": 0}, []),
                (14.25, {}, [0x9E]),
                (14.5, {"duration": 0}, []),
                (14.75, {}, []),
            ):
                with self.subTest(now=now, changes=changes):
                    messages.clear()
                    clock.return_value = now
                    deck.update(changes)
                    self.k2.poll(0.5)
                    self.assertEqual(messages, expected)

    def test_clip_warnings_flash_for_unselected_strip_and_master_without_cue(self):
        port = Mock(spec=MidiOutPort)
        port.name = "XONE:K2"
        self.k2._output = port
        peaks = [0.0, 0.0]
        self.engine.track_peak = peaks.__getitem__
        self.k2.refresh_leds()
        self.k2.poll(0.5)

        with patch("vcpi.controllers.xone_k2.monotonic") as clock:
            for now, clock_beat, levels, master, expected in (
                (1, 0.5, (0.99, 0.99), 0.99, []),
                (2, 0.0, (1.0, 1.1), 0.99, [[0x9E, 15, 127], [0x8E, 40, 127], [0x9E, 41, 127]]),
                (3, 0.25, (1.0, 1.1), 1.0, [[0x9E, 40, 127], [0x9E, 42, 127], [0x9E, 43, 127]]),
                (3.125, 0.25, (1.0, 1.1), 1.0, [[0x8E, note, 127] for note in range(40, 44)]),
                (3.25, 0.5, (1.0, 1.1), 1.0, [[0x8E, 15, 127], *([0x9E, note, 127] for note in range(40, 44))]),
                (3.375, 0.6, (0.3, 0.3), 0.3, [[0x8E, note, 127] for note in range(41, 44)]),
            ):
                with self.subTest(now=now):
                    port.send.reset_mock()
                    clock.return_value = now
                    peaks[:] = levels
                    self.engine.master_peak = master
                    self.k2.poll(clock_beat)
                    self.assertEqual(port.send.call_args_list, [call(message) for message in expected])
