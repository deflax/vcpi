"""Deterministic source arbitration, phase and transport regressions."""
import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from vcpi.link import LinkSync
from vcpi.timeline import MusicalTimeline


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class PeerLink:
    def __init__(self, clock):
        self.clock = clock
        self.bpm = 120.0
        self.enabled = False
        self.num_peers = 0
        self.playing = True
        self.origin = 0.0
        self.publications = []

    def timeline(self):
        return self.bpm, self.origin + self.clock() * self.bpm / 60, self.clock()

    def publish(self, bpm, beat, running, *, phase=False, transport=False):
        if not self.enabled:
            return
        self.publications.append((bpm, beat, running, phase, transport))
        self.bpm = bpm
        if phase:
            self.origin = beat - self.clock() * bpm / 60
        if transport:
            self.playing = running


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.link = PeerLink(self.clock)
        self.timeline = MusicalTimeline(self.link, clock=self.clock)

    def pulse(self, count=1, bpm=120):
        for _ in range(count):
            self.clock.now += 60 / bpm / 24
            self.timeline.midi_message([0xF8], self.clock.now)

    def test_explicit_clock_and_transport_actions_report_activity(self):
        activity = self.timeline.on_clock_activity = Mock()
        for action in (lambda: setattr(self.timeline, "bpm", 100),
                       lambda: self.timeline.select_source("auto"),
                       self.timeline.start, self.timeline.stop, self.timeline.resume,
                       self.timeline.align):
            action()
            activity.assert_called_once_with()
            activity.reset_mock()
        for message in ([0xFA], [0xFC], [0xFB], [0xF2, 8, 0]):
            self.timeline.midi_message(message)
            activity.assert_called_once_with()
            activity.reset_mock()
        self.timeline.select_source("internal")
        activity.reset_mock()
        for message in ([0xFA], [0xFC], [0xFB], [0xF2, 8, 0]):
            self.timeline.midi_message(message)
        activity.assert_not_called()

    def test_link_activity_distinguishes_peer_actions_from_phase_updates(self):
        activity = self.timeline.on_clock_activity = Mock()
        self.link.enabled = True
        self.link.num_peers = 1
        self.timeline.snapshot()
        activity.assert_not_called()  # Pending, not authoritative yet.
        self.clock.now = 2
        self.timeline.snapshot()
        activity.assert_called_once_with()
        activity.reset_mock()
        self.link.origin += 8
        for _ in range(10):
            self.clock.now += 0.25
            self.timeline.clock_timeline()
        activity.assert_not_called()
        for field, value in (("bpm", 120.5), ("playing", False), ("playing", True), ("num_peers", 0)):
            setattr(self.link, field, value)
            self.timeline.snapshot()
            self.timeline.snapshot()
            activity.assert_called_once_with()
            activity.reset_mock()

    def test_beatstep_activity_uses_cumulative_tempo_change_not_tick_jitter(self):
        activity = self.timeline.on_clock_activity = Mock()
        self.pulse(150)
        activity.assert_called_once_with()  # Authority acquired.
        activity.reset_mock()
        for tick in range(150):
            self.pulse(bpm=120.5 if tick % 2 else 119.5)
            self.timeline.clock_timeline()
        activity.assert_not_called()
        self.pulse(240, bpm=123)
        activity.assert_called_once_with()  # Filtered tempo crossed the 2 BPM threshold.
        activity.reset_mock()
        self.pulse(100, bpm=123)
        activity.assert_not_called()

    def test_tempo_changes_preserve_beat_and_sample_time(self):
        self.clock.now = 2
        self.assertEqual(self.timeline.timeline(), (120, 4, 2))
        self.timeline.bpm = 90
        self.assertEqual(self.timeline.timeline(), (90, 4, 2))
        self.clock.now = 4
        self.assertEqual(self.timeline.timeline(), (90, 7, 4))

    def test_relative_tempo_keeps_position_and_clamps_at_positive_bpm(self):
        self.clock.now = 2
        _, phase, _ = self.timeline.clock_timeline()
        self.timeline.adjust_bpm(-0.2)
        self.assertEqual(self.timeline.clock_timeline(), (119.8, phase, 2))
        self.timeline.bpm = 0.15
        self.timeline.adjust_bpm(-6.4)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 0.1)

    def test_relative_tempo_changes_current_link_bpm_without_changing_authority(self):
        self.link.enabled = True
        self.timeline.stop()
        self.timeline.select_source("link")
        self.link.bpm = 133.3  # Peer changed since the last cached sample.
        self.timeline.adjust_bpm(0.2)
        self.assertEqual(self.link.bpm, 133.5)
        self.assertEqual(self.timeline.cached_snapshot.active_source, "link")
        self.assertFalse(self.timeline.cached_snapshot.running)

    def test_relative_tempo_does_not_override_beatstep(self):
        activity = self.timeline.on_clock_activity = Mock()
        self.timeline.select_source("beatstep")
        activity.reset_mock()
        self.timeline.adjust_bpm(5)
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120)
        activity.assert_not_called()
        self.timeline.select_source("auto")
        self.pulse(150, bpm=126)
        before = self.timeline.snapshot()
        self.assertEqual(before.active_source, "beatstep")
        activity.reset_mock()
        self.timeline.adjust_bpm(-5)
        self.assertAlmostEqual(self.timeline.cached_snapshot.bpm, before.bpm)
        activity.assert_not_called()

    def test_tap_tempo_averages_recent_beats_and_resets_after_a_pause(self):
        self.timeline.select_source("internal")
        self.timeline.stop()
        self.link.enabled = True
        self.link.num_peers = 1
        self.link.bpm = 135
        for now, expected in ((0, 120), (0.6, 100), (0.65, 100), (1.1, 109.1),
                              (1.6, 112.5), (2.1, 114.3), (2.6, 120), (5, 120), (5.75, 80)):
            with self.subTest(now=now):
                self.clock.now = now
                _, phase, _ = self.timeline.clock_timeline()
                self.timeline.tap_tempo()
                self.assertEqual(self.timeline.clock_timeline(), (expected, phase, now))
                self.assertFalse(self.timeline.cached_snapshot.running)
                self.assertEqual(self.timeline.cached_snapshot.beat, 0)
                self.assertEqual(self.link.bpm, 135)

    def test_tap_tempo_ignores_external_sources_and_forgets_taps_on_handover(self):
        self.timeline.stop()
        self.timeline.tap_tempo()
        self.link.enabled = True
        self.link.num_peers = 1
        for now in (0.25, 0.85):
            self.clock.now = now
            self.timeline.tap_tempo()
            self.assertEqual(self.timeline.cached_snapshot.active_source, "link")
            self.assertEqual(self.link.bpm, 120)

        self.link.enabled = False
        self.clock.now = 1.1
        self.timeline.tap_tempo()
        self.assertEqual(self.timeline.cached_snapshot.bpm, 120)
        self.clock.now = 1.7
        self.timeline.tap_tempo()
        self.assertEqual(self.timeline.cached_snapshot.bpm, 100)

        for source in ("link", "beatstep"):
            self.timeline.select_source(source)
            for _ in range(2):
                self.clock.now += 0.6
                self.timeline.tap_tempo()
            self.assertEqual(self.timeline.cached_snapshot.active_source, "internal")
            self.assertEqual(self.timeline.cached_snapshot.bpm, 100)

        self.timeline.select_source("auto")
        self.pulse(25)
        self.assertEqual(self.timeline.cached_snapshot.active_source, "beatstep")
        self.timeline.tap_tempo()
        self.pulse(36)
        self.timeline.tap_tempo()
        self.assertAlmostEqual(self.timeline.cached_snapshot.bpm, 120)

    def test_stop_freezes_continue_preserves_start_rewinds(self):
        self.clock.now = 1.25
        self.timeline.stop()
        revision = self.timeline.revision
        self.clock.now = 10
        self.assertEqual(self.timeline.timeline()[1], 2.5)
        self.timeline.resume()
        self.assertEqual(self.timeline.revision, revision)
        self.clock.now = 10.25
        self.assertEqual(self.timeline.timeline()[1], 3)
        self.timeline.start()
        self.assertEqual(self.timeline.timeline()[1], 0)
        self.assertTrue(self.timeline.running)
        self.assertGreater(self.timeline.revision, revision)

    def test_stop_edges_survive_continue_and_authority_changes(self):
        initial = self.timeline.snapshot()
        self.timeline.stop()
        self.timeline.stop()
        self.timeline.resume()
        self.assertEqual(self.timeline.snapshot().stop_revision, initial.stop_revision + 1)
        self.timeline.midi_message([0xFC])
        self.timeline.midi_message([0xFB])
        self.assertEqual(self.timeline.snapshot().stop_revision, initial.stop_revision + 2)

        self.link.enabled = True
        self.timeline.select_source("link")
        self.clock.now = 2
        self.assertEqual(self.timeline.active_source, "link")
        self.timeline.midi_message([0xFC])  # Not authoritative.
        self.assertEqual(self.timeline.snapshot().stop_revision, initial.stop_revision + 2)
        self.link.playing = False
        self.assertFalse(self.timeline.running)
        self.link.playing = True
        resumed = self.timeline.snapshot()
        self.assertTrue(resumed.running)
        self.assertEqual(resumed.stop_revision, initial.stop_revision + 3)
        self.assertEqual(resumed.reset_revision, initial.reset_revision)
        self.assertAlmostEqual(resumed.beat, 4)

    def test_deck_clock_continues_through_stop_tempo_change_and_continue(self):
        self.clock.now = 1
        self.timeline.stop()
        self.clock.now = 2
        self.assertEqual(self.timeline.timeline(), (120, 2, 2))
        self.assertEqual(self.timeline.clock_timeline(), (120, 4, 2))
        self.timeline.bpm = 60
        self.clock.now = 3
        self.assertEqual(self.timeline.clock_timeline(), (60, 5, 3))
        self.timeline.resume()
        self.assertEqual(self.timeline.clock_timeline(), (60, 5, 3))
        self.clock.now = 4
        self.assertEqual(self.timeline.timeline(), (60, 3, 4))
        self.assertEqual(self.timeline.clock_timeline(), (60, 6, 4))
        self.timeline.align()
        self.assertEqual(self.timeline.clock_timeline(), (60, 0, 4))

    def test_deck_clock_survives_link_transport_stop_and_continue(self):
        self.link.enabled = True
        self.link.num_peers = 1
        self.timeline.snapshot()
        self.clock.now = 2
        self.timeline.snapshot()
        self.link.playing = False
        self.timeline.snapshot()
        self.clock.now = 5
        self.assertEqual(self.timeline.clock_timeline()[1], 10)
        self.link.playing = True
        self.assertEqual(self.timeline.clock_timeline()[1], 10)
        self.clock.now = 6
        self.assertEqual(self.timeline.clock_timeline()[1], 12)
        self.assertEqual(self.timeline.timeline()[1], 6)

    def test_link_acquisition_reanchors_deck_after_stop_with_or_without_continue(self):
        for running in (False, True):
            with self.subTest(running=running):
                clock = Clock()
                link = PeerLink(clock)
                timeline = MusicalTimeline(link, clock=clock)
                clock.now = 1
                timeline.stop()
                clock.now = 1.5
                if running:
                    timeline.resume()
                link.enabled = True
                link.num_peers = 1
                link.bpm = 90
                link.origin = 12
                timeline.select_source("link")
                clock.now = 2.5  # Running acquisition reaches local beat four.
                sample = timeline.snapshot()
                self.assertEqual(sample.active_source, "link")
                self.assertEqual(sample.running, running)
                self.assertEqual(sample.beat, 15.75 if running else 2)
                self.assertEqual(timeline.clock_timeline(), (90, 15.75, 2.5))

                # Change peer tempo without moving its phase.
                link.bpm = 60
                link.origin = 15.75 - clock.now
                self.assertEqual(timeline.clock_timeline(), (60, 15.75, 2.5))
                clock.now = 3.5
                self.assertEqual(timeline.clock_timeline(), (60, 16.75, 3.5))
                self.assertEqual(timeline.snapshot().beat, 16.75 if running else 2)
                if not running:
                    timeline.resume()
                    self.assertEqual(timeline.clock_timeline(), (60, 16.75, 3.5))
                clock.now = 4.5
                self.assertEqual(timeline.clock_timeline(), (60, 17.75, 4.5))
                self.assertEqual(timeline.snapshot().beat, 17.75 if running else 3)

    def test_midi_acquisition_reanchors_deck_after_stop_with_or_without_continue(self):
        for running in (False, True):
            with self.subTest(running=running):
                clock = Clock()
                link = PeerLink(clock)
                timeline = MusicalTimeline(link, clock=clock)
                timeline.select_source("internal")
                clock.now = 1
                timeline.stop()
                clock.now = 1.5
                if running:
                    timeline.resume()
                # Learn an independent external position and tempo without
                # applying its transport commands to the internal transport.
                timeline.midi_message([0xF2, 48, 0])  # Beat twelve.
                timeline.midi_message([0xFB])
                for _ in range(24):
                    clock.now += 60 / 90 / 24
                    timeline.midi_message([0xF8])
                timeline.select_source("beatstep")
                for _ in range(24):
                    clock.now += 60 / 90 / 24
                    timeline.midi_message([0xF8])
                expected = 12 + 47 / 24
                sample = timeline.snapshot()
                self.assertEqual(sample.active_source, "beatstep")
                self.assertEqual(sample.running, running)
                self.assertAlmostEqual(sample.bpm, 90)
                self.assertAlmostEqual(sample.beat, expected if running else 2)
                self.assertAlmostEqual(timeline.clock_timeline()[1], expected)

                # Publishing to Link uses the acquired deck phase even while
                # the sequencer remains stopped at its original position.
                link.enabled = True
                timeline.snapshot()
                self.assertAlmostEqual(link.publications[-1][1], expected)
                self.assertEqual(link.publications[-1][2], running)
                for _ in range(12):
                    clock.now += 60 / 90 / 24
                    timeline.midi_message([0xF8])
                self.assertAlmostEqual(timeline.clock_timeline()[1], expected + 0.5)
                self.assertAlmostEqual(timeline.snapshot().beat,
                                       expected + 0.5 if running else 2)

    def test_auto_acquires_stable_clock_at_bar_without_inventing_downbeat(self):
        self.pulse(16)
        self.assertEqual(self.timeline.active_source, "internal")
        self.assertIn("acquiring beatstep", self.timeline.status)
        self.pulse(82)
        self.assertEqual(self.timeline.active_source, "beatstep")
        self.assertFalse(self.timeline.position_confirmed)
        self.assertTrue(self.timeline.running)
        self.timeline.align()
        self.assertEqual(self.timeline.timeline()[1], 0)
        self.assertTrue(self.timeline.position_confirmed)

    def test_delayed_first_tick_keeps_a_running_manual_downbeat(self):
        for action in ("start", "align"):
            with self.subTest(action=action):
                clock = Clock()
                timeline = MusicalTimeline(PeerLink(clock), clock=clock)
                clock.now = 1.5
                getattr(timeline, action)()
                anchor = timeline.snapshot()
                clock.now += 3.25
                for _ in range(100):
                    clock.now += 1 / 48
                    timeline.midi_message([0xF8])
                sample = timeline.snapshot()
                self.assertEqual(sample.active_source, "beatstep")
                self.assertTrue(sample.position_confirmed)
                self.assertEqual(sample.revision, anchor.revision)
                self.assertAlmostEqual(sample.beat, (clock.now - anchor.time) * 2)
                self.assertAlmostEqual(timeline.clock_timeline()[1], sample.beat)

    def test_explicit_midi_position_overrides_manual_downbeat_at_first_tick(self):
        for message, beat in (([0xFA], 0), ([0xF2, 48, 0], 12)):
            with self.subTest(message=message):
                self.timeline.align()
                self.clock.now += 1
                self.timeline.midi_message(message)
                self.clock.now += 1
                self.pulse(100)
                sample = self.timeline.snapshot()
                self.assertEqual(sample.active_source, "beatstep")
                self.assertTrue(sample.position_confirmed)
                self.assertAlmostEqual(sample.beat, beat + 99 / 24)

    def test_pending_link_acquisition_rebases_on_transport_rewind(self):
        self.link.enabled = True
        self.link.num_peers = 1
        for action, delay in ((self.timeline.start, 2), (self.timeline.align, 2),
                              (lambda: self.timeline.midi_message([0xFA]), 2),
                              (lambda: self.timeline.midi_message([0xF2, 8, 0]), 1)):
            with self.subTest(action=action):
                self.timeline.select_source("internal")
                self.clock.now += 50.25
                self.timeline.select_source("auto")
                self.assertIn("acquiring link", self.timeline.status)
                action()
                self.assertEqual(self.timeline.cached_snapshot.active_source, "internal")
                self.clock.now += delay  # First sample after rewind is the new bar.
                self.assertEqual(self.timeline.active_source, "link")

    def test_forward_song_position_defers_beatstep_until_new_bar(self):
        self.pulse(16)
        self.assertIn("acquiring beatstep", self.timeline.status)
        self.timeline.midi_message([0xF2, 42, 0])  # Beat 10.5, beyond the old boundary.
        self.pulse(35)
        self.assertEqual(self.timeline.active_source, "internal")
        self.pulse(2)
        self.assertEqual(self.timeline.active_source, "beatstep")

    def test_deck_clock_rejects_beatstep_tick_jitter(self):
        bpm = 137.25
        self.timeline.midi_message([0xFA])
        self.pulse(145, bpm=bpm)
        self.assertEqual(self.timeline.active_source, "beatstep")
        _, beat, start = self.timeline.clock_timeline()
        rates, phase_errors = [], []
        for tick in range(1, 193):
            ideal = start + tick * 60 / (24 * bpm)
            jitter = 0.0018 * math.sin(tick * math.tau / 7) + 0.0012 * math.sin(tick * math.tau / 33)
            self.clock.now = ideal + jitter
            self.timeline.midi_message([0xF8])
            rate, phase, now = self.timeline.clock_timeline()
            rates.append(rate)
            phase_errors.append(phase - (beat + (now - start) * bpm / 60))
        self.assertLess(max(rates) - min(rates), 0.35)
        self.assertLess(max(map(abs, phase_errors)), 0.003)

    def test_deck_clock_tracks_a_sustained_tempo_step_without_rewinding(self):
        self.timeline.midi_message([0xFA])
        self.pulse(120)
        self.assertEqual(self.timeline.active_source, "beatstep")
        _, start, _ = self.timeline.clock_timeline()
        previous = start
        for _ in range(110):
            self.pulse(bpm=144)
            bpm, phase, _ = self.timeline.clock_timeline()
            self.assertGreater(phase, previous)
            previous = phase
        self.assertAlmostEqual(bpm, 144, delta=0.5)
        self.assertAlmostEqual(phase, start + 110 / 24, delta=0.02)
        self.timeline.midi_message([0xFA])
        self.assertEqual(self.timeline.clock_timeline()[1], 0)

    def test_stopped_beatstep_transport_tracks_a_clock_tempo_change(self):
        self.timeline.midi_message([0xFA])
        self.pulse(120)
        self.assertEqual(self.timeline.active_source, "beatstep")
        # A previous Stop/Continue separates deck phase from transport position.
        self.timeline.midi_message([0xFC])
        self.pulse(24)
        self.timeline.midi_message([0xFB])
        self.pulse(24)
        self.timeline.midi_message([0xFC])
        frozen = self.timeline.snapshot().beat
        _, start, _ = self.timeline.clock_timeline()
        previous = start
        for _ in range(110):
            self.pulse(bpm=144)
            bpm, phase, _ = self.timeline.clock_timeline()
            self.assertGreaterEqual(phase, previous)
            previous = phase
        self.assertAlmostEqual(bpm, 144, delta=0.5)
        self.assertAlmostEqual(phase, start + 110 / 24, delta=0.02)
        self.assertEqual(self.timeline.snapshot().beat, frozen)

    def test_one_pulse_or_unstable_clock_cannot_steal_authority(self):
        self.pulse()
        self.clock.now += 2
        self.assertEqual(self.timeline.active_source, "internal")
        for index in range(32):
            self.clock.now += 0.01 if index % 2 else 0.04
            self.timeline.midi_message([0xF8])
        self.assertEqual(self.timeline.active_source, "internal")

    def test_inactive_midi_pulses_do_not_report_clock_holdover(self):
        for source, expected in (("internal", "internal"), ("link", "link"),
                                 ("auto", "internal"), ("beatstep", "waiting for clock")):
            with self.subTest(source=source):
                clock = Clock()
                link = PeerLink(clock)
                timeline = MusicalTimeline(link, clock=clock)
                if source == "link":
                    link.enabled = True
                    link.num_peers = 1
                timeline.select_source(source)
                timeline.midi_message([0xF8])
                clock.now += 3
                self.assertEqual(timeline.snapshot().status, expected)

    def test_clock_loss_and_disconnect_preserve_tempo_and_transport(self):
        self.pulse(100, bpm=100)
        # Acquisition waits for the original 120 BPM bar, then follows MIDI.
        before = self.timeline.snapshot()
        self.assertEqual(before.active_source, "beatstep")
        self.clock.now += 1
        lost = self.timeline.snapshot()
        self.assertEqual(lost.active_source, "internal")
        self.assertTrue(lost.running)
        self.assertAlmostEqual(lost.bpm, 100)
        self.assertAlmostEqual(lost.beat, before.beat + 100 / 60)
        self.assertIn("holdover", lost.status)
        self.timeline.disconnect_midi()
        self.assertEqual(self.timeline.snapshot().beat, lost.beat)

    def test_clock_gap_before_first_handover_reanchors_to_free_running_position(self):
        self.timeline.midi_message([0xFA])
        self.pulse(16)
        self.assertIn("acquiring beatstep", self.timeline.status)
        self.clock.now += 3
        self.timeline.midi_message([0xFB])  # Continue supplies no new position.
        self.pulse(100)
        sample = self.timeline.snapshot()
        self.assertEqual(sample.active_source, "beatstep")
        self.assertFalse(sample.position_confirmed)
        self.assertAlmostEqual(sample.beat, self.clock.now * 2)

    def test_stopped_clock_recovery_keeps_deck_phase_and_sequence_cursor_separate(self):
        self.timeline.midi_message([0xFA])
        self.pulse(120)
        self.timeline.midi_message([0xFC])
        frozen = self.timeline.snapshot().beat
        self.pulse(24)
        _, phase, start = self.timeline.clock_timeline()
        self.clock.now += 3.25
        self.assertEqual(self.timeline.active_source, "internal")
        for _ in range(24):
            self.pulse(bpm=144)
            if self.timeline.active_source == "beatstep":
                break
        self.assertEqual(self.timeline.active_source, "beatstep")
        expected = phase + 2 * (self.clock.now - start)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], expected)
        self.pulse(24, bpm=144)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], expected + 1)
        self.assertEqual(self.timeline.snapshot().beat, frozen)
        self.timeline.midi_message([0xFB])
        self.assertEqual(self.timeline.snapshot().beat, frozen)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], expected + 1)

    def test_continue_before_clock_recovery_keeps_deck_phase_and_resumes_cursor(self):
        self.timeline.midi_message([0xFA])
        self.pulse(120)
        self.timeline.midi_message([0xFC])
        frozen = self.timeline.snapshot()
        _, phase, start = self.timeline.clock_timeline()
        self.clock.now += 3.25
        self.pulse(5, bpm=90)  # Returning ticks, not yet stable.
        self.assertIn("holdover", self.timeline.status)
        self.timeline.midi_message([0xFB])
        self.assertAlmostEqual(self.timeline.snapshot().beat, frozen.beat)
        for ticks in range(1, 100):
            self.pulse(bpm=90)
            if self.timeline.active_source == "beatstep":
                break
        sample = self.timeline.snapshot()
        self.assertEqual(sample.active_source, "beatstep")
        self.assertEqual(sample.reset_revision, frozen.reset_revision)
        self.assertAlmostEqual(sample.beat, frozen.beat + (ticks - 1) / 24)
        expected = phase + 2 * (sample.time - start)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], expected)
        self.pulse(24, bpm=90)
        self.assertAlmostEqual(self.timeline.snapshot().beat, sample.beat + 1)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], expected + 1)

    def test_new_midi_position_after_continue_reanchors_recovered_phase(self):
        self.pulse(120)
        self.timeline.midi_message([0xFC])
        self.clock.now += 3.25
        self.timeline.midi_message([0xFB])
        self.pulse(5)
        self.assertIn("holdover", self.timeline.status)
        self.timeline.midi_message([0xF2, 4, 0])
        self.pulse(100)
        sample = self.timeline.snapshot()
        self.assertEqual(sample.active_source, "beatstep")
        self.assertAlmostEqual(sample.beat, 1 + 99 / 24)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], sample.beat)

    def test_clock_gap_preserves_stopped_cursor_on_continue(self):
        self.timeline.midi_message([0xFA])
        self.pulse(16)
        self.timeline.midi_message([0xFC])
        stopped = self.timeline.snapshot().beat
        self.clock.now += 3
        self.timeline.midi_message([0xFB])
        self.pulse(100)
        sample = self.timeline.snapshot()
        self.assertEqual(sample.active_source, "beatstep")
        self.assertTrue(sample.position_confirmed)
        self.assertAlmostEqual(sample.beat, stopped + 99 / 24)

    def test_song_position_during_clock_gap_seeds_reacquisition(self):
        self.pulse(100)
        self.clock.now += 3
        self.timeline.midi_message([0xF2, 48, 0])
        self.pulse(100)
        sample = self.timeline.snapshot()
        self.assertEqual(sample.active_source, "beatstep")
        self.assertTrue(sample.position_confirmed)
        self.assertAlmostEqual(sample.beat, 12 + 99 / 24)

    def test_reconnected_clock_requires_reacquisition_without_inventing_position(self):
        self.timeline.midi_message([0xFA])
        self.pulse(100)
        self.clock.now += 1
        before = self.timeline.snapshot()
        self.pulse()
        self.assertAlmostEqual(self.timeline.snapshot().beat, before.beat + 1 / 24)
        self.pulse(100)
        self.assertEqual(self.timeline.active_source, "beatstep")
        self.assertFalse(self.timeline.position_confirmed)

    def test_manual_link_selection_does_not_follow_midi_transport(self):
        self.link.enabled = True
        self.timeline.select_source("link")
        self.clock.now = 2
        self.timeline.snapshot()
        self.timeline.midi_message([0xFC])
        self.pulse(100)
        self.assertTrue(self.timeline.running)
        self.assertEqual(self.timeline.active_source, "link")

    def test_beatstep_acquisition_tracks_clock_after_ignored_stop(self):
        self.timeline.select_source("internal")
        self.timeline.midi_message([0xFA])
        self.pulse(24, bpm=100)
        self.timeline.midi_message([0xFC])
        self.pulse(12, bpm=100)
        self.timeline.select_source("auto")
        self.pulse(60, bpm=100)
        acquired = self.timeline.snapshot()
        self.assertEqual(acquired.active_source, "beatstep")
        self.assertTrue(acquired.running)
        self.assertAlmostEqual(acquired.beat, 95 / 24)

        # Poll more frequently than the phase correction limit at 100 BPM.
        for tick in range(120):
            self.clock.now += 0.005
            if tick % 5 == 4:
                self.timeline.midi_message([0xF8])
            self.timeline.snapshot()
        self.assertAlmostEqual(self.timeline.snapshot().beat, acquired.beat + 1)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], acquired.beat + 1)

    def test_external_continue_retains_stopped_position_despite_clock_pulses(self):
        self.timeline.select_source("internal")
        self.timeline.midi_message([0xFC])
        self.timeline.midi_message([0xF2, 48, 0])  # External cursor at beat twelve.
        self.pulse(24)
        self.timeline.midi_message([0xFB])
        self.pulse(24)
        self.timeline.select_source("beatstep")
        self.pulse(60)
        sample = self.timeline.snapshot()
        self.assertEqual(sample.active_source, "beatstep")
        self.assertAlmostEqual(sample.beat, 12 + 83 / 24)

    def test_midi_continue_after_link_stop_resumes_cursor_not_acquired_phase(self):
        self.link.enabled = True
        self.link.num_peers = 1
        self.timeline.snapshot()
        self.clock.now = 2
        self.assertEqual(self.timeline.active_source, "link")
        self.link.playing = False
        stopped = self.timeline.snapshot()
        self.assertFalse(stopped.running)
        self.pulse(72)
        self.assertEqual(self.timeline.active_source, "beatstep")
        self.clock.now += 1 / 48
        phase = self.timeline.clock_timeline()[1]
        self.assertGreater(phase, stopped.beat + 2)

        self.timeline.midi_message([0xFB])
        self.timeline.midi_message([0xF8])
        for _ in range(10):
            self.assertAlmostEqual(self.timeline.snapshot().beat, stopped.beat)
            self.assertAlmostEqual(self.timeline.clock_timeline()[1], phase)
        self.pulse(24)
        resumed = self.timeline.snapshot()
        self.assertTrue(resumed.running)
        self.assertEqual(resumed.reset_revision, stopped.reset_revision)
        self.assertAlmostEqual(resumed.beat, stopped.beat + 1)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], phase + 1)

    def test_midi_stop_freezes_even_when_clock_keeps_arriving(self):
        self.timeline.midi_message([0xFA])
        self.pulse(100)
        self.timeline.midi_message([0xFC])
        stopped = self.timeline.snapshot()
        self.pulse(80)
        self.assertFalse(self.timeline.running)
        self.assertEqual(self.timeline.snapshot().beat, stopped.beat)
        self.timeline.midi_message([0xFB])
        self.assertTrue(self.timeline.running)
        self.assertEqual(self.timeline.snapshot().beat, stopped.beat)
        self.timeline.midi_message([0xFA])
        self.assertEqual(self.timeline.snapshot().beat, 0)

    def test_song_position_uses_sixteenth_notes_and_does_not_start_transport(self):
        self.timeline.midi_message([0xFC])
        self.timeline.midi_message([0xF2, 8, 1])
        self.assertEqual(self.timeline.snapshot().beat, 34)
        self.assertTrue(self.timeline.position_confirmed)
        self.assertFalse(self.timeline.running)
        self.timeline.midi_message([0xFB])
        self.assertEqual(self.timeline.snapshot().beat, 34)
        self.clock.now += 0.25
        self.assertEqual(self.timeline.snapshot().beat, 34.5)

    def test_manual_internal_ignores_external_transport(self):
        self.timeline.select_source("internal")
        self.clock.now = 1
        self.timeline.midi_message([0xFC])
        self.timeline.midi_message([0xFA])
        self.timeline.midi_message([0xF2, 100, 0])
        self.assertEqual(self.timeline.snapshot().beat, 2)
        self.assertTrue(self.timeline.running)
        self.pulse(100)
        self.assertEqual(self.timeline.active_source, "internal")

    def test_link_peer_acquisition_and_manual_link_without_peers(self):
        self.link.enabled = True
        self.link.origin = 12
        self.clock.now = 0.5
        self.assertEqual(self.timeline.active_source, "internal")
        self.link.num_peers = 1
        self.timeline.snapshot()
        self.clock.now = 2
        self.assertEqual(self.timeline.snapshot().beat, 16)
        self.assertEqual(self.timeline.active_source, "link")
        self.link.num_peers = 0
        before = self.timeline.snapshot()
        self.assertEqual(before.active_source, "internal")
        self.timeline.select_source("link")
        self.clock.now = 4
        self.assertEqual(self.timeline.active_source, "link")

    def test_link_phase_changes_reach_decks_without_seeking_stopped_sequence(self):
        self.timeline.stop()
        self.link.enabled = True
        self.timeline.select_source("link")
        self.clock.now = 2.5
        self.link.origin = 6.75
        self.assertEqual(self.timeline.clock_timeline(), (120, 11.75, 2.5))
        stopped = self.timeline.snapshot()
        self.assertFalse(stopped.running)
        self.assertEqual(stopped.beat, 0)
        self.timeline.resume()
        self.clock.now += 0.25
        self.assertEqual(self.timeline.clock_timeline()[1], 12.25)
        self.assertEqual(self.timeline.snapshot().beat, 0.5)

    def test_link_peer_transport_edges_stop_and_continue_without_rewind(self):
        self.link.enabled = True
        self.link.num_peers = 1
        self.timeline.snapshot()
        self.clock.now = 2
        self.timeline.snapshot()
        self.link.playing = False
        self.assertFalse(self.timeline.running)
        stopped = self.timeline.snapshot().beat
        self.clock.now = 8
        self.assertEqual(self.timeline.snapshot().beat, stopped)
        self.link.playing = True
        self.assertTrue(self.timeline.running)
        self.assertEqual(self.timeline.snapshot().beat, stopped)
        self.clock.now += 0.5
        self.assertEqual(self.timeline.snapshot().beat, stopped + 1)

    def test_queued_transport_aligns_link_at_dispatch_even_while_stopped(self):
        self.link.enabled = True
        self.clock.now = 2.2
        self.timeline.midi_message([0xFA], timestamp=2)
        self.assertAlmostEqual(self.link.timeline()[1], 0.4)
        self.assertAlmostEqual(self.timeline.snapshot().beat, self.link.timeline()[1])
        self.timeline.midi_message([0xFC])
        self.clock.now = 3.3
        self.timeline.midi_message([0xF2, 48, 0], timestamp=3)
        self.assertFalse(self.link.playing)
        self.assertEqual(self.timeline.snapshot().beat, 12)
        self.assertAlmostEqual(self.link.timeline()[1], 12.6)
        self.assertAlmostEqual(self.timeline.clock_timeline()[1], self.link.timeline()[1])

    def test_midi_priority_publishes_tempo_phase_and_transport_to_link(self):
        self.link.enabled = True
        self.link.num_peers = 1
        self.timeline.midi_message([0xFA])
        self.pulse(100, bpm=100)
        self.assertEqual(self.timeline.active_source, "beatstep")
        self.assertTrue(any(abs(bpm - 100) < 1e-6 and phase
                            for bpm, _, _, phase, _ in self.link.publications))
        publications = len(self.link.publications)
        self.timeline.snapshot()
        self.timeline.snapshot()
        self.assertEqual(len(self.link.publications), publications)
        self.timeline.midi_message([0xFC])
        self.assertFalse(self.link.playing)
        self.timeline.midi_message([0xFB])
        self.assertTrue(self.link.playing)

    def test_cached_snapshot_is_read_only_and_never_queries_link(self):
        cached = self.timeline.cached_snapshot
        self.clock.now = 4
        self.link.timeline = Mock(side_effect=AssertionError("must not query Link"))
        self.assertIs(self.timeline.cached_snapshot, cached)
        self.assertEqual(cached.beat, 0)

    def test_invalid_source_tempo_and_malformed_position_leave_state_intact(self):
        activity = self.timeline.on_clock_activity = Mock()
        for value in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.timeline.bpm = value
        with self.assertRaises(ValueError):
            self.timeline.select_source("invalid")
        for raw in ([0xF2], [0xF2, 1], [0xF2, 128, 0]):
            self.timeline.midi_message(raw)
        self.assertEqual(self.timeline.timeline(), (120, 0, 0))
        activity.assert_not_called()


