"""Beat-grid and phase-lock regressions through real native deck audio rendering."""
import json
import math
import os
from pathlib import Path
import tempfile
import time
import unittest
import wave

import numpy as np

from vcpi.audio.backend import require_native


class NativeDeckSyncTests(unittest.TestCase):
    rate = 16000
    frames = 256

    def setUp(self):
        self.backend = require_native()
        self.directory = tempfile.TemporaryDirectory(prefix="vcpi-deck-sync-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.runners = []
        self.addCleanup(self.close_runners)

    def close_runners(self):
        for runner in self.runners:
            runner.shutdown()

    def percussion(self, name, bpm=120, offset=0.137, seconds=40, rate=None, intro=0,
                   break_range=None, intro_bed=False, beat_offsets=None, beat_levels=None, bass_entries=()):
        rate = rate or self.rate
        audio = np.zeros(int(seconds * rate), dtype=np.float64)
        if intro_bed:
            t = np.arange(round(intro * rate)) / rate
            audio[:len(t)] = 0.1 * np.sin(2 * math.pi * 220 * t) * np.sin(math.pi * t / intro)**2
        if bpm:
            # A short decaying broadband transient, not a metadata BPM tag.
            t = np.arange(int(0.025 * rate)) / rate
            pulse = 0.7 * np.exp(-t * 180) * np.cos(2 * math.pi * 800 * t)
            for index, beat in enumerate(np.arange(intro + offset, seconds - 0.025, 60 / bpm)):
                if break_range and break_range[0] <= beat < break_range[1]:
                    continue
                shift = beat_offsets.get(index, 0) if beat_offsets else 0
                if shift is None:
                    continue
                begin = round((beat + shift) * rate)
                level = beat_levels.get(index, 1) if beat_levels else 1
                audio[begin:begin + len(pulse)] += level * pulse
        for entry in bass_entries:
            begin = round((intro + offset + entry * 60 / bpm) * rate)
            t = np.arange(round(6 * 60 / bpm * rate)) / rate
            envelope = np.minimum(t / 0.12, 1)
            audio[begin:begin + len(t)] += 0.25 * envelope * np.sin(2 * math.pi * 55 * t)
        path = self.root / f"{name}.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes((audio * 32767).astype("<i2").tobytes())
        return path

    def catalog(self, paths, bpm_hint=None, **initial):
        entries = [{"id": str(i), "title": path.stem, "path": str(path)}
                   for i, path in enumerate(paths)]
        if bpm_hint is not None:
            for entry in entries:
                entry["bpm_hint"] = bpm_hint
        return {"id": "sync-bank", "bank_path": str(self.root / "bank.json"),
                "tracks": entries, **initial}

    def deck(self, paths, bpm_hint=None, **initial):
        catalog = self.catalog(paths, bpm_hint, **initial)
        plugin = self.backend.Plugin(json.dumps(catalog), self.rate, self.frames, "deck")
        transport = self.backend.Transport(str(self.root / f"{len(self.runners)}.mmap"), self.frames, True)
        runner = self.backend.TrackRunner(transport, plugin, self.rate, self.frames)
        self.runners.append(runner)
        return plugin, runner

    def render(self, decks, seconds):
        blocks = round(seconds * self.rate / self.frames)
        audio = [[] for _ in decks]
        for block in range(blocks):
            for index, (plugin, runner) in enumerate(decks):
                audio[index].append(runner.render_once()[:, 0])
                if plugin.deck_status()["buffering"]:
                    time.sleep(0.003)
            if block % 4 == 0:
                time.sleep(0.0005)  # Yield to actual read-ahead, not an alternate renderer.
        return [np.concatenate(chunks) for chunks in audio]

    def clock(self, decks, bpm, beat=0):
        sampled_at = time.monotonic()
        for plugin, _ in decks:
            plugin.set_deck_clock(bpm, beat, sampled_at)

    def settle_request(self, deck):
        plugin, runner = deck
        deadline = time.monotonic() + 5
        while plugin.deck_status()["loading"]:
            self.assertLess(time.monotonic(), deadline, plugin.deck_status())
            runner.render_once()
            time.sleep(0.001)
        return plugin.deck_status()

    def settle_analysis(self, plugin):
        deadline = time.monotonic() + 15
        while True:
            status = plugin.deck_status()
            if all(bpm is not None for bpm in status["song_bpms"].values()):
                return status
            self.assertLess(time.monotonic(), deadline, status)
            time.sleep(0.001)

    def test_paused_jog_uses_source_beats_with_or_without_sync(self):
        deck = self.deck([self.percussion("jog-grid", 100, seconds=16)], bpm_hint=100,
                         position=4, cue=0.25, phase_offset=0.125)
        plugin, _ = deck
        self.clock([deck], 140)
        before = plugin.deck_status()
        beat_seconds = 60 / before["bpm"]
        position = before["position"]
        for sync in (True, False):
            plugin.set_parameter("sync", sync)
            for detents, scale, beats in ((1, 1, 0.25), (1, 4, 1), (-1, 10, -2.5)):
                with self.subTest(sync=sync, scale=scale):
                    self.assertIs(plugin.deck_command("jog", detents, seek_scale=scale), True)
                    position += beats * beat_seconds
                    status = self.settle_request(deck)
                    self.assertAlmostEqual(status["position"], position)
                    self.assertEqual((status["play"], status["cue"], status["phase_offset"]),
                                     (False, 0.25, 0.125))

    def test_beat_jumps_use_song_grid_and_stack_while_pending(self):
        deck = self.deck([self.percussion("jump-grid", 100, seconds=28)], bpm_hint=100,
                         position=14, cue=0.25, sync=False)
        plugin, _ = deck
        before = plugin.deck_status()
        beat_seconds = 60 / before["bpm"]
        position = before["position"]
        for beats in (-4, -16, 16, 4):
            with self.subTest(beats=beats):
                self.assertIs(plugin.deck_command("beat_jump", beats), True)
                position += beats * beat_seconds
                status = self.settle_request(deck)
                self.assertAlmostEqual(status["position"], position)
                self.assertFalse(status["play"])
                self.assertEqual(status["cue"], 0.25)
        for beats in (4, 4, -4):
            self.assertIs(plugin.deck_command("beat_jump", beats), True)
        status = self.settle_request(deck)
        self.assertAlmostEqual(status["position"], position + 4 * beat_seconds)

        for beats in (-64, 64):
            self.assertIs(plugin.deck_command("beat_jump", beats), False)
            self.assertEqual(plugin.deck_status()["request_id"], status["request_id"])
        self.clock([deck], 100)
        plugin.set_parameter("loop", True)
        self.assertIs(plugin.deck_command("beat_jump", -4), False)
        self.assertEqual(plugin.deck_status()["request_id"], status["request_id"])
        self.assertEqual(plugin.deck_status()["loop_state"], "armed")

    def test_synced_beat_jump_preserves_play_and_phase(self):
        deck = self.deck([self.percussion("jump-live", seconds=24)], bpm_hint=120,
                         play=True, position=3.7, cue=0.25, phase_offset=0.125)
        plugin, _ = deck
        status = plugin.deck_status()
        bpm = status["bpm"]
        beat = (status["position"] - status["beat_offset"]) * bpm / 60
        self.clock([deck], bpm * 1.05, beat=beat - status["phase_offset"])
        self.render([deck], 0.15)
        before = plugin.deck_status()
        self.assertIs(plugin.deck_command("beat_jump", 16), True)
        status = self.settle_request(deck)
        self.assertTrue(status["play"])
        self.assertTrue(status["sync_active"])
        self.assertEqual(status["cue"], before["cue"])
        self.assertEqual(status["phase_offset"], before["phase_offset"])
        self.assertAlmostEqual(status["position"], before["position"] + 16 * 60 / bpm, delta=0.02)
        self.assertAlmostEqual(status["playback_speed"], 1.05, delta=0.005)
        self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.003)

    def test_beat_jump_leaves_pending_song_load_and_gridless_song_alone(self):
        songs = [self.percussion("jump-valid", seconds=20),
                 self.percussion("jump-gridless", bpm=0, seconds=10)]
        deck = self.deck(songs, sync_filter=False, position=4)
        plugin, _ = deck
        plugin.set_parameter("index", 2)
        self.assertIs(plugin.deck_command("beat_jump", 4), False)
        self.assertIs(plugin.deck_command("phrase_next"), False)
        status = self.settle_request(deck)
        self.assertEqual(status["track_id"], "1")
        self.assertEqual(status["bpm"], 0)
        self.assertIs(plugin.deck_command("beat_jump", 4), False)
        self.assertEqual(plugin.deck_status()["request_id"], status["request_id"])
        self.assertEqual(plugin.deck_status()["position"], status["position"])
        self.assertIs(plugin.deck_command("phrase_next"), False)
        self.assertIs(plugin.deck_command("phrase_previous"), False)
        self.assertEqual(plugin.deck_status()["request_id"], status["request_id"])

    def test_phrase_jumps_skip_beatless_intro_and_break_and_stack_from_pending_target(self):
        song = self.percussion("scenes", intro=3, break_range=(13, 18), intro_bed=True)
        # Generate the markers once, then use a cache-only load as session restore does.
        self.deck([song], bpm_hint=120)
        deck = self.deck([song], bpm_hint=120, analyze_on_load=False,
                         sync=False, position=5, cue=0.25, phase_offset=0.125)
        plugin, _ = deck
        plugin.deck_command("rewind")
        self.assertIs(plugin.deck_command("phrase_previous"), False)
        self.assertIs(plugin.deck_command("phrase_next"), True)
        status = self.settle_request(deck)
        self.assertAlmostEqual(status["position"], 3.137, delta=0.003)
        self.assertEqual((status["play"], status["cue"], status["phase_offset"]), (False, 0.25, 0.125))
        self.assertIs(plugin.deck_command("phrase_previous"), False)
        self.assertIs(plugin.deck_command("phrase_next"), True)
        self.assertAlmostEqual(plugin.deck_status()["requested_seek"], 18.137, delta=0.003)
        self.assertIs(plugin.deck_command("phrase_next"), True)
        self.assertIs(plugin.deck_command("phrase_next"), False)
        status = self.settle_request(deck)
        self.assertAlmostEqual(status["position"], 34.137, delta=0.003)
        self.assertIs(plugin.deck_command("phrase_previous"), True)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 18.137, delta=0.003)
        self.clock([deck], 120)
        plugin.set_parameter("loop", True)
        self.assertIs(plugin.deck_command("phrase_previous"), False)
        self.assertEqual(plugin.deck_status()["loop_state"], "armed")

    def test_phrase_cues_keep_quiet_opening_beats_and_do_not_restart_on_quiet_runs(self):
        soft = dict.fromkeys((0, 1, 30, 31, 38, 39, 40, 41), 0.03)
        song = self.percussion("quiet-lead", intro=3, break_range=(13, 18), beat_levels=soft)
        deck = self.deck([song], bpm_hint=120, sync=False)
        plugin, _ = deck
        for expected in (3.137, 18.137, 34.137):
            self.assertIs(plugin.deck_command("phrase_next"), True)
            self.assertAlmostEqual(self.settle_request(deck)["position"], expected, delta=0.003)
        self.assertIs(plugin.deck_command("phrase_next"), False)

    def test_phrase_count_locks_to_repeated_bass_entries_over_an_earlier_pulse(self):
        song = self.percussion("bass-entries", seconds=52, bass_entries=(13, 45, 77),
                               beat_offsets=dict.fromkeys((13, 45, 77)))
        deck = self.deck([song], bpm_hint=120, sync=False)
        plugin, _ = deck
        before = plugin.deck_status()
        for target in (6.637, 22.637, 38.637):
            self.assertIs(plugin.deck_command("phrase_next"), True)
            status = self.settle_request(deck)
            self.assertAlmostEqual(status["position"], target, delta=0.05)
            self.assertEqual(status["beat_offset"], before["beat_offset"])

    def test_synced_phrase_jump_from_playing_intro_retains_cue_and_phase(self):
        song = self.percussion("scenes-live", intro=3, seconds=16)
        deck = self.deck([song], bpm_hint=120, play=True, cue=0.25, phase_offset=0.125)
        plugin, _ = deck
        before = plugin.deck_status()
        bpm = before["bpm"]
        beat = (before["position"] - before["beat_offset"]) * bpm / 60
        self.clock([deck], bpm, beat=beat - before["phase_offset"])
        self.render([deck], 0.1)
        self.assertIs(plugin.deck_command("phrase_next"), True)
        status = self.settle_request(deck)
        self.assertAlmostEqual(status["position"], 3.137, delta=0.025)
        self.assertEqual((status["play"], status["sync_active"], status["cue"], status["phase_offset"]),
                         (True, True, 0.25, 0.125))
        self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.003)

    def test_phrase_cues_follow_individual_attacks_instead_of_the_fitted_grid(self):
        song = self.percussion("off-grid-kicks", intro=3, beat_offsets={0: -0.017, 32: 0.013, 64: None})
        self.deck([song], bpm_hint=120)
        deck = self.deck([song], bpm_hint=120, sync=False, analyze_on_load=False)
        plugin, _ = deck
        grid = plugin.deck_status()
        self.assertAlmostEqual(grid["beat_offset"], 0.137, delta=0.005)
        for expected in (3.120, 19.150):
            self.assertIs(plugin.deck_command("phrase_next"), True)
            self.assertAlmostEqual(self.settle_request(deck)["position"], expected, delta=0.002)
        self.assertIs(plugin.deck_command("phrase_next"), False)  # No hit on the third phrase's beat.

    def test_phrase_jump_preserves_the_attack_on_play_and_live_crossfade(self):
        song = self.percussion("kick-attack", intro=3, seconds=16)
        reference = self.deck([song], bpm_hint=120, sync=False, play=True, position=3)
        expected_peak = np.max(np.abs(self.render([reference], 0.25)[0]))
        for live in (False, True):
            with self.subTest(live=live):
                deck = self.deck([song], bpm_hint=120, sync=live, play=live)
                plugin, runner = deck
                if live:
                    before = plugin.deck_status()
                    bpm = before["bpm"]
                    self.clock([deck], bpm, beat=-before["beat_offset"] * bpm / 60)
                    self.render([deck], 0.1)
                self.assertIs(plugin.deck_command("phrase_next"), True)
                target = plugin.deck_status()["requested_seek"]
                self.assertAlmostEqual(target, 3.137, delta=0.002)
                captured = []
                deadline = time.monotonic() + 5
                while plugin.deck_status()["loading"]:
                    self.assertLess(time.monotonic(), deadline)
                    captured.append(runner.render_once()[:, 0])
                    time.sleep(0.001)
                if not live:
                    self.assertAlmostEqual(plugin.deck_status()["position"], 3.137, delta=0.002)
                    plugin.set_parameter("play", True)
                captured.extend(self.render([deck], 0.15))
                peak = np.max(np.abs(np.concatenate(captured)))
                self.assertAlmostEqual(peak, expected_peak, delta=0.08)

    def test_phrase_next_from_an_opening_downbeat_advances_a_full_phrase(self):
        song = self.percussion("scenes-on-zero", offset=0, seconds=20)
        deck = self.deck([song], bpm_hint=120, sync=False)
        plugin, _ = deck
        self.assertIs(plugin.deck_command("phrase_next"), True)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 16, delta=0.002)
        self.assertIs(plugin.deck_command("phrase_previous"), True)
        self.assertEqual(self.settle_request(deck)["position"], 0)

    def test_phrase_previous_allows_a_second_press_after_landing_while_playing(self):
        song = self.percussion("scenes-back", seconds=22)
        deck = self.deck([song], bpm_hint=120, play=True, sync=False, position=18)
        plugin, _ = deck
        for advance in (0, 1.2):
            if advance:
                self.render([deck], advance)
            self.assertIs(plugin.deck_command("phrase_previous"), True)
            self.assertAlmostEqual(self.settle_request(deck)["position"], 16.137, delta=0.025)
        self.render([deck], 0.6)
        self.assertIs(plugin.deck_command("phrase_previous"), True)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 0.137, delta=0.025)
        self.render([deck], 0.6)
        self.assertIs(plugin.deck_command("phrase_previous"), True)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 0.137, delta=0.025)

    def test_phrase_previous_while_paused_uses_the_current_marker_until_it_lands(self):
        song = self.percussion("scenes-back-paused", seconds=22)
        deck = self.deck([song], bpm_hint=120, sync=False, position=16.737)
        plugin, _ = deck
        self.assertIs(plugin.deck_command("phrase_previous"), True)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 16.137, delta=0.003)
        self.assertIs(plugin.deck_command("phrase_previous"), True)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 0.137, delta=0.003)

    def test_phrase_markers_follow_the_visible_waveform_and_applied_song(self):
        songs = [self.percussion("marker-song", intro=3),
                 self.percussion("marker-no-grid", bpm=0, seconds=10)]
        deck = self.deck(songs, bpm_hint=120, sync=False, sync_filter=False)
        plugin, _ = deck
        deadline = time.monotonic() + 5
        while not plugin.deck_status()["waveform"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.001)
        for position, expected in ((0, (3.137 / 8,)), (12, ()), (19.137, (0.5,)),
                                   (40, ((35.137 - 32) / 8,))):
            with self.subTest(position=position):
                plugin.set_parameter("seek", position)
                status = self.settle_request(deck)
                self.assertIsNotNone(status["waveform_detail"])
                np.testing.assert_allclose(status["waveform_markers"], expected, atol=0.005)
                np.testing.assert_allclose(status["waveform_overview_markers"],
                                           np.array([3.137, 19.137, 35.137]) / 40, atol=0.001)

        plugin.set_parameter("play", True)
        whole = plugin.deck_status()["waveform_markers"]
        np.testing.assert_allclose(whole, np.array([3.137, 19.137, 35.137]) / 40, atol=0.001)
        plugin.set_parameter("index", 2)
        self.assertEqual(plugin.deck_status()["waveform_markers"], whole)
        self.assertEqual(plugin.deck_status()["waveform_overview_markers"], whole)
        self.assertEqual(self.settle_request(deck)["waveform_markers"], ())
        self.assertEqual(plugin.deck_status()["waveform_overview_markers"], ())

    def test_active_loop_slices_retrigger_without_moving_the_slip_playhead(self):
        path = self.percussion("auto-chops")
        initial = dict(sync=False, play=True, position=0.29, loop_state="looping",
                       loop_bars=2, active_loop_bars=2, loop_start=0.13)
        deck = self.deck([path], bpm_hint=120, **initial)
        reference = self.deck([path], bpm_hint=120, **initial)
        plugin, runner = deck
        deadline = time.monotonic() + 1
        while plugin.deck_status()["slice_count"] < 6:
            self.assertLess(time.monotonic(), deadline, plugin.deck_status())
            runner.render_once()
            reference[1].render_once()
            time.sleep(0.001)

        for pad in (1, 2, 1):
            plugin.deck_command("slice_press", pad)
            chops, main = self.render([deck, reference], 0.045)
            self.assertGreater(np.max(np.abs(chops - main)), 0.15)
            self.assertEqual(plugin.deck_status()["position"], reference[0].deck_status()["position"])
            plugin.deck_command("slice_release", pad)
            restored, main = self.render([deck, reference], 0.032)
            np.testing.assert_allclose(restored[self.frames:], main[self.frames:], atol=1e-6)

        plugin.set_parameter("loop", False)
        runner.render_once()
        self.assertEqual(plugin.deck_status()["slice_count"], 0)

    def test_armed_loop_captures_the_launch_downbeat_but_not_a_silent_one(self):
        song = self.percussion("armed-launch")
        for fraction in (0, 0.25):
            with self.subTest(fraction=fraction):
                deck = self.deck([song], sync=True, loop_bars=1)
                plugin, _ = deck
                grid = plugin.deck_status()
                position = grid["beat_offset"] + fraction * 60 / grid["bpm"]
                plugin.deck_command("seek", position)
                cue = self.settle_request(deck)["position"]
                self.clock([deck], 120, beat=3.5)
                plugin.set_parameter("loop", True)
                plugin.set_parameter("play", True)

                np.testing.assert_array_equal(self.render([deck], 0.1)[0], 0)
                self.assertEqual(plugin.deck_status()["position"], cue)
                audio, = self.render([deck], 0.8)
                self.assertGreater(np.max(np.abs(audio)), 0.2)
                status = plugin.deck_status()
                self.assertGreater(status["position"], cue)
                if fraction:
                    self.assertEqual(status["loop_state"], "armed")
                else:
                    self.assertEqual(status["loop_state"], "looping")
                    self.assertEqual(status["loop_start"], cue)

    def test_loop_arms_on_downbeat_wraps_resizes_and_exits_at_source_end(self):
        deck = self.deck([self.percussion("loop")], bpm_hint=120, play=True, sync=False)
        plugin, runner = deck
        self.assertEqual(plugin.get_parameter("loop_bars"), 16)
        for bars in (1/64, 3):
            with self.subTest(bars=bars), self.assertRaisesRegex(ValueError, "loop_bars"):
                plugin.set_parameter("loop_bars", bars)
        plugin.set_parameter("loop_bars", 4)
        self.assertIs(plugin.get_parameter("loop"), False)
        with self.assertRaisesRegex(ValueError, "beat grid and shared clock"):
            plugin.set_parameter("loop", True)
        self.clock([deck], 120, beat=3.5)
        self.assertIs(plugin.set_parameter("loop", True), True)
        self.assertIs(plugin.set_parameter("loop", True), True)
        self.render([deck], 0.1)
        self.assertEqual(plugin.deck_status()["loop_state"], "armed")
        self.assertIs(plugin.get_parameter("loop"), True)
        self.assertIs(plugin.set_parameter("loop", False), False)
        self.assertIs(plugin.set_parameter("loop", False), False)
        self.assertEqual(plugin.deck_status()["loop_state"], "off")
        plugin.deck_command("loop_toggle")

        def until(predicate, seconds):
            for block in range(round(seconds * self.rate / self.frames)):
                runner.render_once()
                status = plugin.deck_status()
                if predicate(status):
                    return status
                if block % 4 == 0 or status["buffering"]:
                    time.sleep(0.001)
            self.fail(f"Loop transition did not arrive: {status}")

        def has_state(state):
            return lambda status: status["loop_state"] == state

        start = until(has_state("looping"), 0.4)["position"]
        self.assertAlmostEqual(start, 0.25, delta=0.04)
        self.assertEqual(plugin.deck_status()["armed_loop_wraps"], 0)
        self.render([deck], 4.5)
        before = plugin.deck_status()["position"]
        plugin.set_parameter("loop_bars", 2)
        plugin.set_parameter("loop_bars", 1)
        self.assertEqual(plugin.deck_status()["active_loop_bars"], 4)
        self.assertEqual(plugin.deck_status()["loop_state"], "resize queued")
        self.assertIs(plugin.get_parameter("loop"), True)
        self.render([deck], 0.3)
        self.assertGreater(plugin.deck_status()["position"], before)
        status = until(has_state("looping"), 2)
        self.assertEqual(status["active_loop_bars"], 1)
        self.assertAlmostEqual(status["position"], start, delta=0.03)
        self.assertEqual(status["armed_loop_wraps"], 1)

        self.render([deck], 1.1)
        wrapped = until(lambda status: status["position"] < start + 0.1, 1.2)
        self.assertEqual(wrapped["loop_state"], "looping")
        self.assertEqual(wrapped["armed_loop_wraps"], 2)
        self.assertEqual(wrapped["song_wraps"], 0)
        plugin.set_parameter("loop_bars", 2)  # Extending never relocates the head.
        self.assertEqual(plugin.deck_status()["position"], wrapped["position"])
        audio, = self.render([deck], 2.4)
        self.assertGreater(np.max(np.abs(audio)), 0.2)
        plugin.set_parameter("loop_bars", 1)
        self.assertEqual(plugin.deck_status()["loop_state"], "resize queued")
        plugin.deck_command("loop_toggle")
        self.assertEqual(plugin.deck_status()["loop_state"], "exit queued")
        self.assertIs(plugin.get_parameter("loop"), False)
        self.assertIs(plugin.set_parameter("loop", False), False)
        self.assertEqual(plugin.deck_status()["loop_state"], "exit queued")
        exited = until(has_state("off"), 2)
        self.assertAlmostEqual(exited["position"], start + 480 / exited["bpm"], delta=0.04)
        self.assertTrue(exited["play"])
        self.assertEqual(exited["armed_loop_wraps"], 2)
        self.render([deck], 0.2)
        self.assertGreater(plugin.deck_status()["position"], exited["position"])

    def test_rearming_before_exit_captures_a_fresh_loop_on_the_next_downbeat(self):
        deck = self.deck([self.percussion("rearm-loop")], bpm_hint=120, sync=False,
                         play=True, position=3.2, loop_state="looping", loop_bars=1,
                         active_loop_bars=1, loop_start=1.25)
        plugin, _ = deck
        self.clock([deck], 120, beat=3.5)
        plugin.deck_command("loop_toggle")
        self.assertEqual(plugin.deck_status()["loop_state"], "exit queued")
        self.assertIs(plugin.set_parameter("loop", True), True)

        self.render([deck], 0.1)
        status = plugin.deck_status()
        self.assertEqual(status["loop_state"], "armed")
        self.assertGreater(status["position"], 3.25)  # Played through the old end.

        self.render([deck], 0.3)
        status = plugin.deck_status()
        self.assertEqual(status["loop_state"], "looping")
        self.assertAlmostEqual(status["loop_start"], 3.45, delta=0.04)

        self.render([deck], 2.1)
        self.assertAlmostEqual(plugin.deck_status()["position"], 3.7, delta=0.06)

    def test_queued_shrink_waits_for_downbeat_even_past_old_loop_end(self):
        deck = self.deck([self.percussion("manual-loop")], bpm_hint=120, play=True, sync=False)
        plugin, _ = deck
        plugin.set_parameter("loop_bars", 2)
        self.clock([deck], 80, beat=3.5)
        plugin.deck_command("loop_toggle")
        self.render([deck], 3.6)
        self.assertEqual(plugin.deck_status()["loop_state"], "looping")
        plugin.set_parameter("loop_bars", 1)
        self.render([deck], 1.2)
        status = plugin.deck_status()
        self.assertEqual(status["loop_state"], "resize queued")
        self.assertGreater(status["position"], 4.5)
        self.render([deck], 2)
        status = plugin.deck_status()
        self.assertEqual(status["active_loop_bars"], 1)
        self.assertLess(status["position"], 1.1)

    def test_resume_at_eof_keeps_queued_shrink_until_downbeat(self):
        deck = self.deck([self.percussion("resize-eof", seconds=16)], bpm_hint=120,
                         play=True, sync=False, position=15.65, loop_state="looping",
                         loop_bars=1, active_loop_bars=1, loop_start=13.75)
        plugin, _ = deck
        self.clock([deck], 120, beat=2)
        plugin.set_parameter("loop_bars", 0.5)
        self.render([deck], 0.45)
        self.assertAlmostEqual(plugin.deck_status()["position"], 16)
        plugin.set_parameter("play", False)
        self.render([deck], 0.1)
        plugin.set_parameter("play", True)
        self.render([deck], 0.1)
        self.assertEqual(plugin.deck_status()["loop_state"], "resize queued")

        audio, = self.render([deck], 0.95)
        status = plugin.deck_status()
        self.assertEqual((status["loop_state"], status["active_loop_bars"]), ("looping", 0.5))
        self.assertEqual((status["armed_loop_wraps"], status["song_wraps"]), (1, 0))
        self.assertAlmostEqual(status["position"], 14.35, delta=0.06)
        self.assertGreater(np.max(np.abs(audio)), 0.2)

    def test_synced_shrink_after_eof_returns_at_shared_phase(self):
        song = self.percussion("synced-resize-eof", seconds=16)
        for bars in (0.5, 0.125):
            with self.subTest(bars=bars):
                deck = self.deck([song], bpm_hint=120, play=True, sync=True, phase_offset=0.125,
                                 position=15.5, loop_state="looping", loop_start=13.6,
                                 loop_bars=1, active_loop_bars=1)
                plugin, _ = deck
                self.clock([deck], plugin.deck_status()["bpm"], beat=2)
                plugin.set_parameter("loop_bars", bars)
                self.render([deck], 0.7)
                waiting = plugin.deck_status()
                self.assertEqual(waiting["loop_state"], "resize queued")
                self.assertGreaterEqual(waiting["position"], waiting["duration"])

                self.render([deck], 0.35)
                status = plugin.deck_status()
                self.assertEqual((status["loop_state"], status["active_loop_bars"]), ("looping", bars))
                self.assertEqual((status["armed_loop_wraps"], status["song_wraps"]), (1, 0))
                self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.003)
                self.assertAlmostEqual(status["playback_speed"], 1, delta=0.005)

    def test_playing_shrink_at_eof_waits_for_downbeat_on_restore_and_song_recall(self):
        song = self.percussion("saved-resize-eof", seconds=16)
        saved = dict(play=True, sync=False, position=16,
                     loop=dict(loop_state="resize queued", loop_start=13.75,
                               active_loop_bars=1, loop_bars=0.5))
        for initial in (1, 2):
            with self.subTest(initial=initial):
                deck = self.deck([song, song], bpm_hint=120, initial_track=initial,
                                 song_states={"0": saved})
                plugin, runner = deck
                if initial != 1:
                    plugin.set_parameter("index", 1)
                    self.settle_request(deck)
                runner.render_once()  # No clock yet.
                self.clock([deck], 120, beat=2)
                self.render([deck], 0.3)
                waiting = plugin.deck_status()
                self.assertEqual((waiting["play"], waiting["ended"], waiting["position"]),
                                 (True, False, 16))
                self.assertEqual(waiting["loop_state"], "resize queued")

                audio, = self.render([deck], 1.3)
                status = plugin.deck_status()
                self.assertEqual((status["loop_state"], status["active_loop_bars"]), ("looping", 0.5))
                self.assertEqual((status["armed_loop_wraps"], status["song_wraps"]), (1, 0))
                self.assertAlmostEqual(status["position"], 14.35, delta=0.06)
                self.assertGreater(np.max(np.abs(audio)), 0.2)

    def test_grid_cycle_preserves_queued_shrink_cursor_across_the_new_seam(self):
        song = self.percussion("grid-resize", seconds=16)
        # A two-bar loop at 120 BPM ends at 5s, then at 3s after doubling.
        for position in (4, 5.5):
            with self.subTest(position=position):
                deck = self.deck([song], bpm_hint=120, sync=False, position=position,
                                 loop_state="resize queued", loop_start=1,
                                 active_loop_bars=2, loop_bars=1)
                plugin, _ = deck
                bpm = plugin.deck_status()["bpm"]
                self.assertIs(plugin.deck_command("grid_cycle"), True)
                corrected = self.settle_request(deck)
                self.assertEqual((corrected["grid_octave"], corrected["bpm"]), (1, 2 * bpm))
                self.assertEqual((corrected["position"], corrected["loop_state"], corrected["active_loop_bars"]),
                                 (position, "resize queued", 2))
                self.clock([deck], 120, beat=3)
                plugin.set_parameter("play", True)
                self.render([deck], 0.75)
                status = plugin.deck_status()
                self.assertEqual((status["loop_state"], status["active_loop_bars"]), ("looping", 1))
                self.assertEqual(status["armed_loop_wraps"], 1)
                self.assertAlmostEqual(status["position"], 1.25, delta=0.05)

    def test_restored_loop_wraps_or_exits_using_saved_source_anchor(self):
        path = self.percussion("restored-loop")
        for state in ("looping", "exit queued"):
            with self.subTest(state=state):
                deck = self.deck([path], bpm_hint=120, sync=False, play=True, position=3.2,
                                 loop_state=state, loop_bars=1, active_loop_bars=1, loop_start=1.25)
                self.render([deck], 0.2)
                status = deck[0].deck_status()
                if state == "looping":
                    self.assertEqual(status["loop_state"], "looping")
                    self.assertAlmostEqual(status["position"], 1.4, delta=0.03)
                else:
                    self.assertEqual(status["loop_state"], "off")
                    self.assertAlmostEqual(status["position"], 3.4, delta=0.03)

    def test_paused_loop_retains_its_anchor_across_seek_and_song_switch(self):
        path = self.percussion("remember-loop")
        deck = self.deck([path, path], bpm_hint=120, sync=False, play=True, position=3.2,
                         loop_state="looping", loop_bars=1, active_loop_bars=1, loop_start=1.25)
        plugin, _ = deck
        self.clock([deck], 120)
        plugin.set_parameter("play", False)
        self.render([deck], 0.25)
        self.assertEqual(plugin.deck_status()["position"], 3.2)
        self.assertEqual(plugin.deck_status()["armed_loop_wraps"], 0)
        plugin.deck_command("seek", 8)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 1.25)
        plugin.set_parameter("index", 2)
        self.assertEqual(self.settle_request(deck)["loop_state"], "off")
        plugin.set_parameter("loop_bars", 2)
        plugin.set_parameter("loop", True)
        self.render([deck], 0.15)
        self.assertEqual(plugin.deck_status()["loop_state"], "armed")
        plugin.set_parameter("index", 1)
        restored = self.settle_request(deck)
        self.assertEqual((restored["loop_state"], restored["loop_bars"], restored["loop_start"]),
                         ("looping", 1, 1.25))
        self.assertFalse(restored["play"])
        plugin.set_parameter("play", True)
        self.render([deck], 2.2)
        self.assertEqual(plugin.deck_status()["armed_loop_wraps"], 1)
        plugin.set_parameter("index", 2)
        restored = self.settle_request(deck)
        self.assertEqual((restored["loop_state"], restored["loop_bars"]), ("armed", 2))
        self.assertFalse(restored["play"])

    def test_rewind_clears_loop_at_commit_and_preserves_play_state_and_cue(self):
        song = self.percussion("rewind-loop", seconds=12)
        for play in (False, True):
            with self.subTest(play=play):
                deck = self.deck([song], bpm_hint=120, sync=False, play=play, position=2,
                                 cue=1.5, phase_offset=0.25, loop_state="looping",
                                 loop_start=1.25, loop_bars=1, active_loop_bars=1)
                plugin, _ = deck
                self.assertEqual(plugin.deck_status()["loop_state"], "looping")
                plugin.deck_command("rewind")
                pending = plugin.deck_status()
                self.assertEqual((pending["requested_seek"], pending["loop_state"]), (0, "looping"))
                status = self.settle_request(deck)
                self.assertEqual((status["track_id"], status["play"], status["cue"], status["phase_offset"]),
                                 ("0", play, 1.5, 0.25))
                self.assertEqual((status["loop_state"], status["loop_bars"]), ("off", 1))
                if play:
                    self.assertLess(status["position"], self.frames / self.rate * 2)
                    audio, = self.render([deck], 0.25)
                    self.assertGreater(np.max(np.abs(audio)), 0.2)
                else:
                    self.assertEqual(status["position"], 0)
                    np.testing.assert_array_equal(deck[1].render_once(), 0)

    def test_loop_shrink_retires_pending_seek_outside_new_bounds(self):
        start = 0.1
        deck = self.deck([self.percussion("shrink-seek", seconds=20)], bpm_hint=120,
                         sync=False, position=start, loop_state="looping", loop_start=start,
                         loop_bars=8, active_loop_bars=8)
        plugin, _ = deck
        # No render between commands: the old target is valid when issued but
        # far beyond both the new seam and the return reader's primed audio.
        plugin.deck_command("seek", 12)
        plugin.set_parameter("loop_bars", 1/8)
        status = self.settle_request(deck)
        self.assertEqual(status["error"], "")
        self.assertEqual((status["loop_state"], status["active_loop_bars"]), ("looping", 1/8))
        self.assertAlmostEqual(status["position"], start)

        plugin.set_parameter("play", True)
        duration = 30 / status["bpm"]
        audio, = self.render([deck], duration + 0.1)
        after = plugin.deck_status()
        self.assertEqual(after["armed_loop_wraps"], 1)
        self.assertAlmostEqual(after["position"], start + 0.1, delta=self.frames / self.rate)
        self.assertGreater(np.max(np.abs(audio[round(duration * self.rate):])), 0.2)

    def test_fractional_loop_wraps_at_source_length_without_bending_sync_pitch(self):
        self.frames = 128  # Sample the shortest loop on both sides of its first seam.
        song = self.percussion("short-loop")
        start = 1.25
        for bars in (1/32, 1/16, 0.125, 0.25, 0.5):
            with self.subTest(bars=bars):
                deck = self.deck([song], bpm_hint=120, sync=True, play=True, position=start,
                                 loop_state="looping", loop_bars=1, active_loop_bars=1,
                                 loop_start=start)
                plugin, _ = deck
                options = plugin.parameter("loop_bars")
                self.assertEqual(options["range"], (1/32, 32))
                self.assertNotIn("1/64", options["valid_values"])
                self.assertIn(f"1/{round(1 / bars)}", options["valid_values"])
                self.assertEqual(plugin.set_parameter("loop_bars", bars), bars)
                status = plugin.deck_status()
                bpm = status["bpm"]
                duration = 240 * bars / bpm
                self.clock([deck], bpm, beat=(start - status["beat_offset"]) * bpm / 60)
                self.render([deck], duration * 0.8)
                self.assertEqual(plugin.deck_status()["armed_loop_wraps"], 0)
                self.render([deck], duration * 0.6)
                status = plugin.deck_status()
                self.assertEqual(status["active_loop_bars"], bars)
                self.assertEqual(status["armed_loop_wraps"], 1)
                self.assertAlmostEqual(status["position"], start + duration * 0.4,
                                       delta=self.frames / self.rate * 1.25)
                self.assertTrue(status["sync_active"])
                self.assertAlmostEqual(status["playback_speed"], 1, delta=0.02)

    def test_shortest_loop_wraps_repeatedly_within_one_output_block(self):
        self.frames = 2048
        start = 1.25
        bars = 1/32
        plugin, runner = self.deck([self.percussion("short-block-loop")], bpm_hint=120,
                                   sync=False, play=True, position=start, loop_state="looping",
                                   loop_bars=bars, active_loop_bars=bars, loop_start=start)
        duration = 240 * bars / plugin.deck_status()["bpm"]
        for blocks in (1, 2):
            runner.render_once()
            status = plugin.deck_status()
            elapsed = blocks * self.frames / self.rate
            self.assertFalse(status["buffering"])
            self.assertEqual(status["armed_loop_wraps"], int(elapsed / duration))
            self.assertAlmostEqual(status["position"], start + elapsed % duration, delta=0.001)

    def test_subbeat_loop_exits_on_its_next_seam_at_whole_beat_phase(self):
        start = 1.25
        song = self.percussion("subbeat-exit")
        for bars in (1/32, 1/16, 0.125):
            with self.subTest(bars=bars):
                deck = self.deck([song], bpm_hint=120, sync=True, play=True, position=start,
                                 loop_state="looping", loop_bars=bars, active_loop_bars=bars,
                                 loop_start=start)
                plugin, _ = deck
                status = plugin.deck_status()
                bpm = status["bpm"]
                duration = 240 * bars / bpm
                self.clock([deck], bpm, beat=(start - status["beat_offset"]) * bpm / 60)
                self.render([deck], duration * 1.45)
                self.assertEqual(plugin.deck_status()["armed_loop_wraps"], 1)
                plugin.set_parameter("loop", False)
                self.render([deck], duration * 0.9)
                status = plugin.deck_status()
                self.assertEqual(status["loop_state"], "off")
                self.assertEqual(status["armed_loop_wraps"], 1)
                self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.003)
                self.assertAlmostEqual(status["playback_speed"], 1, delta=0.005)

    def test_synced_resize_preserves_speed_at_an_off_phase_loop_start(self):
        start = 1.25
        deck = self.deck([self.percussion("off-phase-resize")], bpm_hint=120, sync=True,
                         play=True, position=3.7, loop_state="resize queued",
                         loop_bars=1, active_loop_bars=2, loop_start=start)
        plugin, _ = deck
        status = plugin.deck_status()
        bpm = status["bpm"]
        self.clock([deck], bpm, beat=(status["position"] - status["beat_offset"]) * bpm / 60)
        self.render([deck], 0.55)
        status = plugin.deck_status()
        self.assertEqual(status["armed_loop_wraps"], 1)
        self.assertEqual(status["active_loop_bars"], 1)
        self.assertAlmostEqual(status["playback_speed"], 1, delta=0.005)
        self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.003)
        self.assertEqual(status["phase_offset"], 0)
        self.assertGreater(status["position"], start + 0.4)
        self.assertLess(status["position"], start + 2)

    def test_synced_cue_inside_each_loop_wrap_fade_finishes_on_that_pass(self):
        self.frames = 128
        start = 1.25
        cue = start + 0.0025  # Halfway through the 5 ms wrap fade.
        deck = self.deck([self.percussion("cue-at-seam")], bpm_hint=120, play=True,
                         position=start, cue=cue, loop_state="looping", loop_start=start,
                         loop_bars=0.25, active_loop_bars=0.25)
        plugin, runner = deck
        initial = plugin.deck_status()
        bpm = initial["bpm"]
        self.clock([deck], bpm, beat=(start - initial["beat_offset"]) * bpm / 60)
        self.render([deck], 0.1)
        plugin.deck_command("cue_jump")
        # Leave ample time for read-ahead, but not another matching beat.
        for _ in range(round(0.6 * self.rate / self.frames)):
            runner.render_once()
            status = plugin.deck_status()
            if not status["loading"]:
                break
            time.sleep(0.001)
        self.assertFalse(status["loading"])
        self.assertEqual(status["error"], "")
        self.assertEqual((status["armed_loop_wraps"], status["loop_state"]), (1, "looping"))
        self.assertAlmostEqual(status["position"], cue, delta=0.005 + self.frames / self.rate)
        self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.001)
        self.assertAlmostEqual(status["playback_speed"], 1, delta=0.005)

    def test_repeated_off_phase_cue_jumps_do_not_pull_sync_speed(self):
        cue = 1.25
        deck = self.deck([self.percussion("cue-stabs")], bpm_hint=120, sync=True,
                         play=True, position=3.7, cue=cue, phase_offset=0.125)
        plugin, _ = deck
        status = plugin.deck_status()
        bpm = status["bpm"]
        source_beat = (status["position"] - status["beat_offset"]) * bpm / 60
        self.clock([deck], bpm * 1.05, beat=source_beat - status["phase_offset"])
        self.render([deck], 0.15)
        for delay in (0.11, 0.18, 0.09):
            self.render([deck], delay)
            plugin.deck_command("cue_jump")
            if delay == 0.11:
                before = plugin.deck_status()["position"]
                self.render([deck], 0.05)
                waiting = plugin.deck_status()
                self.assertTrue(waiting["loading"])
                self.assertGreater(waiting["position"], before)
            status = self.settle_request(deck)
            self.assertTrue(status["play"])
            self.assertAlmostEqual(status["position"], cue, delta=0.03)
            self.render([deck], 0.032)
            status = plugin.deck_status()
            self.assertAlmostEqual(status["playback_speed"], 1.05, delta=0.005)
            self.assertAlmostEqual(status["beat_phase_error"], 0, delta=0.003)
            self.assertEqual(status["phase_offset"], 0.125)

    def test_synced_loop_trace_captures_both_sides_of_wrap(self):
        deck = self.deck([self.percussion("traced-loop")], bpm_hint=120, sync=True,
                         play=True, position=3.2, loop_state="looping", loop_bars=1,
                         active_loop_bars=1, loop_start=1.25)
        plugin, _ = deck
        status = plugin.deck_status()
        bpm = status["bpm"]
        self.clock([deck], bpm, beat=(status["position"] - status["beat_offset"]) * bpm / 60)
        with tempfile.TemporaryFile() as capture:
            saved = os.dup(2)
            try:
                os.dup2(capture.fileno(), 2)
                self.render([deck], 0.125)
                current = plugin.deck_status()
                self.assertEqual(current["armed_loop_wraps"], 1)
                source_beat = (current["position"] - current["beat_offset"]) * bpm / 60
                # Step the shared clock after the wrap, not at the source jump.
                self.clock([deck], bpm, beat=source_beat - 0.35)
                self.render([deck], 0.4)
                deadline = time.monotonic() + 1
                while True:
                    text = os.pread(capture.fileno(), 8192, 0).decode()
                    line = next((line for line in text.splitlines(keepends=True)
                                 if line.startswith("deck-loop-wrap ") and line.endswith("\n")), None)
                    if line is not None:
                        break
                    self.assertLess(time.monotonic(), deadline, text)
                    time.sleep(0.001)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
        fields = dict(field.split("=") for field in line.split()[1:])
        self.assertEqual((fields["wrap"], fields["wait_frames"], fields["sync"]), ("1", "0", "1"))
        values = {name: float(value) for name, value in fields.items()}
        self.assertAlmostEqual(values["source_beat_before"] - values["source_beat_after"], 4, places=7)
        self.assertAlmostEqual(values["clock_beat_after"] - values["clock_beat_before"],
                               bpm / (60 * self.rate), places=7)
        self.assertAlmostEqual(values["phase_error_after"],
                               math.remainder(values["clock_beat_after"] - values["source_beat_after"], 1),
                               places=7)
        self.assertAlmostEqual(values["speed_after"], values["speed_before"], places=4)
        self.assertEqual(values["after_frames"], round(0.35 * self.rate))
        self.assertEqual(values["after_buffer_frames"], 0)
        self.assertGreater(abs(values["after_peak_clock_step_error"]), 0.1)
        self.assertGreater(abs(values["after_peak_phase_error"]), 0.1)
        self.assertGreater(values["after_peak_phase_ms"], 0)
        self.assertLess(values["after_min_speed"], values["speed_after"] - 0.02)

    def test_restored_armed_loop_waits_for_shared_clock(self):
        deck = self.deck([self.percussion("restored-armed")], bpm_hint=120, sync=False,
                         play=True, loop_bars=1, loop_state="armed")
        self.render([deck], 0.2)
        self.assertEqual(deck[0].deck_status()["loop_state"], "armed")
        self.clock([deck], 120, beat=3.5)
        self.render([deck], 0.4)
        status = deck[0].deck_status()
        self.assertEqual(status["loop_state"], "looping")
        self.assertAlmostEqual(status["loop_start"], 0.45, delta=0.04)

    def test_filter_defaults_on_and_fallback_restores_state_without_autoplay(self):
        paths = [self.root / "missing.wav", self.percussion("silent", bpm=0),
                 self.percussion("ready")]
        songs = {"2": dict(position=2, cue=0.5, pitch=3, phase_offset=0.125, sync=False, play=True)}
        plugin, runner = self.deck(paths, bpm_hint=120, song_states=songs, play=True)
        status = plugin.deck_status()
        self.assertTrue(status["sync_filter"])
        self.assertEqual((status["index"], status["requested_index"], status["track_id"]), (3, 3, "2"))
        self.assertEqual(plugin.parameter("index")["range"], (1, 3))
        self.assertEqual((status["position"], status["cue"], status["pitch"], status["phase_offset"]),
                         (2, 0.5, 3, 0.125))
        self.assertFalse(status["play"])
        self.assertFalse(status["sync"])
        self.assertEqual(status["song_bpms"]["0"], 0)
        self.assertEqual(status["song_bpms"]["1"], 0)
        self.assertGreater(status["song_bpms"]["2"], 0)
        np.testing.assert_array_equal(runner.render_once(), 0)

    def test_initial_filter_wraps_without_reordering_entries(self):
        paths = [self.percussion("ready"), self.percussion("silent", bpm=0),
                 self.root / "missing.wav"]
        plugin, _ = self.deck(paths, initial_track=2)
        self.assertEqual(plugin.deck_status()["index"], 1)
        self.assertEqual(set(plugin.deck_status()["song_states"]), {"0", "1", "2"})
        self.assertEqual(plugin.parameter("index")["range"], (1, 3))

    def test_no_sync_ready_entries_fail_even_with_hint_but_optout_loads(self):
        path = self.percussion("silent", bpm=0)
        for paths in ([path], [self.root / "missing.wav", path]):
            with self.subTest(paths=paths):
                with self.assertRaisesRegex(RuntimeError, "No sync-ready playlist entries"):
                    self.deck(paths, bpm_hint=120)
        plugin, _ = self.deck([path], bpm_hint=120, sync_filter=False)
        self.assertFalse(plugin.deck_status()["sync_filter"])
        self.assertEqual(plugin.deck_status()["bpm"], 0)

    def test_sync_filter_requires_strict_boolean_on_load_and_update(self):
        path = self.percussion("ready")
        plugin, _ = self.deck([path], play=True)
        for value in (None, 0, 1, "true", "false", [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "sync_filter.*boolean"):
                    self.deck([path], sync_filter=value)
                before = plugin.deck_status()
                with self.assertRaisesRegex(ValueError, "sync_filter.*boolean"):
                    plugin.update_deck_catalog(json.dumps(self.catalog([path], sync_filter=value)))
                self.assertEqual(plugin.deck_status(), before)

    def test_filtered_explicit_selection_rejects_unreliable_and_unreadable_without_stopping(self):
        paths = [self.percussion("ready"), self.percussion("silent", bpm=0),
                 self.root / "missing.wav", self.percussion("other", bpm=100)]
        deck = self.deck(paths, play=True)
        plugin, runner = deck
        plugin.set_parameter("sync", False)
        for index in (2, 3):
            before = plugin.deck_status()
            plugin.set_parameter("index", index)
            status = self.settle_request(deck)
            self.assertEqual((status["index"], status["track_id"]), (1, "0"))
            self.assertEqual(status["requested_index"], index)
            self.assertTrue(status["play"])
            self.assertTrue(status["error"])
            self.assertGreaterEqual(status["position"], before["position"])
            self.assertEqual(status["song_states"][str(index - 1)]["position"], 0)
        analyzed = self.settle_analysis(plugin)
        self.assertEqual(analyzed["index"], 1)
        self.assertTrue(analyzed["play"])
        plugin.set_parameter("index", 4)
        status = self.settle_request(deck)
        self.assertEqual(status["index"], 4)
        self.assertFalse(status["play"])
        self.assertEqual(status["error"], "")
        plugin.deck_command("seek", 1.5)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 1.5)
        plugin.deck_command("cue_set")
        plugin.set_parameter("sync", False)
        plugin.set_parameter("play", True)
        runner.render_once()
        self.assertTrue(plugin.deck_status()["play"])
        plugin.deck_command("cue")
        self.assertAlmostEqual(self.settle_request(deck)["position"], 1.5)
        plugin.deck_command("restore", 2)
        self.assertAlmostEqual(self.settle_request(deck)["position"], 2)

    def test_grid_cycle_edits_paused_song_after_failed_selection(self):
        deck = self.deck([self.percussion("ready", seconds=16), self.root / "missing.wav"], position=4)
        plugin, _ = deck
        plugin.set_parameter("index", 2)
        failed = self.settle_request(deck)
        self.assertTrue(failed["error"])
        self.assertEqual((failed["track_id"], failed["requested_track_id"]), ("0", "1"))

        self.assertIs(plugin.deck_command("grid_cycle"), True)
        corrected = self.settle_request(deck)
        self.assertEqual((corrected["track_id"], corrected["requested_track_id"]), ("0", "0"))
        self.assertEqual((corrected["error"], corrected["play"], corrected["position"]), ("", False, 4))
        self.assertEqual((corrected["grid_octave"], corrected["bpm"]), (1, 2 * failed["bpm"]))

    def test_enabling_filter_falls_back_paused_and_disabling_restores_manual_selection(self):
        paths = [self.percussion("silent", bpm=0), self.percussion("ready")]
        songs = {"1": dict(position=2, cue=0.5, play=True)}
        deck = self.deck(paths, sync_filter=False, song_states=songs, play=True)
        plugin, _ = deck
        plugin.update_deck_catalog(json.dumps(self.catalog(paths)))
        status = plugin.deck_status()
        self.assertTrue(status["sync_filter"])
        self.assertEqual((status["index"], status["position"], status["cue"], status["play"]),
                         (2, 2, 0.5, False))
        plugin.update_deck_catalog(json.dumps(self.catalog(paths, sync_filter=False)))
        self.assertFalse(plugin.deck_status()["sync_filter"])
        plugin.set_parameter("index", 1)
        status = self.settle_request(deck)
        self.assertEqual(status["index"], 1)
        self.assertEqual(status["bpm"], 0)
        self.assertTrue(status["play"])

    def test_filter_catalog_removal_skips_unavailable_and_preserves_original_ordinals(self):
        paths = [self.percussion("first"), self.percussion("silent", bpm=0),
                 self.root / "missing.wav", self.percussion("last", bpm=100)]
        plugin, _ = self.deck(paths, play=True, song_states={"3": dict(position=2, play=True)})
        catalog = self.catalog(paths)
        catalog["tracks"] = catalog["tracks"][1:]
        plugin.update_deck_catalog(json.dumps(catalog))
        status = plugin.deck_status()
        self.assertEqual((status["track_id"], status["index"], status["position"], status["play"]),
                         ("3", 3, 2, False))
        self.assertEqual(set(status["song_bpms"]), {"1", "2", "3"})

    def test_failed_filter_replacements_preserve_current_source_and_playback(self):
        paths = [self.percussion("ready"), self.percussion("silent", bpm=0)]
        plugin, runner = self.deck(paths, play=True)
        self.render([(plugin, runner)], 0.1)
        catalog = self.catalog(paths)
        catalog["tracks"] = catalog["tracks"][1:]
        for replacement in (catalog, {**catalog, "id": "different-bank"}):
            before = plugin.deck_status()
            with self.assertRaisesRegex(RuntimeError, "No sync-ready playlist entries"):
                plugin.update_deck_catalog(json.dumps(replacement))
            after = plugin.deck_status()
            for key in ("bank_id", "track_id", "index", "position", "song_states", "play", "sync_filter", "bpm"):
                self.assertEqual(after[key], before[key], key)
            self.assertEqual(plugin.parameter("index")["range"], (1, 2))
        runner.render_once()
        self.assertTrue(plugin.deck_status()["play"])

    def test_failed_filter_enable_preserves_optout_and_manual_playback(self):
        path = self.percussion("silent", bpm=0)
        plugin, _ = self.deck([path], sync_filter=False, play=True)
        with self.assertRaisesRegex(RuntimeError, "No sync-ready playlist entries"):
            plugin.update_deck_catalog(json.dumps(self.catalog([path])))
        status = plugin.deck_status()
        self.assertFalse(status["sync_filter"])
        self.assertTrue(status["play"])
        self.assertEqual(status["index"], 1)

    def test_filtered_reanalysis_publishes_lost_grid_without_switching_active_entry(self):
        path = self.percussion("changing")
        deck = self.deck([path], play=True)
        plugin, _ = deck
        before = plugin.deck_status()
        self.percussion("changing", bpm=0)
        plugin.deck_command("reanalyze")
        self.assertFalse(plugin.deck_status()["play"])
        after = self.settle_request(deck)
        self.assertEqual(after["error"], "")
        self.assertFalse(after["play"])
        self.assertEqual(after["index"], before["index"])
        self.assertEqual(after["bpm"], 0)
        self.assertEqual(after["song_bpms"]["0"], 0)
        plugin.set_parameter("play", True)
        self.assertTrue(plugin.deck_status()["play"])
        plugin.deck_command("seek", 1)
        sought = self.settle_request(deck)
        self.assertEqual(sought["error"], "")
        self.assertTrue(sought["play"])
        self.assertGreaterEqual(sought["position"], 1)

    def test_filtered_hint_change_rejects_lost_grid_and_preserves_active_source(self):
        path = self.percussion("changing")
        plugin, _ = self.deck([path], play=True)
        before = plugin.deck_status()
        self.percussion("changing", bpm=0)
        with self.assertRaisesRegex(RuntimeError, "No sync-ready playlist entries"):
            plugin.update_deck_catalog(json.dumps(self.catalog([path], bpm_hint=120)))
        after = plugin.deck_status()
        for key in ("track_id", "position", "play", "bpm", "song_states", "sync_filter"):
            self.assertEqual(after[key], before[key], key)

    def test_unvisited_playlist_bpms_complete_without_render_or_selection(self):
        paths = [self.percussion(f"background-{bpm}", bpm=bpm) for bpm in (120, 90, 150)]
        plugin, _ = self.deck(paths, cue=0.25, pitch=2, phase_offset=0.125)
        before = plugin.deck_status()
        self.assertEqual(set(before["song_bpms"]), {"0", "1", "2"})
        after = self.settle_analysis(plugin)
        for track_id, bpm in zip(("0", "1", "2"), (120, 90, 150)):
            self.assertAlmostEqual(after["song_bpms"][track_id], bpm, delta=0.15)
        self.assertEqual(after["analyzing_track_id"], "")
        for key in ("track_id", "requested_track_id", "request_id", "index", "position",
                    "cue", "pitch", "phase_offset", "play", "bpm", "song_states"):
            self.assertEqual(after[key], before[key], key)
        self.assertTrue(after["ready"])
        self.assertFalse(after["loading"])
        self.assertEqual(after["error"], "")

    def test_unvisited_entries_with_same_source_keep_independent_hints(self):
        path = self.groove(166, "two-step")
        plugin, _ = self.deck([path, path, path], bpm_hint=83)
        entries = [{"id": str(i), "title": path.stem, "path": str(path)} for i in range(3)]
        entries[0]["bpm_hint"] = 83
        entries[1]["bpm_hint"] = 174
        plugin.update_deck_catalog(json.dumps({
            "id": "sync-bank", "bank_path": str(self.root / "bank.json"), "tracks": entries,
        }))
        status = self.settle_analysis(plugin)
        for track_id, bpm in (("0", 83), ("1", 166), ("2", 166)):
            self.assertAlmostEqual(status["song_bpms"][track_id], bpm, delta=0.2)
        self.assertEqual(status["track_id"], "0")
        self.assertAlmostEqual(status["bpm"], 83, delta=0.2)
        self.assertFalse(status["play"])

    def pulse_times(self, audio):
        indices = np.flatnonzero(np.abs(audio) > 0.08)
        self.assertGreater(len(indices), 0)
        starts = indices[np.r_[True, np.diff(indices) > self.rate * 0.15]]
        return starts / self.rate

    def test_detects_generated_bpm_and_offset_without_starting(self):
        for bpm, offset in ((90, 0.281), (120, 0.137), (123, 0.193), (150, 0.071)):
            with self.subTest(bpm=bpm):
                plugin, _ = self.deck([self.percussion(str(bpm), bpm, offset)])
                status = plugin.deck_status()
                self.assertAlmostEqual(status["bpm"], bpm, delta=0.15)
                # QM novelty advances at 11.6 ms; the constant fit removes tempo
                # drift, but instrument-dependent onset phase retains that scale.
                self.assertLess(abs(math.remainder(status["beat_offset"] - offset, 60 / bpm)), 0.015)
                self.assertGreater(status["beat_confidence"], 0.65)
                self.assertTrue(status["sync"])
                self.assertFalse(status["sync_active"])
                self.assertFalse(status["play"])
                self.assertEqual(plugin.parameter("sync")["kind"], "bool")

    def test_whole_track_grid_after_seventy_five_second_beatless_intro(self):
        plugin, _ = self.deck([self.percussion("long-intro", bpm=120, offset=0.137,
                                               intro=75, seconds=115)])
        status = plugin.deck_status()
        self.assertAlmostEqual(status["bpm"], 120, delta=0.15)
        self.assertLess(abs(math.remainder(status["beat_offset"] - 0.137, 0.5)), 0.015)
        self.assertGreater(status["beat_confidence"], 0.65)
        self.assertFalse(status["play"])

    def test_grid_and_rendered_sync_are_independent_of_source_sample_rate(self):
        decks = []
        for rate in (16000, 44100, 48000, 96000):
            deck = self.deck([self.percussion(f"source-{rate}", bpm=123, offset=0.193, rate=rate)])
            status = deck[0].deck_status()
            self.assertAlmostEqual(status["bpm"], 123, delta=0.15)
            self.assertLess(abs(math.remainder(status["beat_offset"] - 0.193, 60 / 123)), 0.015)
            self.assertGreater(status["beat_confidence"], 0.65)
            decks.append(deck)
        self.clock(decks, 120)
        for plugin, _ in decks:
            plugin.set_parameter("play", True)
        self.render(decks, 8)
        rendered = self.render(decks, 3)
        reference = self.pulse_times(rendered[0])
        for (plugin, _), audio in zip(decks[1:], rendered[1:]):
            status = plugin.deck_status()
            self.assertTrue(status["sync_active"], status)
            self.assertAlmostEqual(status["bpm"] * status["playback_speed"], 120, delta=0.3)
            pulses = self.pulse_times(audio)
            np.testing.assert_allclose(np.diff(pulses), 0.5, atol=0.012)
            for pulse in reference[1:-1]:
                self.assertLess(float(np.min(np.abs(pulses - pulse))), 0.018)

    def groove(self, bpm, rhythm):
        seconds = 40
        audio = np.zeros(seconds * self.rate)
        rng = np.random.default_rng(192)
        t = np.arange(int(0.08 * self.rate)) / self.rate
        kick = 0.7 * np.exp(-t * 45) * np.sin(2 * math.pi * 75 * t)
        snare = 0.35 * rng.standard_normal(len(t)) * np.exp(-t * 70)
        hat = 0.025 * rng.standard_normal(len(t)) * np.exp(-t * 250)
        period = 60 / bpm
        for bar in np.arange(0.137, seconds - 4 * period, 4 * period):
            events = [(0, kick), (2.5 if rhythm == "two-step" else 2, kick),
                      (1, snare), (3, snare)]
            spacing = 0.25 if rhythm == "sixteenth" else 0.5
            events += [(beat, hat) for beat in np.arange(0, 4, spacing)]
            for beat, pulse in events:
                start = round((bar + beat * period) * self.rate)
                audio[start:start + len(pulse)] += pulse
        path = self.root / f"{rhythm}-{bpm}.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(self.rate)
            output.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
        return path

    def test_two_step_breaks_choose_full_tempo_without_doubling_slow_grooves(self):
        for bpm, rhythm in ((166, "two-step"), (174, "two-step"),
                            (83, "eighth"), (83, "sixteenth")):
            with self.subTest(bpm=bpm, rhythm=rhythm):
                period = 60 / bpm
                path = self.groove(bpm, rhythm)
                deck = self.deck([path])
                plugin, _ = deck
                status = plugin.deck_status()
                self.assertAlmostEqual(status["bpm"], bpm, delta=0.2, msg=status)
                self.assertGreaterEqual(status["beat_confidence"], 0.65)
                if rhythm == "two-step":
                    # Snare-anchored phase must still land on the full-time grid.
                    self.assertLess(abs(math.remainder(status["beat_offset"] - 0.137, period)), 0.025)
                    self.clock([deck], bpm)
                    plugin.set_parameter("play", True)
                    self.render([deck], 3)
                    status = plugin.deck_status()
                    self.assertTrue(status["sync_active"], status)
                    self.assertAlmostEqual(status["playback_speed"], 1, delta=0.01)

    def test_hint_selects_octave_without_forcing_tempo_on_same_two_step_audio(self):
        path = self.groove(166, "two-step")
        for hint, expected in ((174, 166), (83, 83), (None, 166)):
            with self.subTest(hint=hint):
                deck = self.deck([path], bpm_hint=hint)
                plugin, _ = deck
                status = plugin.deck_status()
                self.assertAlmostEqual(status["bpm"], expected, delta=0.2, msg=status)
                self.assertGreaterEqual(status["beat_confidence"], 0.65)
                period = 60 / expected
                self.assertGreaterEqual(status["beat_offset"], 0)
                self.assertLess(status["beat_offset"], period)
                # Either kick/snare phase is coherent with the original 166 grid.
                self.assertLess(abs(math.remainder(status["beat_offset"] - 0.137, 60 / 166)), 0.025)
                # Start the shared clock on this source grid: octave selection
                # must not be confused with settling an unrelated phase offset.
                self.clock([deck], expected, beat=-status["beat_offset"] / period)
                plugin.set_parameter("play", True)
                self.render([deck], 3)
                status = plugin.deck_status()
                self.assertTrue(status["sync_active"], status)
                self.assertAlmostEqual(status["playback_speed"], 1, delta=0.01)

    def test_loop_return_after_catalog_analysis_uses_the_new_grid(self):
        path = self.groove(166, "two-step")
        deck = self.deck([path], bpm_hint=83, position=1, loop_state="looping",
                         loop_start=1, loop_bars=0.25, active_loop_bars=0.25)
        plugin, runner = deck
        self.assertAlmostEqual(plugin.deck_status()["bpm"], 83, delta=0.2)
        # The uncached hint triggers analysis while the old loop remains
        # eligible for read-ahead at exactly the same track and anchor.
        plugin.update_deck_catalog(json.dumps(self.catalog([path], bpm_hint=174)))
        bpm = plugin.deck_status()["bpm"]
        self.assertAlmostEqual(bpm, 166, delta=0.2)
        plugin.set_parameter("play", True)
        deadline = time.monotonic() + 5
        while not plugin.deck_status()["armed_loop_wraps"]:
            self.assertLess(time.monotonic(), deadline, plugin.deck_status())
            runner.render_once()
            time.sleep(0.001)

        # The paused tempo match uses the actual reader, not the last BPM
        # published to status. An old return would play at twice the speed.
        plugin.set_parameter("play", False)
        self.clock([deck], bpm)
        runner.render_once()
        status = plugin.deck_status()
        self.assertTrue(status["sync_active"])
        self.assertAlmostEqual(status["playback_speed"], 1)

    def test_catalog_hint_change_refreshes_active_and_inactive_grids(self):
        path = self.groove(166, "two-step")
        plugin, runner = self.deck([path, path], bpm_hint=83)
        plugin.set_parameter("index", 2)
        self.settle_request((plugin, runner))
        plugin.set_parameter("index", 1)
        self.settle_request((plugin, runner))
        plugin.set_parameter("sync", False)
        plugin.set_parameter("pitch", 2.5)
        plugin.set_parameter("phase_offset", 0.125)
        plugin.set_parameter("nudge", 0.2)
        plugin.deck_command("seek", 2)
        self.settle_request((plugin, runner))
        plugin.deck_command("cue_set")
        plugin.set_parameter("play", True)
        before = plugin.deck_status()
        for hint, expected in ((174, 166), (83, 83), (None, 166)):
            with self.subTest(hint=hint):
                entries = [{"id": str(i), "title": path.stem, "path": str(path)} for i in range(2)]
                if hint is not None:
                    for entry in entries:
                        entry["bpm_hint"] = hint
                catalog = {"id": "sync-bank", "bank_path": str(self.root / "bank.json"), "tracks": entries}
                plugin.update_deck_catalog(json.dumps(catalog))
                after = plugin.deck_status()
                self.assertAlmostEqual(after["bpm"], expected, delta=0.2)
                for key in ("position", "cue", "pitch", "phase_offset", "nudge", "sync", "play"):
                    self.assertEqual(after[key], before[key], key)
                analyzed = self.settle_analysis(plugin)
                for bpm in analyzed["song_bpms"].values():
                    self.assertAlmostEqual(bpm, expected, delta=0.2)
                plugin.set_parameter("index", 2)
                inactive = self.settle_request((plugin, runner))
                self.assertAlmostEqual(inactive["bpm"], expected, delta=0.2)
                plugin.set_parameter("index", 1)
                before = self.settle_request((plugin, runner))
                self.assertAlmostEqual(before["bpm"], expected, delta=0.2)

    def test_kick_grid_survives_eighth_note_hats_and_drives_sync(self):
        for hat_level in (0.1, 0.3, 0.6):
            with self.subTest(hat_level=hat_level):
                seconds = 24
                audio = np.zeros(seconds * self.rate)
                kick_time = np.arange(int(0.12 * self.rate)) / self.rate
                kick = 0.45 * np.exp(-kick_time * 35) * np.sin(2 * math.pi * 65 * kick_time)
                hat_time = np.arange(int(0.04 * self.rate)) / self.rate
                noise = np.random.default_rng(42).standard_normal(len(hat_time))
                hat = hat_level * np.r_[noise[0], np.diff(noise)] * np.exp(-hat_time * 150)
                for spacing, pulse in ((0.5, kick), (0.25, hat)):
                    for beat in np.arange(0.137, seconds - 0.12, spacing):
                        start = round(beat * self.rate)
                        audio[start:start + len(pulse)] += pulse
                path = self.root / f"kick-hats-{hat_level}.wav"
                with wave.open(str(path), "wb") as output:
                    output.setnchannels(1)
                    output.setsampwidth(2)
                    output.setframerate(self.rate)
                    output.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
                deck = self.deck([path])
                plugin, _ = deck
                status = plugin.deck_status()
                self.assertAlmostEqual(status["bpm"], 120, delta=0.15)
                self.assertGreater(status["beat_confidence"], 0.65)
                self.assertLess(abs(math.remainder(status["beat_offset"] - 0.137, 0.5)), 0.03)
                self.clock([deck], 126)
                plugin.set_parameter("play", True)
                self.render([deck], 8)
                status = plugin.deck_status()
                self.assertTrue(status["sync_active"], status)
                self.assertEqual(status["sync_error"], "")
                self.assertAlmostEqual(status["bpm"] * status["playback_speed"], 126, delta=0.3)
                self.assertLess(abs(status["beat_phase_error"]), 0.015)

    def test_competing_regions_accept_only_same_tempo_half_beat_alternatives(self):
        for name, second_bpm, phase_shift, accepted in (
            ("half-beat", 120, 0.25, True),
            ("near-half-beat", 120, 0.244, True),
            ("quarter-beat", 120, 0.125, False),
            ("different-tempo", 130, 0.25, False),
        ):
            with self.subTest(name=name):
                audio = np.zeros(self.rate * 160)
                t = np.arange(round(0.025 * self.rate)) / self.rate
                pulse = 0.7 * np.exp(-t * 180) * np.cos(2 * math.pi * 800 * t)
                # Two stable sections separated by a breakdown. The first
                # contains the longest region and anchors the output phase.
                for start, end, bpm, offset in (
                    (0, 70, 120, 0.137),
                    (85, 160, second_bpm, 0.137 + phase_shift),
                ):
                    for beat in np.arange(start + offset, end - 0.025, 60 / bpm):
                        begin = round(beat * self.rate)
                        audio[begin:begin + len(pulse)] += pulse
                path = self.root / f"{name}.wav"
                with wave.open(str(path), "wb") as output:
                    output.setnchannels(1)
                    output.setsampwidth(2)
                    output.setframerate(self.rate)
                    output.writeframes((audio * 32767).astype("<i2").tobytes())
                deck = self.deck([path], sync_filter=accepted)
                plugin, _ = deck
                status = plugin.deck_status()
                if not accepted:
                    self.assertEqual(status["bpm"], 0, status)
                    self.assertIn("No reliable beat grid", status["sync_error"])
                    continue
                self.assertAlmostEqual(status["bpm"], 120, delta=0.15)
                self.assertGreaterEqual(status["beat_confidence"], 0.65)
                # Do not average the phase groups into an unsupported
                # quarter-beat grid, or silently double the detected BPM.
                self.assertLess(abs(math.remainder(status["beat_offset"] - 0.137, 0.5)), 0.015)
                self.clock([deck], 126)
                plugin.set_parameter("play", True)
                self.render([deck], 4)  # Let the phase-lock speed correction settle.
                rendered = self.render([deck], 4)[0]
                self.assertTrue(plugin.deck_status()["sync_active"])
                self.assertEqual(plugin.deck_status()["sync_error"], "")
                np.testing.assert_allclose(np.diff(self.pulse_times(rendered)), 60 / 126, atol=0.012)

    def test_analysis_diagnostics_identify_selected_and_background_songs(self):
        song = self.percussion('live "take"')
        silent = self.percussion("quiet intro", bpm=0, seconds=2)
        with tempfile.TemporaryFile() as capture:
            saved = os.dup(2)
            try:
                os.dup2(capture.fileno(), 2)
                plugin, _ = self.deck([song, silent])
                self.settle_analysis(plugin)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            capture.seek(0)
            log = capture.read().decode()

        def sources(kind):
            prefix = f"{kind} source="
            return {json.JSONDecoder().raw_decode(line[len(prefix):])[0]
                    for line in log.splitlines() if line.startswith(prefix)}

        self.assertEqual(sources("beat-analysis"), {str(song), str(silent)})
        self.assertEqual(sources("beat-analysis-region"), {str(song)})

    def test_sustained_bass_and_aperiodic_noise_do_not_invent_a_grid(self):
        time_axis = np.arange(24 * self.rate) / self.rate
        audio = (0.2 * np.sin(2 * math.pi * 65 * time_axis)
                 + 0.02 * np.random.default_rng(17).standard_normal(len(time_axis)))
        path = self.root / "bass-without-beats.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(self.rate)
            output.writeframes((audio * 32767).astype("<i2").tobytes())
        plugin, _ = self.deck([path], sync_filter=False)
        status = plugin.deck_status()
        self.assertEqual(status["bpm"], 0)
        self.assertEqual(status["beat_confidence"], 0)
        self.assertFalse(status["sync_active"])
        self.assertIn("No reliable beat grid", status["sync_error"])

    def test_synced_play_waits_for_cue_phase_and_starts_at_matched_speed(self):
        path = self.percussion("quantized-launch", bpm=100)
        for fraction, phase_offset in ((0, 0), (0.375, 0.125)):
            with self.subTest(fraction=fraction):
                deck = self.deck([path], phase_offset=phase_offset)
                plugin, runner = deck
                status = plugin.deck_status()
                tempo = 125
                speed = tempo / status["bpm"]
                position = status["beat_offset"] + (2 + fraction) * 60 / status["bpm"]
                plugin.deck_command("seek", position)
                frozen = self.settle_request(deck)["position"]
                self.assertAlmostEqual(frozen, position)
                position = frozen

                def arm():
                    self.clock([deck], tempo, beat=2 + fraction - phase_offset - 0.5)
                    if fraction:
                        plugin.deck_command("play_toggle")
                    else:
                        plugin.set_parameter("play", True)

                arm()
                for _ in range(6):
                    np.testing.assert_array_equal(runner.render_once(), 0)
                    self.assertEqual(plugin.deck_status()["position"], position)
                if fraction:
                    plugin.deck_command("play_toggle")
                    np.testing.assert_array_equal(self.render([deck], 0.6)[0], 0)
                    self.assertEqual(plugin.deck_status()["position"], position)
                    arm()
                for _ in range(26):
                    runner.render_once()
                    status = plugin.deck_status()
                    if status["position"] > position:
                        break
                self.assertGreater(status["position"], position)
                self.assertLessEqual(status["position"] - position, speed * self.frames / self.rate + 1e-5)
                self.assertAlmostEqual(status["playback_speed"], speed, delta=0.002)
                self.assertLess(abs(status["beat_phase_error"]), 0.001)

    def test_two_different_tempos_converge_in_audio_and_follow_tempo_change(self):
        decks = [self.deck([self.percussion("slow", 90, 0.281)]),
                 self.deck([self.percussion("fast", 150, 0.071)])]
        self.clock(decks, 120)
        for plugin, _ in decks:
            plugin.set_parameter("play", True)
        self.render(decks, 8)
        audio = self.render(decks, 4)
        pulses = [self.pulse_times(samples) for samples in audio]
        for (plugin, _), times in zip(decks, pulses):
            status = plugin.deck_status()
            self.assertTrue(status["sync_active"], status)
            self.assertEqual(status["sync_error"], "")
            self.assertAlmostEqual(status["bpm"] * status["playback_speed"], 120, delta=0.3)
            self.assertLess(abs(status["beat_phase_error"]), 0.01)
            self.assertGreater(len(times), 5)
            np.testing.assert_allclose(np.diff(times), 0.5, atol=0.012)
        for pulse in pulses[0][1:-1]:
            self.assertLess(float(np.min(np.abs(pulses[1] - pulse))), 0.018)
        self.clock(decks, 135, beat=24)
        self.render(decks, 1.8)
        for plugin, _ in decks:
            self.assertLess(abs(plugin.deck_status()["beat_phase_error"]), 0.01)
        self.render(decks, 0.5)
        for plugin, _ in decks:
            status = plugin.deck_status()
            self.assertAlmostEqual(status["bpm"] * status["playback_speed"], 135, delta=0.3)

    def test_delayed_clock_delivery_does_not_pull_decks_apart(self):
        path = self.percussion("delayed-clock")
        decks = [self.deck([path]), self.deck([path])]
        self.clock(decks, 120)
        for plugin, _ in decks:
            plugin.set_parameter("play", True)
        self.render(decks, 8)
        sampled_at = time.monotonic()
        decks[0][0].set_deck_clock(120, 16, sampled_at)
        # Model a backed-up worker queue, retaining the original sampled beat.
        time.sleep(0.08)
        decks[1][0].set_deck_clock(120, 16, sampled_at)
        audio = self.render(decks, 3)
        positions = [plugin.deck_status()["position"] for plugin, _ in decks]
        self.assertLess(abs(positions[0] - positions[1]), 0.012)
        pulses = [self.pulse_times(samples) for samples in audio]
        for pulse in pulses[0][1:-1]:
            self.assertLess(float(np.min(np.abs(pulses[1] - pulse))), 0.012)

    def test_steady_clock_refresh_keeps_sample_phase_during_bursty_rendering(self):
        plugin, runner = self.deck([self.percussion("bursty-clock")], play=True)
        status = plugin.deck_status()
        bpm = status["bpm"]
        beat = -status["beat_offset"] * bpm / 60
        sampled_at = time.monotonic()
        plugin.set_deck_clock(bpm, beat, sampled_at)
        # Render a short burst ahead of wall time, as when a worker catches up.
        # Keep it under the discontinuity threshold used for offline rendering.
        for _ in range(4):
            runner.render_once()
        before = plugin.deck_status()
        refreshed_at = time.monotonic()
        plugin.set_deck_clock(bpm, beat + (refreshed_at - sampled_at) * bpm / 60, refreshed_at)
        runner.render_once()
        after = plugin.deck_status()
        self.assertTrue(after["sync_active"])
        self.assertAlmostEqual(after["beat_phase_error"], before["beat_phase_error"], delta=0.015)
        self.assertAlmostEqual(after["playback_speed"], 1, delta=0.015)

    def test_synced_nudge_retains_opposite_acoustic_offsets_without_changing_tempo(self):
        path = self.percussion("phase", seconds=60)
        decks = [self.deck([path]) for _ in range(3)]
        self.clock(decks, 120)
        for plugin, _ in decks:
            plugin.set_parameter("play", True)
        self.render(decks, 8)
        for (plugin, _), direction in zip(decks[1:], (1, -1)):
            plugin.set_parameter("nudge", direction)
        self.render(decks, 4)
        for (plugin, runner), direction in zip(decks[1:], (1, -1)):
            self.assertAlmostEqual(plugin.deck_status()["phase_offset"], direction * 0.16, places=8)
            plugin.set_parameter("nudge", 0)
            retained = plugin.deck_status()["phase_offset"]
            # Render the first release block as well as the long settling tail:
            # a smoothed nudge target must not keep moving the saved correction.
            runner.render_once()
            self.assertEqual(plugin.deck_status()["phase_offset"], retained)
        decks[0][1].render_once()
        self.render(decks, 6)
        audio = self.render(decks, 3)
        reference = self.pulse_times(audio[0])
        for (plugin, _), samples, direction in zip(decks[1:], audio[1:], (1, -1)):
            status = plugin.deck_status()
            self.assertAlmostEqual(status["phase_offset"], direction * 0.16, places=8)
            self.assertAlmostEqual(status["bpm"] * status["playback_speed"], 120, delta=0.3)
            self.assertLess(abs(status["beat_phase_error"]), 0.01)
            pulses = self.pulse_times(samples)
            np.testing.assert_allclose(np.diff(pulses), 0.5, atol=0.012)
            for pulse in reference[1:-1]:
                nearest = pulses[np.argmin(np.abs(pulses - pulse))]
                self.assertAlmostEqual(nearest - pulse, -direction * 0.08, delta=0.012)
        reference_status = decks[0][0].deck_status()
        self.assertEqual(reference_status["phase_offset"], 0)
        self.assertAlmostEqual(reference_status["bpm"] * reference_status["playback_speed"], 120, delta=0.3)

    def test_direct_phase_and_reset_snap_on_beat_with_a_crossfade(self):
        path = self.percussion("direct-phase", seconds=50)
        # Keep percussion on the left for phase checks and a quiet ramp on the
        # right, where any unblended playhead jump would make a visible step.
        with wave.open(str(path), "rb") as source:
            mono = np.frombuffer(source.readframes(source.getnframes()), dtype="<i2")
        ramp = 0.1 * np.clip(np.arange(len(mono)) / self.rate - 11, -5, 7)
        stereo = np.column_stack((mono, ramp * 32767)).astype("<i2")
        with wave.open(str(path), "wb") as output:
            output.setparams((2, 2, self.rate, 0, "NONE", "not compressed"))
            output.writeframes(stereo.tobytes())
        decks = [self.deck([path]), self.deck([path])]
        self.clock(decks, 120)
        for plugin, _ in decks:
            plugin.set_parameter("play", True)
        self.render(decks, 8.125)
        plugin, runner = decks[1]
        for offset in (0.25, -0.20, 0, 0.125):
            with self.subTest(offset=offset):
                before = plugin.deck_status()
                if offset == 0.125:
                    plugin.deck_command("jog", 16)
                elif offset:
                    plugin.set_parameter("phase_offset", offset)
                else:
                    plugin.deck_command("phase_reset")
                after = plugin.deck_status()
                self.assertEqual(after["phase_offset"], offset)
                for key in ("position", "cue", "play", "playback_speed", "request_id"):
                    self.assertEqual(after[key], before[key], key)
                previous, ramp_blocks, jumps = before["position"], [], []
                block_seconds = self.frames / self.rate
                for _ in range(math.ceil(0.52 / block_seconds)):
                    decks[0][1].render_once()
                    ramp_blocks.append(runner.render_once()[:, 1])
                    state = plugin.deck_status()
                    step = state["position"] - previous - block_seconds
                    if abs(step) > 0.03:
                        ref = decks[0][0].deck_status()
                        beat = (ref["position"] - ref["beat_offset"]) * ref["bpm"] / 60
                        self.assertLess(abs(math.remainder(beat, 1)), 0.045)
                        jumps.append(step)
                    previous = state["position"]
                    self.assertAlmostEqual(state["bpm"] * state["playback_speed"], 120, delta=0.35)
                expected = math.remainder(offset - before["phase_offset"], 1) * 0.5
                self.assertEqual(len(jumps), 1)
                self.assertAlmostEqual(jumps[0], expected, delta=0.003)
                self.assertLess(np.max(np.abs(np.diff(np.concatenate(ramp_blocks)))), 0.001)
                self.assertLess(abs(plugin.deck_status()["beat_phase_error"]), 0.01)
                reference, corrected = map(self.pulse_times, self.render(decks, 2))
                status = plugin.deck_status()
                self.assertAlmostEqual(status["bpm"] * status["playback_speed"], 120, delta=0.3)
                for pulse in reference[1:-1]:
                    nearest = corrected[np.argmin(np.abs(corrected - pulse))]
                    self.assertAlmostEqual(nearest - pulse, -offset * 0.5, delta=0.012)

    def test_shared_phase_reset_snaps_without_a_speed_bend(self):
        plugin, runner = self.deck([self.percussion("clock-reset")], play=True)
        status = plugin.deck_status()
        bpm = status["bpm"]
        beat = -status["beat_offset"] * bpm / 60
        sampled_at = time.monotonic()
        plugin.set_deck_clock(bpm, beat, sampled_at)
        for _ in range(4):
            runner.render_once()
        previous = plugin.deck_status()["position"]
        plugin.set_deck_clock(bpm, beat + 0.3, sampled_at)
        jumps = []
        for _ in range(32):
            runner.render_once()
            status = plugin.deck_status()
            step = status["position"] - previous - self.frames / self.rate
            if abs(step) > 0.03:
                jumps.append(step)
            self.assertAlmostEqual(status["playback_speed"], 1, delta=0.006)
            previous = status["position"]
        self.assertEqual(len(jumps), 1)
        self.assertAlmostEqual(jumps[0], 0.3 * 60 / bpm, delta=0.003)
        self.assertLess(abs(status["beat_phase_error"]), 0.01)

    def test_phase_wrap_pause_end_and_sync_toggle_preserve_correction(self):
        path = self.percussion("wrap")
        decks = [self.deck([path], phase_offset=direction * 0.499) for direction in (1, -1)]
        self.clock(decks, 120)
        for (plugin, _), direction in zip(decks, (1, -1)):
            plugin.set_parameter("nudge", direction)
        self.render(decks, 0.4)
        for (plugin, _), direction in zip(decks, (1, -1)):
            self.assertEqual(plugin.deck_status()["phase_offset"], direction * 0.499)
            plugin.set_parameter("play", True)
        self.render(decks, 0.9)
        for (plugin, _), direction in zip(decks, (1, -1)):
            wrapped = direction * plugin.deck_status()["phase_offset"]
            self.assertGreater(wrapped, -0.5)
            self.assertLess(wrapped, -0.46)
            plugin.set_parameter("play", False)
            plugin.set_parameter("sync", False)
        frozen = [plugin.deck_status()["phase_offset"] for plugin, _ in decks]
        self.clock(decks, 130)
        self.render(decks, 0.4)
        for deck, phase in zip(decks, frozen):
            plugin, _ = deck
            self.assertEqual(plugin.deck_status()["phase_offset"], phase)
            plugin.set_parameter("sync", True)
            plugin.deck_command("seek", plugin.deck_status()["duration"])
            self.assertTrue(self.settle_request(deck)["ended"])
            plugin.set_parameter("nudge", 1)
        self.render(decks, 0.4)
        for (plugin, _), phase in zip(decks, frozen):
            self.assertEqual(plugin.deck_status()["phase_offset"], phase)

    def test_silence_and_missing_clock_keep_manual_cursor(self):
        for name, bpm in (("silence", 0), ("no-clock", 120)):
            with self.subTest(name=name):
                deck = self.deck([self.percussion(name, bpm)], sync_filter=bool(bpm))
                plugin, _ = deck
                if not bpm:
                    self.clock([deck], 120)
                    status = plugin.deck_status()
                    self.assertEqual(status["bpm"], 0)
                    self.assertEqual(status["beat_confidence"], 0)
                    self.assertIn("reliable", status["sync_error"])
                plugin.set_parameter("pitch", 8)
                plugin.set_parameter("play", True)
                plugin.set_parameter("nudge", 1)
                self.render([deck], 0.4)
                start = plugin.deck_status()["position"]
                self.assertIs(plugin.deck_command("jog", 16), False)
                audio = self.render([deck], 0.4)[0]
                status = plugin.deck_status()
                self.assertFalse(status["sync_active"])
                self.assertAlmostEqual(status["position"] - start, 0.4 * 1.08 * 1.02, delta=0.0001)
                self.assertEqual(status["phase_offset"], 0)
                if not bpm:
                    np.testing.assert_array_equal(audio, 0)

    def test_disable_sync_restores_pitch_nudge_and_catalog_false(self):
        deck = self.deck([self.percussion("manual")], sync=False)
        plugin, _ = deck
        self.assertFalse(plugin.deck_status()["sync"])
        self.clock([deck], 150)
        plugin.set_parameter("sync", True)
        plugin.set_parameter("play", True)
        self.render([deck], 2)
        self.assertTrue(plugin.deck_status()["sync_active"])
        plugin.set_parameter("sync", False)
        plugin.set_parameter("pitch", -8)
        plugin.set_parameter("nudge", 1)
        self.render([deck], 0.4)
        start = plugin.deck_status()["position"]
        self.render([deck], 0.4)
        status = plugin.deck_status()
        self.assertFalse(status["sync_active"])
        self.assertEqual(status["sync_error"], "")
        self.assertAlmostEqual(status["position"] - start, 0.4 * 0.92 * 1.02, delta=0.0001)
        self.assertEqual(status["phase_offset"], 0)

    def test_paused_sync_matches_tempo_without_chasing_phase(self):
        deck = self.deck([self.percussion("paused-tempo")])
        plugin, runner = deck
        self.clock([deck], 125)
        plugin.set_parameter("play", True)
        self.render([deck], 1)
        position = plugin.deck_status()["position"]
        self.assertGreater(position, 0)
        plugin.set_parameter("play", False)

        for tempo in (125, 130):
            with self.subTest(tempo=tempo):
                if tempo != 125:
                    self.clock([deck], tempo, beat=8.25)
                # Sample the displayed rate throughout a full shared beat.
                for _ in range(math.ceil(60 / tempo * self.rate / self.frames)):
                    runner.render_once()
                    status = plugin.deck_status()
                    self.assertEqual(status["position"], position)
                    self.assertAlmostEqual(status["bpm"] * status["playback_speed"], tempo)

    def test_pause_seek_and_selection_reacquire_grid_phase(self):
        deck = self.deck([self.percussion("first", 120), self.percussion("second", 100, 0.21)])
        plugin, _ = deck
        self.clock([deck], 125)
        plugin.set_parameter("play", True)
        self.render([deck], 3)
        plugin.set_parameter("play", False)
        frozen = plugin.deck_status()["position"]
        self.render([deck], 0.4)
        self.assertEqual(plugin.deck_status()["position"], frozen)
        plugin.deck_command("seek", 2.137)
        status = self.settle_request(deck)
        self.assertAlmostEqual(status["position"], 2.137)
        self.assertAlmostEqual(status["bpm"], 120, delta=0.15)
        plugin.set_parameter("play", True)
        self.render([deck], 6)
        self.assertLess(abs(plugin.deck_status()["beat_phase_error"]), 0.015)
        plugin.set_parameter("index", 2)
        status = self.settle_request(deck)
        self.assertEqual(status["track_id"], "1")
        self.assertFalse(status["play"])
        self.assertAlmostEqual(status["bpm"], 100, delta=0.15)
        plugin.set_parameter("play", True)
        self.render([deck], 6)
        self.assertLess(abs(plugin.deck_status()["beat_phase_error"]), 0.015)

    def test_switch_retains_outgoing_live_phase_and_restores_incoming_sync_and_pitch(self):
        songs = {
            "0": dict(position=1, cue=0.2, pitch=-3, sync=True, phase_offset=0.1, play=True),
            "1": dict(position=2, cue=0.4, pitch=8, sync=False, phase_offset=-0.2, play=True),
        }
        deck = self.deck([self.percussion("remember-synced"), self.percussion("remember-manual", 100)],
                         song_states=songs)
        plugin, runner = deck
        self.clock([deck], 120)
        self.render([deck], 0.4)
        plugin.set_parameter("nudge", 1)
        before = plugin.deck_status()
        plugin.set_parameter("index", 2)
        deadline = time.monotonic() + 5
        manual = plugin.deck_status()
        while manual["loading"]:
            self.assertLess(time.monotonic(), deadline, manual)
            block_phase = manual["phase_offset"]
            runner.render_once()
            manual = plugin.deck_status()
            if manual["loading"]:
                time.sleep(0.001)
        remembered = manual["song_states"]["0"]
        # The outgoing ramp continues advancing phase within the commit block.
        # Saving the last published block's phase would lose that correction.
        self.assertGreater(remembered["phase_offset"], block_phase)
        self.assertGreater(remembered["position"], before["position"])
        self.assertTrue(remembered["play"])
        self.assertEqual((manual["sync"], manual["sync_active"], manual["pitch"]), (False, False, 8))
        self.assertAlmostEqual(manual["playback_speed"], 1.08, places=8)
        self.assertEqual((manual["phase_offset"], manual["nudge"]), (-0.2, 0))
        start = manual["position"]
        runner.render_once()
        self.assertAlmostEqual(plugin.deck_status()["position"] - start,
                               self.frames / self.rate * 1.08, places=8)
        plugin.set_parameter("index", 1)
        synced = self.settle_request(deck)
        self.assertTrue(synced["sync"])
        self.assertTrue(synced["sync_active"])
        self.assertTrue(synced["play"])
        self.assertEqual(synced["pitch"], -3)
        self.assertEqual(synced["phase_offset"], remembered["phase_offset"])
        self.assertEqual(synced["nudge"], 0)
        self.assertGreater(synced["position"], remembered["position"])
        self.assertEqual(synced["song_states"]["1"]["phase_offset"], -0.2)
        self.assertFalse(synced["song_states"]["1"]["sync"])
        self.render([deck], 6)
        self.assertLess(abs(plugin.deck_status()["beat_phase_error"]), 0.015)

    def test_playing_jog_uses_current_clock_even_between_render_blocks(self):
        deck = self.deck([self.percussion("jog-clock")], bpm_hint=120, play=True)
        plugin, runner = deck
        bpm = plugin.deck_status()["bpm"]
        self.clock([deck], bpm)
        plugin.deck_command("jog", 16)
        runner.render_once()
        self.assertTrue(plugin.deck_status()["sync_active"])
        self.clock([deck], bpm * 3)
        self.assertIs(plugin.deck_command("jog", -16), False)
        status = plugin.deck_status()
        self.assertEqual(status["phase_offset"], 0.125)
        self.assertEqual(status["song_states"]["0"]["phase_offset"], 0.125)

    def test_unsupported_sync_ratio_is_explicit_and_manual(self):
        deck = self.deck([self.percussion("unsupported")])
        plugin, _ = deck
        self.clock([deck], 400)
        plugin.set_parameter("play", True)
        plugin.set_parameter("nudge", -1)
        self.render([deck], 0.4)
        status = plugin.deck_status()
        self.assertFalse(status["sync_active"])
        self.assertIn("Unsupported sync speed", status["sync_error"])
        self.assertAlmostEqual(status["position"], 0.4 * 0.98 + 0.0002, delta=0.0001)
        self.assertEqual(status["phase_offset"], 0)
        with self.assertRaises(ValueError):
            plugin.set_deck_clock(0, 0, time.monotonic())