class LinkPublicationTests(unittest.TestCase):
    def test_external_phase_uses_verified_force_beat_not_cooperative_request(self):
        link = LinkSync()
        peer = SimpleNamespace(tempo=120, playing=True, force_beat=Mock())
        link._link = peer
        link.publish(100, 13.5, False, phase=True, transport=True)
        self.assertEqual(peer.tempo, 100)
        self.assertFalse(peer.playing)
        peer.force_beat.assert_called_once_with(13.5)
        link.publish(100, 14, False)
        peer.force_beat.assert_called_once_with(13.5)

    def test_seed_offers_phase_without_overwriting_existing_peer_tempo_or_transport(self):
        link = LinkSync()
        peer = SimpleNamespace(tempo=130, playing=False, num_peers=1, request_beat=Mock())
        link._link = peer
        link.seed(100, 13.5, True)
        self.assertEqual(peer.tempo, 130)
        self.assertFalse(peer.playing)
        peer.request_beat.assert_called_once_with(13.5)

    def test_seed_initializes_an_empty_session(self):
        link = LinkSync()
        peer = SimpleNamespace(tempo=120, playing=False, num_peers=0, request_beat=Mock())
        link._link = peer
        link.seed(100, 13.5, True)
        self.assertEqual(peer.tempo, 100)
        self.assertTrue(peer.playing)
        peer.request_beat.assert_called_once_with(13.5)


if __name__ == "__main__":
    unittest.main()
