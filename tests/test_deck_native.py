"""Deck playback through the real native TrackRunner, without an audio device."""
import gc
import json
import math
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
import wave

import numpy as np

from vcpi.audio.backend import require_native


class NativeDeckTests(unittest.TestCase):
    default_song = dict(position=0, cue=0, pitch=0, pitch_base=1, sync=True,
                        phase_offset=0, grid_octave=0, play=False)

    def setUp(self):
        self.backend = require_native()
        self.directory = tempfile.TemporaryDirectory(prefix="vcpi-deck-native-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.runners = []
        self.addCleanup(self.close_runners)
        self.serial = 0

    def close_runners(self):
        for runner in self.runners:
            runner.shutdown()
        self.runners.clear()

    def tone(self, name="tone", rate=48000, seconds=4, frequency=1000, stereo=False, bpm=None):
        path = self.root / (name + ".wav")
        phases = np.arange(int(rate * seconds), dtype=np.float64) * (2 * math.pi * frequency / rate)
        left = np.sin(phases) * 0.25
        if bpm is not None:
            t = np.arange(len(left)) / rate
            left *= np.exp(-180 * ((t - 0.125) % (60 / bpm)))
        audio = np.column_stack((left, left * -0.5)) if stereo else left
        with wave.open(str(path), "wb") as output:
            output.setnchannels(2 if stereo else 1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes((audio * 32767).astype("<i2").tobytes())
        return path

    def sparse_wav(self, name, rate, seconds):
        """Large logical duration, without allocating the corresponding test audio."""
        path = self.root / name
        size = int(rate * seconds) * 2
        with path.open("wb") as output:
            output.write(struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + size, b"WAVE",
                                     b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16, b"data", size))
            output.seek(44 + size - 1)
            output.write(b"\0")
        return path

    def catalog(self, paths, ids=None, **initial):
        ids = range(1, len(paths) + 1) if ids is None else ids
        return json.dumps({
            "version": 1, "id": "test-bank", "bank_path": "session:test-bank",
            "sync_filter": False,  # Manual tone fixtures deliberately have no beat grid.
            "tracks": [{"id": f"track-{i}", "path": str(path), "title": f"Title {i}"}
                       for i, path in zip(ids, paths)], **initial})

    def deck(self, paths, rate=48000, frames=512, **initial):
        plugin = self.backend.Plugin(self.catalog(paths, **initial), rate, frames, "deck")
        self.serial += 1
        transport = self.backend.Transport(str(self.root / f"deck-{self.serial}.mmap"), frames, True)
        runner = self.backend.TrackRunner(transport, plugin, rate, frames)
        self.runners.append(runner)
        return plugin, runner, transport

    def await_state(self, plugin, runner, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            status = plugin.deck_status()
            if predicate(status):
                return status
            self.assertLess(time.monotonic(), deadline, status)
            runner.render_once()
            # This yields to read-ahead only while awaiting an observed state.
            time.sleep(0.001)

    def render(self, runner, blocks):
        return np.concatenate([runner.render_once() for _ in range(blocks)])

    def frequency(self, audio, rate):
        signal = audio[:, 0].astype(np.float64)
        spectrum = np.abs(np.fft.rfft(signal * np.hanning(len(signal))))
        return float(np.argmax(spectrum)) * rate / len(signal)

    def test_constructor_prepares_paused_restore_without_rendering(self):
        path = self.tone()
        plugin, runner, _ = self.deck([path], cue=1.125, pitch=-3.5, phase_offset=-0.125)
        status = plugin.deck_status()
        self.assertEqual((status["track_id"], status["state"], status["play"]),
                         ("track-1", "ready", False))
        self.assertAlmostEqual(status["position"], 1.125)
        self.assertEqual((status["cue"], status["pitch"], status["nudge"]), (1.125, -3.5, 0))
        self.assertEqual(status["phase_offset"], -0.125)
        np.testing.assert_array_equal(runner.render_once(), 0)
        self.assertEqual(plugin.deck_status()["position"], status["position"])
        self.assertEqual(plugin.parameter("index")["range"], (1, 1))
        self.assertEqual(plugin.parameter("pitch")["range"], (-16, 16))
        self.assertEqual(plugin.parameter("nudge")["range"], (-1, 1))
        phase = plugin.parameter("phase_offset")
        self.assertEqual((phase["kind"], phase["range"], phase["units"]),
                         ("float", (-0.5, 0.5), "beats"))
        self.assertEqual(phase["raw_value"], 0.375)
        self.assertEqual(plugin.parameter("play")["kind"], "bool")
        plugin.set_parameter("pitch", 2.25)
        plugin.deck_command("cue_set")
        self.assertEqual(plugin.deck_status()["pitch"], 2.25)
        self.assertEqual(plugin.deck_status()["cue"], 1.125)
        self.assertAlmostEqual(plugin.parameter("pitch")["raw_value"], (2.25 + 16) / 32)
        with self.assertRaisesRegex(ValueError, "explicit session"):
            plugin.get_state()
        with self.assertRaisesRegex(ValueError, "explicit session"):
            plugin.load_state(b"not-a-plugin-state")

    def test_waveform_preserves_song_sections_and_changes_with_the_applied_selection(self):
        paths = []
        tone = np.sin(np.arange(8000) * (2 * math.pi * 200 / 8000))
        for name, levels in (("build", (0, 0.035, 0.75)), ("release", (0.75, 0.035, 0))):
            path = self.root / f"{name}.wav"
            samples = np.concatenate([level * tone for level in levels])
            with wave.open(str(path), "wb") as output:
                output.setparams((2, 2, 8000, 0, "NONE", "not compressed"))
                output.writeframes((np.column_stack((samples, -samples)) * 32767).astype("<i2").tobytes())
            paths.append(path)
        plugin, runner, _ = self.deck(paths)
        first_status = self.await_state(plugin, runner, lambda state: state["waveform"])
        first = first_status["waveform"]
        # A song shorter than the cue window stays fully in view, with the head at its start.
        self.assertEqual(first_status["waveform_detail"][1], 0)
        rms = first[::3]
        self.assertEqual(rms[0], 0)
        self.assertLess(rms[0], rms[len(rms) // 2])
        self.assertLess(rms[len(rms) // 2], rms[-1])

        plugin.set_parameter("index", 2)
        self.assertEqual(plugin.deck_status()["waveform"], first)  # Pending request doesn't change the overview.
        second = self.await_state(plugin, runner, lambda state: state["track_id"] == "track-2" and state["waveform"])
        self.assertEqual(second["waveform"][::3], rms[::-1])
        detail_levels = second["waveform_detail"][0][::3]
        self.assertGreater(detail_levels[0], detail_levels[-1])

        plugin.set_parameter("seek", 2.5)
        sought = self.await_state(plugin, runner, lambda state: not state["loading"])
        self.assertEqual(sought["waveform"], second["waveform"])

    def test_waveform_distinguishes_bass_mids_and_treble_at_equal_loudness(self):
        path = self.root / "frequency-bands.wav"
        rate = 48000
        t = np.arange(2 * rate) * (2 * math.pi / rate)
        signal = np.concatenate([np.sin(t * frequency) for frequency in (60, 1000, 8000)])
        with wave.open(str(path), "wb") as output:
            output.setparams((2, 2, rate, 0, "NONE", "not compressed"))
            output.writeframes((np.column_stack((signal, -signal)) * 8192).astype("<i2").tobytes())
        plugin, runner, _ = self.deck([path], sync=False)
        status = self.await_state(plugin, runner, lambda state: state["waveform_detail"])
        for waveform in (status["waveform"], status["waveform_detail"][0]):
            bins = len(waveform) // 3
            levels = []
            for band, i in enumerate((bins // 6, bins // 2, bins * 5 // 6)):
                level, bass, treble = waveform[3 * i:3 * i + 3]
                levels.append(level)
                self.assertGreater((bass, 255 - bass - treble, treble)[band], 200)
            self.assertLessEqual(max(levels) - min(levels), 2)

    def test_paused_waveform_resolves_a_transient_and_clamps_the_window_at_song_edges(self):
        path = self.root / "transient.wav"
        samples = np.zeros(24 * 8000, dtype="<i2")
        samples[12 * 8000:12 * 8000 + 800] = 16384
        with wave.open(str(path), "wb") as output:
            output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            output.writeframes(samples.tobytes())
        plugin, runner, _ = self.deck([path], sync=False)
        start = self.await_state(plugin, runner, lambda state: state["waveform_detail"])
        waveform, head = start["waveform_detail"]
        self.assertEqual(head, 0)
        self.assertFalse(any(waveform[::3]))

        for position, offset in ((12, 0.5), (12.125, 0.5), (23, 0.875)):
            with self.subTest(position=position):
                plugin.set_parameter("seek", position)
                state = self.await_state(plugin, runner, lambda status: not status["loading"])
                self.assertAlmostEqual(state["position"], position, places=3)
                waveform, head = state["waveform_detail"]
                detail = waveform[::3]
                self.assertAlmostEqual(head, offset, delta=0.005)
                if position == 23:
                    self.assertFalse(any(detail))
                else:
                    first_peak = next(i for i, level in enumerate(detail) if level)
                    self.assertAlmostEqual(first_peak / len(detail), 0.5 + (12 - position) / 8, delta=0.005)
                    self.assertLess(sum(level > 0 for level in detail), len(detail) / 20)
                self.assertEqual(state["waveform"], start["waveform"])
        plugin.set_parameter("play", 1)
        self.assertIsNone(self.await_state(plugin, runner, lambda status: status["play"])["waveform_detail"])

    def test_song_switch_restores_independent_state_and_resumes_playback(self):
        paths = [self.tone("first", seconds=8), self.tone("second", seconds=8)]
        plugin, runner, _ = self.deck(paths, cue=0.25, pitch=4, sync=False, phase_offset=0.2)
        plugin.set_parameter("seek", 0.75)
        self.await_state(plugin, runner, lambda s: not s["loading"])
        plugin.set_parameter("play", True)
        self.render(runner, 3)
        plugin.set_parameter("nudge", 1)
        plugin.set_parameter("index", 2)
        pending = plugin.deck_status()
        self.assertEqual(pending["track_id"], "track-1")
        self.assertEqual(pending["song_states"]["track-1"]["position"], pending["position"])
        self.assertTrue(pending["song_states"]["track-1"]["play"])
        second = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(second["song_states"]["track-2"], self.default_song)
        first_memory = second["song_states"]["track-1"]
        self.assertGreater(first_memory["position"], 0.75)
        self.assertEqual(first_memory["cue"], 0.25)
        plugin.set_parameter("seek", 1.25)
        self.await_state(plugin, runner, lambda s: not s["loading"])
        plugin.deck_command("cue_set")
        plugin.set_parameter("pitch", -7)
        plugin.set_parameter("phase_offset", -0.3)
        second_memory = plugin.deck_status()["song_states"]["track-2"]
        plugin.set_parameter("index", 1)
        first = self.await_state(plugin, runner, lambda s: not s["loading"])
        for key in ("cue", "pitch", "sync", "phase_offset", "play"):
            self.assertEqual(first[key], first_memory[key], key)
        self.assertGreater(first["position"], first_memory["position"])
        self.assertLess(first["position"] - first_memory["position"], 0.02)
        self.assertEqual(first["nudge"], 0)
        self.assertEqual(first["song_states"]["track-2"], second_memory)
        self.assertGreater(np.max(np.abs(runner.render_once())), 0.1)
        plugin.set_parameter("index", 2)
        second = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(second["song_states"]["track-2"], second_memory)
        self.assertFalse(second["play"])
        np.testing.assert_array_equal(runner.render_once(), 0)

    def test_cue_set_at_start_belongs_to_the_song(self):
        plugin, runner, _ = self.deck([self.tone("first"), self.tone("second")])
        self.assertFalse(plugin.deck_status()["cue_set"])
        plugin.deck_command("cue_jump")
        self.assertFalse(self.await_state(plugin, runner, lambda state: not state["loading"])["cue_set"])
        plugin.deck_command("cue_set")
        self.assertTrue(plugin.deck_status()["cue_set"])
        plugin.set_parameter("index", 2)
        second = self.await_state(plugin, runner, lambda state: not state["loading"])
        self.assertFalse(second["cue_set"])
        plugin.set_parameter("index", 1)
        first = self.await_state(plugin, runner, lambda state: not state["loading"])
        self.assertTrue(first["cue_set"])
        self.assertEqual(first["cue"], 0)

        plugin.set_parameter("seek", 0.5)
        self.await_state(plugin, runner, lambda state: not state["loading"])
        plugin.deck_command("cue_set")
        plugin.set_parameter("play", True)
        plugin.deck_command("cue_clear")
        cleared = plugin.deck_status()
        self.assertFalse(cleared["cue_set"])
        self.assertTrue(cleared["play"])
        self.assertEqual(cleared["position"], 0.5)
        plugin.set_parameter("play", False)
        plugin.deck_command("cue_jump")
        recalled = self.await_state(plugin, runner, lambda state: not state["loading"])
        self.assertEqual(recalled["position"], 0)

    def test_catalog_song_states_override_legacy_fields_and_round_trip(self):
        paths = [self.tone("first", seconds=8), self.tone("second", seconds=8)]
        songs = {
            "track-1": self.default_song | dict(position=1.5, cue=0.25, pitch=-4, sync=False,
                                                 phase_offset=0.3, play=True, pitch_base=0.75),
            "track-2": self.default_song | dict(position=2.5, cue=0.5, pitch=7, phase_offset=-0.2),
        }
        plugin, runner, _ = self.deck(paths, song_states=songs, position=0.1, cue=0.1,
                                      pitch=12, sync=True, phase_offset=0, play=False)
        self.assertEqual(plugin.deck_status()["song_states"], songs)
        self.assertEqual(plugin.deck_status()["position"], 1.5)
        self.assertTrue(plugin.deck_status()["play"])
        plugin.set_parameter("index", 2)
        saved = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(saved["song_states"]["track-2"], songs["track-2"])
        restored, restored_runner, _ = self.deck(paths, initial_track=2, song_states=saved["song_states"])
        self.assertEqual(restored.deck_status()["song_states"], saved["song_states"])
        restored.set_parameter("index", 1)
        status = self.await_state(restored, restored_runner, lambda s: not s["loading"])
        self.assertTrue(status["play"])
        self.assertGreater(status["position"], saved["song_states"]["track-1"]["position"])
        self.assertEqual((status["cue"], status["pitch"], status["sync"], status["phase_offset"]),
                         (0.25, -4, False, 0.3))
        legacy, _, _ = self.deck(paths, position=0.75, cue=0.25, play=True)
        self.assertEqual((legacy.deck_status()["position"], legacy.deck_status()["cue"],
                          legacy.deck_status()["play"]), (0.75, 0.25, True))

    def test_requested_seek_tracks_only_uncommitted_same_song_seeks(self):
        plugin, runner, _ = self.deck([self.tone(), self.tone("second")], position=0.5)
        plugin.set_parameter("seek", 1.25)
        plugin.deck_command("seek", 2)
        pending = plugin.deck_status()
        self.assertEqual((pending["position"], pending["requested_seek"]), (0.5, 2))
        settled = self.await_state(plugin, runner, lambda state: not state["loading"])
        self.assertEqual((settled["position"], settled["requested_seek"]), (2, None))
        plugin.deck_command("seek", 0)
        self.assertEqual(plugin.deck_status()["requested_seek"], 0)
        plugin.deck_command("cue_jump")
        self.assertIsNone(plugin.deck_status()["requested_seek"])
        plugin.set_parameter("index", 2)
        self.assertIsNone(plugin.deck_status()["requested_seek"])

    def test_seek_parameter_order_normalization_and_live_duration(self):
        paths = [self.tone("short", seconds=2), self.tone("long", seconds=5)]
        plugin, runner, _ = self.deck(paths, cue=0.5)
        self.assertEqual(list(plugin.parameters()),
                         ["index", "seek", "nudge", "play", "pitch", "sync", "phase_offset",
                          "loop", "loop_bars"])
        seek = plugin.parameter("seek")
        self.assertEqual((seek["kind"], seek["range"], seek["units"]), ("float", (0, 2), "s"))
        self.assertAlmostEqual(seek["raw_value"], 0.25)
        self.assertEqual(plugin.get_parameter("seek"), 0.5)
        self.assertEqual(plugin.set_parameter("seek", 1.25), 1.25)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual((status["position"], status["cue"], status["play"]), (1.25, 0.5, False))
        self.assertEqual(plugin.set_parameter("seek", 10), 2)
        self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(plugin.parameter("seek")["raw_value"], 1)
        plugin.set_parameter("index", 2)
        self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(plugin.parameter("seek")["range"], (0, 5))
        self.assertEqual(plugin.parameter("seek")["raw_value"], 0)
        plugin.set_parameter("play", True)
        plugin.set_parameter("seek", 2.5)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertTrue(status["play"])
        self.assertGreaterEqual(plugin.get_parameter("seek"), 2.5)
        for invalid in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                plugin.set_parameter("seek", invalid)

    def test_jog_seeks_both_ways_on_a_paused_gridless_song(self):
        plugin, runner, _ = self.deck([self.tone(), self.tone("next")],
                                      position=0.5, cue=0.25, phase_offset=0.125)
        before = plugin.deck_status()
        self.assertEqual(before["bpm"], 0)
        plugin.deck_command("play_toggle")
        self.assertIs(plugin.deck_command("jog", 16, seek_scale=10), False)
        after = plugin.deck_status()
        self.assertEqual((after["phase_offset"], after["request_id"]), (0.125, before["request_id"]))
        plugin.deck_command("play_toggle")

        for detent, scale in ((1, 1), (2, 4), (-1, 10)):
            self.assertIs(plugin.deck_command("jog", detent, seek_scale=scale), True)
        after = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertAlmostEqual(after["position"], 0.4)
        self.assertEqual((after["play"], after["cue"], after["phase_offset"]), (False, 0.25, 0.125))
        np.testing.assert_array_equal(runner.render_once(), 0)

        for detents, target in ((-10, 0), (50, after["duration"]), (-1, after["duration"] - 0.1)):
            self.assertIs(plugin.deck_command("jog", detents), True)
            status = self.await_state(plugin, runner, lambda s: not s["loading"])
            self.assertAlmostEqual(status["position"], target)
            self.assertFalse(status["play"])

        plugin.set_parameter("index", 2)
        self.assertIs(plugin.deck_command("jog", 1), False)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual((status["index"], status["position"]), (2, 0))

    def test_grid_octaves_drive_jumps_jog_and_sync_without_changing_the_analysis(self):
        song = self.tone("rhythm", rate=16000, seconds=20, bpm=120)
        # Two entries for the same source must still remember independent corrections.
        plugin, runner, _ = self.deck([song, song], position=4)
        initial = plugin.deck_status()
        bpm = initial["bpm"]
        self.assertGreater(bpm, 0)
        plugin.set_deck_clock(1.5 * bpm, 0, time.monotonic())
        self.assertIs(plugin.deck_command("grid_cycle"), True)
        double = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual((double["grid_octave"], double["bpm"], double["beat_offset"]),
                         (1, 2 * bpm, initial["beat_offset"]))
        self.assertEqual(double["position"], 4)
        self.assertAlmostEqual(double["playback_speed"], 0.75)
        self.assertTrue(double["sync_active"])
        self.assertIs(plugin.deck_command("beat_jump", 4), True)
        jumped = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertAlmostEqual(jumped["position"], 4 + 120 / bpm)
        self.assertIs(plugin.deck_command("jog", -1, seek_scale=4), True)
        sought = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertAlmostEqual(sought["position"], 4 + 90 / bpm)

        plugin.set_parameter("index", 2)
        self.assertIs(plugin.deck_command("grid_cycle"), False)
        second = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(second["song_bpms"], {"track-1": 2 * bpm, "track-2": bpm})
        self.assertEqual(second["grid_octave"], 0)
        plugin.set_parameter("index", 1)
        first = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(first["grid_octave"], 1)
        self.assertAlmostEqual(first["position"], sought["position"])
        # A Play received before worker commit supersedes the paused correction.
        self.assertIs(plugin.deck_command("grid_cycle"), True)
        plugin.set_parameter("play", True)
        self.assertFalse(plugin.deck_status()["loading"])
        self.assertEqual(plugin.deck_status()["grid_octave"], 1)
        self.assertIs(plugin.deck_command("grid_cycle"), False)
        plugin.set_parameter("play", False)
        for octave, effective in ((-1, bpm / 2), (0, bpm)):
            self.assertIs(plugin.deck_command("grid_cycle"), True)
            status = self.await_state(plugin, runner, lambda s: not s["loading"])
            self.assertEqual((status["grid_octave"], status["bpm"]), (octave, effective))
            self.assertEqual(status["beat_offset"], initial["beat_offset"])
            self.assertEqual(status["song_states"]["track-1"]["grid_octave"], octave)

    def test_changed_grid_restores_loop_bounds_and_never_extends_past_eof(self):
        song = self.tone("loop-grid", rate=16000, seconds=20, bpm=120)
        source, _, _ = self.deck([song])
        initial = source.deck_status()
        self.assertGreater(initial["bpm"], 0)
        bar = 240 / initial["bpm"]
        anchor = initial["duration"] - 1.5 * bar
        plugin, runner, _ = self.deck([song], song_states={"track-1": dict(
            position=anchor + 0.75 * bar,
            loop=dict(loop_state="looping", loop_start=anchor, loop_bars=1, active_loop_bars=1))})
        status = plugin.deck_status()
        self.assertEqual(status["loop_state"], "looping")
        self.assertIs(plugin.deck_command("grid_cycle"), True)
        shorter = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(shorter["loop_state"], "looping")
        self.assertAlmostEqual(shorter["position"], anchor)
        restored, _, _ = self.deck([song], song_states=shorter["song_states"])
        self.assertEqual(restored.deck_status()["bpm"], shorter["bpm"])
        self.assertAlmostEqual(restored.deck_status()["loop_start"], anchor)
        self.assertIs(plugin.deck_command("grid_cycle"), True)
        longer = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(longer["grid_octave"], -1)
        self.assertEqual(longer["loop_state"], "armed")
        self.assertIsNone(longer["loop_start"])
        self.assertIn("end", longer["loop_error"])

    def test_pitch_takes_over_at_the_audible_matched_speed_and_restores_per_song(self):
        song = self.tone("pitch-grid", rate=16000, seconds=20, bpm=120)
        plugin, runner, _ = self.deck([song, song])
        initial = plugin.deck_status()
        self.assertGreater(initial["bpm"], 0)
        plugin.set_deck_clock(1.6 * initial["bpm"], 0, time.monotonic())
        plugin.set_parameter("play", True)
        before = self.await_state(plugin, runner, lambda s: s["position"] > 0.2)
        self.assertTrue(before["sync_active"])
        speed = before["playback_speed"]
        self.assertGreater(speed, 1.16)
        plugin.deck_command("pitch_adjust", 0)
        self.assertTrue(plugin.deck_status()["sync"])
        plugin.deck_command("pitch_adjust", 0.1)
        runner.render_once()
        after = plugin.deck_status()
        self.assertFalse(after["sync"])
        self.assertEqual(after["pitch"], 0.1)
        self.assertAlmostEqual(after["pitch_base"], speed)
        self.assertAlmostEqual(after["position"] - before["position"], speed * 512 / 48000, delta=0.00002)
        plugin.set_parameter("play", False)
        plugin.set_parameter("index", 2)
        second = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(second["pitch_base"], 1)
        plugin.set_parameter("index", 1)
        first = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertAlmostEqual(first["playback_speed"], speed * 1.001)
        plugin.deck_command("sync_toggle")
        plugin.deck_command("pitch_adjust", 0)
        self.assertTrue(plugin.deck_status()["sync"])
        self.assertAlmostEqual(plugin.deck_status()["pitch_base"], speed)
        plugin.deck_command("sync_toggle")
        plugin.deck_command("pitch_adjust", 0)
        self.render(runner, 30)
        reset = plugin.deck_status()
        self.assertEqual((reset["pitch"], reset["pitch_base"]), (0, 1))
        self.assertAlmostEqual(reset["playback_speed"], 1, places=6)
        plugin.deck_command("sync_toggle")
        plugin.deck_command("pitch_adjust", -0.1)
        plugin.set_parameter("pitch", 5)
        self.render(runner, 30)
        self.assertAlmostEqual(plugin.deck_status()["playback_speed"], 1.05, places=6)

    def test_k2_nudge_ownership_does_not_follow_pause_or_clear_an_explicit_nudge(self):
        plugin, _, _ = self.deck([self.tone()], sync=False)
        command = plugin.deck_command
        self.assertIs(command("k2_nudge_start", -1), False)
        self.assertIs(command("grid_cycle"), False)
        plugin.set_parameter("play", True)
        self.assertIs(command("jog", 8), False)
        self.assertEqual(plugin.deck_status()["phase_offset"], 0)
        command("k2_nudge_start", 0)
        command("k2_nudge", 1)
        self.assertEqual(plugin.get_parameter("nudge"), 1)
        plugin.set_parameter("play", False)
        plugin.set_parameter("play", True)
        command("k2_nudge", -1)
        self.assertEqual(plugin.get_parameter("nudge"), 0)
        command("k2_nudge_start", -1)
        plugin.set_parameter("nudge", 0.5)
        command("k2_nudge_end", 0)
        plugin.set_parameter("play", False)
        self.assertEqual(plugin.get_parameter("nudge"), 0.5)

    def test_phase_parameter_and_initial_catalog_reject_invalid_offsets(self):
        path = self.tone()
        plugin, runner, _ = self.deck([path])
        self.assertEqual(plugin.get_parameter("phase_offset"), 0)
        for value in (-0.5, 0.5, 0.125):
            self.assertEqual(plugin.set_parameter("phase_offset", value), value)
            runner.render_once()
            self.assertEqual(plugin.deck_status()["phase_offset"], value)
        for value in (-0.500001, 0.500001, float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    plugin.set_parameter("phase_offset", value)
                self.assertEqual(plugin.get_parameter("phase_offset"), 0.125)
                with self.assertRaises(ValueError):
                    self.backend.Plugin(self.catalog([path], phase_offset=value), 48000, 512, "deck")
        for phase in (0, 0.5, -0.5, 0, 0.5):
            plugin.deck_command("phase_cycle")
            self.assertEqual(plugin.get_parameter("phase_offset"), phase)
        plugin.deck_command("phase_reset")
        self.assertEqual(plugin.get_parameter("phase_offset"), 0)

    def test_reorder_preserves_pending_selection_and_uses_latest_slot_numbers(self):
        paths = [self.tone(name, seconds=2) for name in ("first", "second", "third")]
        plugin, runner, _ = self.deck(paths, cue=0.25, play=True, sync=False)
        runner.render_once()
        playing = plugin.deck_status()
        plugin.reorder_deck([3, 1, 2])
        first = plugin.deck_status()
        self.assertEqual((first["index"], first["requested_index"], first["track_id"]),
                         (2, 2, "track-1"))
        for key in ("request_id", "song_states", "position", "cue", "play"):
            self.assertEqual(first[key], playing[key], key)

        plugin.set_parameter("index", 3)  # Requests track-2 from the reordered playlist.
        request = plugin.deck_status()["request_id"]
        plugin.reorder_deck([3, 1, 2])  # Public order is now 2, 3, 1.
        for invalid in ([1, 2], [1, 1, 3], [3, 2, 4], [3, 2, 0]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                plugin.reorder_deck(invalid)
        pending = plugin.deck_status()
        self.assertEqual((pending["index"], pending["track_id"]), (3, "track-1"))
        self.assertEqual((pending["requested_index"], pending["requested_track_id"]), (1, "track-2"))
        self.assertEqual(pending["request_id"], request)
        self.assertEqual(plugin.get_parameter("index"), 1)
        selected = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual((selected["index"], selected["track_id"]), (1, "track-2"))

        # Removing the selected public slot picks its successor, not its old physical neighbor.
        plugin.update_deck_catalog(self.catalog([paths[2], paths[0]], ids=[3, 1]))
        replacement = plugin.deck_status()
        self.assertEqual((replacement["index"], replacement["track_id"]), (1, "track-3"))
        plugin.set_parameter("index", 2)
        recalled = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual((recalled["index"], recalled["track_id"], recalled["cue"], recalled["play"]),
                         (2, "track-1", 0.25, True))

    def test_append_and_nonactive_removal_preserve_exact_active_audio(self):
        paths = [self.tone("first"), self.tone("active"), self.tone("appended")]
        edited, runner, _ = self.deck(paths[:2], initial_track=2, cue=0.25, pitch=2, sync=0)
        reference, reference_runner, _ = self.deck(paths[:2], initial_track=2, cue=0.25, pitch=2, sync=0)
        for plugin, owner in ((edited, runner), (reference, reference_runner)):
            plugin.set_parameter("nudge", 0.5)
            plugin.set_parameter("phase_offset", 0.25)
            plugin.set_parameter("play", True)
            self.render(owner, 3)
        for catalog, ordinal, count in ((self.catalog(paths), 2, 3),
                                         (self.catalog(paths[1:], ids=[2, 3]), 1, 2)):
            before = edited.deck_status()
            edited.update_deck_catalog(catalog)
            after = edited.deck_status()
            for key in ("track_id", "position", "cue", "play", "pitch", "nudge", "sync", "phase_offset"):
                self.assertEqual(after[key], before[key], key)
            self.assertEqual((after["index"], after["requested_index"]), (ordinal, ordinal))
            self.assertFalse(after["loading"])
            self.assertEqual(edited.parameter("index")["range"], (1, count))
            np.testing.assert_array_equal(runner.render_once(), reference_runner.render_once())

    def test_removing_earlier_song_rebuilds_slices_before_first_render(self):
        first = self.tone("first")
        song = self.tone("loop", rate=16000, seconds=20, bpm=120)
        last = self.tone("last")
        added = self.tone("added")
        plugin, runner, _ = self.deck([first, song, last], initial_track=2, sync=False, play=True,
                                      position=0.3, loop_state="looping", loop_start=0.115,
                                      loop_bars=4, active_loop_bars=4)
        # Interrupt the initial build. Leave another song at the old index so
        # a stale request would read the wrong file rather than invalid memory.
        plugin.update_deck_catalog(self.catalog([song, added], ids=[2, 4]))
        # The playlist pass runs after pending slices. Don't render in the
        # meantime: that could repair a stale index before the worker sees it.
        deadline = time.monotonic() + 5
        while plugin.deck_status()["song_bpms"]["track-4"] is None:
            self.assertLess(time.monotonic(), deadline, plugin.deck_status())
            time.sleep(0.001)
        plugin.deck_command("slice_press", 1)
        status = plugin.deck_status()
        self.assertEqual((status["index"], status["track_id"]), (1, "track-2"))
        self.assertEqual(status["slice_count"], 6)
        # The first pad hits a pulse 10 ms after the anchor; the playhead is
        # between pulses and would otherwise be silent.
        self.assertGreater(np.max(np.abs(self.render(runner, 2))), 0.1)

    def test_replacing_active_song_clears_held_slice_without_a_release_tail(self):
        song = self.tone("sliced", rate=16000, seconds=16, bpm=120)
        other = self.tone("other")
        plugin, runner, _ = self.deck([song, other], rate=16000, frames=256, sync=False,
                                      position=0.3, loop_state="looping", loop_start=0.115,
                                      loop_bars=1, active_loop_bars=1)
        self.await_state(plugin, runner, lambda state: state["slice_count"] > 0)
        plugin.set_parameter("play", True)
        runner.render_once()

        # The pad hits a pulse while the underlying playhead is silent.
        plugin.deck_command("slice_press", 1)
        runner.render_once()
        plugin.deck_command("slice_release", 1)
        release = runner.render_once()
        self.assertGreater(np.max(np.abs(release[:16])), 0.01)
        np.testing.assert_array_equal(release[128:], 0)

        plugin.deck_command("slice_press", 1)
        self.assertGreater(abs(runner.render_once()[-1, 0]), 0.01)
        plugin.deck_command("slice_press", 1)
        plugin.update_deck_catalog(self.catalog([other], ids=[2]))
        self.assertFalse(plugin.deck_status()["play"])
        np.testing.assert_array_equal(runner.render_once(), 0)

    def test_removing_active_entry_chooses_next_then_previous_paused_at_zero(self):
        paths = [self.tone("first", seconds=2), self.tone("middle"), self.tone("last", seconds=6)]
        plugin, runner, _ = self.deck(paths, initial_track=2, cue=0.4, pitch=3, sync=0)
        plugin.set_parameter("nudge", 0.75)
        plugin.set_parameter("phase_offset", -0.25)
        plugin.set_parameter("play", True)
        self.render(runner, 2)
        plugin.update_deck_catalog(self.catalog([paths[0], paths[2]], ids=[1, 3]))
        status = plugin.deck_status()
        self.assertEqual((status["track_id"], status["index"]), ("track-3", 2))
        self.assertEqual((status["position"], status["cue"], status["play"], status["nudge"]),
                         (0, 0, False, 0))
        self.assertEqual(status["phase_offset"], 0)
        self.assertEqual((status["pitch"], status["sync"], status["duration"]), (0, True, 6))
        self.assertFalse(status["loading"])
        np.testing.assert_array_equal(runner.render_once(), 0)
        plugin.set_parameter("play", True)
        runner.render_once()
        plugin.set_parameter("phase_offset", 0.125)
        plugin.update_deck_catalog(self.catalog(paths[:1]))
        status = plugin.deck_status()
        self.assertEqual((status["track_id"], status["index"], status["position"], status["play"]),
                         ("track-1", 1, 0, False))
        self.assertEqual(status["phase_offset"], 0)
        self.assertEqual(plugin.parameter("seek")["range"], (0, 2))

    def test_removal_restores_remembered_successor_and_new_bank_resets_memory(self):
        paths = [self.tone("first"), self.tone("middle"), self.tone("last")]
        songs = {
            "track-1": self.default_song | dict(position=0.8, cue=0.2, pitch=2, sync=False, phase_offset=0.1),
            "track-3": self.default_song | dict(position=1.2, cue=0.4, pitch=-3, sync=False,
                                                 phase_offset=-0.2, play=True),
        }
        plugin, runner, _ = self.deck(paths, initial_track=2, song_states=songs)
        # Removing ordinal two keeps ordinal one and restores old ordinal three,
        # rather than looking up the outgoing index in the shortened catalog.
        plugin.update_deck_catalog(self.catalog([paths[0], paths[2]], ids=[1, 3]))
        status = plugin.deck_status()
        self.assertEqual(status["track_id"], "track-3")
        self.assertEqual(status["song_states"], songs)
        self.assertTrue(status["play"])
        self.assertGreater(np.max(np.abs(runner.render_once())), 0.1)
        plugin.update_deck_catalog(self.catalog(paths[:1]))
        self.assertEqual(plugin.deck_status()["song_states"], {"track-1": songs["track-1"]})
        replacement = json.loads(self.catalog(paths[:1]))
        replacement["id"] = "replacement-bank"
        plugin.update_deck_catalog(json.dumps(replacement))
        self.assertEqual(plugin.deck_status()["song_states"], {"track-1": self.default_song})

    def test_stopped_catalog_replacement_discards_only_the_previous_source_handoff(self):
        first, second = self.tone(), self.tone("second", frequency=500)
        plugin, runner, _ = self.deck([first], play=True, sync=False)
        # Map the output side separately, as it is in the spawned owner.
        output = self.backend.Transport(str(self.root / "deck-1.mmap"), 512, False)
        engine = self.backend.Engine(48000, 512)
        self.addCleanup(engine.shutdown)
        engine.attach(0, output)
        engine.set_cue(0, 1, 0)

        def block():
            audio = engine.render_block((1, 2), (3, 4))
            runner.barrier()
            return audio

        block()
        engine.stop()
        resumed = block()
        self.assertGreater(np.max(np.abs(resumed[:, 0])), 0.1)
        np.testing.assert_array_equal(resumed[:, :2], resumed[:, 2:])
        engine.stop()
        plugin.update_deck_catalog(self.catalog([first, second]))
        self.assertGreater(np.max(np.abs(block())), 0.1)
        engine.stop()
        plugin.update_deck_catalog(self.catalog([second], ids=[2]))
        self.assertFalse(plugin.deck_status()["play"])
        np.testing.assert_array_equal(block(), 0)
        np.testing.assert_array_equal(block(), 0)
        self.assertEqual(output.stats()["misses"], 0)
        plugin.set_parameter("play", True)
        block()
        self.assertGreater(np.max(np.abs(block())), 0.1)

    def test_new_bank_selects_initial_track_and_failed_replacement_keeps_old_memory(self):
        paths = [self.tone("bank-first"), self.tone("bank-second")]
        plugin, _, _ = self.deck(paths, initial_track=2, position=0.8, cue=0.3,
                                  pitch=-4, sync=False, phase_offset=0.2, play=True)
        before = plugin.deck_status()
        replacement = json.loads(self.catalog([self.root / "missing.wav"]))
        replacement["id"] = "new-bank"
        with self.assertRaises((ValueError, RuntimeError)):
            plugin.update_deck_catalog(json.dumps(replacement))
        after = plugin.deck_status()
        self.assertEqual(after["bank_id"], before["bank_id"])
        self.assertEqual(after["track_id"], before["track_id"])
        self.assertEqual(after["song_states"], before["song_states"])
        replacement = json.loads(self.catalog(paths))
        replacement["id"] = "new-bank"
        plugin.update_deck_catalog(json.dumps(replacement))
        fresh = plugin.deck_status()
        self.assertEqual((fresh["index"], fresh["position"], fresh["play"]), (1, 0, False))
        self.assertEqual(fresh["song_states"], {"track-1": self.default_song, "track-2": self.default_song})
        replacement.update(id="restored-bank", initial_track=2, position=1.1, cue=0.4,
                           pitch=6, sync=False, phase_offset=-0.1, play=True)
        plugin.update_deck_catalog(json.dumps(replacement))
        restored = plugin.deck_status()
        self.assertEqual(restored["index"], 2)
        self.assertEqual(restored["song_states"]["track-2"],
                         self.default_song | dict(position=1.1, cue=0.4, pitch=6, sync=False,
                                                  phase_offset=-0.1, play=True))

    def test_playlist_edit_cancels_pending_selection_and_seek(self):
        paths = [self.tone("active"), self.tone("pending", rate=96000)]
        plugin, runner, _ = self.deck(paths, cue=0.2)
        plugin.set_parameter("play", True)
        runner.render_once()
        plugin.set_parameter("index", 2)
        plugin.update_deck_catalog(self.catalog(paths[:1]))
        status = plugin.deck_status()
        self.assertEqual((status["track_id"], status["requested_track_id"]), ("track-1", "track-1"))
        self.assertEqual((status["index"], status["requested_index"]), (1, 1))
        self.assertTrue(status["play"])
        self.assertFalse(status["loading"])
        plugin.set_parameter("seek", 3)
        before = plugin.deck_status()["position"]
        plugin.update_deck_catalog(self.catalog(paths))
        status = plugin.deck_status()
        self.assertEqual(status["position"], before)
        self.assertFalse(status["loading"])
        self.render(runner, 4)
        self.assertEqual(plugin.deck_status()["track_id"], "track-1")
        self.assertLess(plugin.deck_status()["position"], 1)
        self.assertTrue(plugin.deck_status()["play"])

    def test_invalid_catalog_and_failed_active_replacement_leave_audio_usable(self):
        paths = [self.tone("active"), self.root / "missing.wav"]
        plugin, runner, _ = self.deck(paths)
        plugin.set_parameter("play", True)
        runner.render_once()
        before = plugin.deck_status()
        for catalog in (self.catalog([]), self.catalog(paths, ids=[1, 1]),
                        self.catalog(paths[::-1]), self.catalog(paths[1:], ids=[2])):
            with self.assertRaises((ValueError, RuntimeError)):
                plugin.update_deck_catalog(catalog)
            status = plugin.deck_status()
            self.assertEqual((status["track_id"], status["position"], status["play"]),
                             (before["track_id"], before["position"], True))
            self.assertEqual(status["song_states"], before["song_states"])
            self.assertEqual(plugin.parameter("index")["range"], (1, 2))
        self.assertGreater(np.max(np.abs(runner.render_once())), 0.1)
        plugin.update_deck_catalog(self.catalog(paths[:1]))
        self.assertEqual(plugin.parameter("index")["range"], (1, 1))

    def test_live_grid_refresh_keeps_every_rendered_block(self):
        rate, frames = 16000, 256
        path = self.tone("refresh", rate=rate, seconds=32)
        plugin, runner, _ = self.deck([path], rate=rate, frames=frames, sync=False, play=True,
                                      analyze_on_load=False)
        catalog = json.loads(self.catalog([path]))
        catalog["tracks"][0]["bpm_hint"] = 120
        runner.render_once()
        steady = runner.render_once()
        rendered = []
        stop = threading.Event()
        started = threading.Event()

        def render_audio():
            # Status calls serialize with the catalog edit; render directly.
            for _ in range(64):
                rendered.append(runner.render_once())
                started.set()
                if stop.wait(0.001):
                    break

        thread = threading.Thread(target=render_audio)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            plugin.update_deck_catalog(json.dumps(catalog))
        finally:
            stop.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertGreater(len(rendered), 2)
        self.assertAlmostEqual(plugin.deck_status()["position"], (len(rendered) + 2) * frames / rate)
        # An integer number of tone cycles per block also exposes a restart
        # ramp or a discontinuity between the outgoing and incoming heads.
        for block in [*rendered, runner.render_once()]:
            np.testing.assert_allclose(block, steady, atol=1e-6)

    def test_catalog_edits_while_native_rendering_preserve_running_transport(self):
        paths = [self.tone("playing", seconds=12), self.tone("extra")]
        plugin, runner, _ = self.deck(paths[:1], sync=0)
        plugin.set_parameter("play", True)
        self.render(runner, 2)
        stop = threading.Event()
        started = threading.Event()
        errors, peaks = [], []

        def render_audio():
            try:
                while not stop.is_set():
                    peaks.append(float(np.max(np.abs(runner.render_once()))))
                    snapshot = plugin.deck_status()
                    self.assertEqual(set(snapshot["song_bpms"]), set(snapshot["song_states"]))
                    self.assertIn(snapshot["track_id"], snapshot["song_bpms"])
                    if snapshot["analyzing_track_id"]:
                        self.assertIn(snapshot["analyzing_track_id"], snapshot["song_bpms"])
                    started.set()
                    stop.wait(0.001)
            except BaseException as error:
                errors.append(error)
                started.set()

        thread = threading.Thread(target=render_audio)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            for _ in range(12):
                plugin.update_deck_catalog(self.catalog(paths))
                plugin.update_deck_catalog(self.catalog(paths[:1]))
                status = plugin.deck_status()
                self.assertEqual((status["track_id"], status["index"]), ("track-1", 1))
                self.assertTrue(status["play"])
                self.assertFalse(status["loading"])
                time.sleep(0.002)
        finally:
            stop.set()
            thread.join(3)
        self.assertFalse(thread.is_alive(), "Catalog updates must not deadlock the render owner")
        self.assertEqual(errors, [])
        self.assertGreater(len(peaks), 2)
        self.assertGreater(min(peaks), 0.1)

    def test_generated_mono_stereo_and_different_sample_rates(self):
        for source_rate, stereo in ((32000, False), (44100, True), (96000, False)):
            with self.subTest(source_rate=source_rate, stereo=stereo):
                path = self.tone(str(source_rate), rate=source_rate, stereo=stereo)
                plugin, runner, transport = self.deck([path])
                plugin.set_parameter("play", True)
                self.render(runner, 5)
                audio = self.render(runner, 16)
                self.assertGreater(float(np.max(np.abs(audio))), 0.20)
                self.assertAlmostEqual(self.frequency(audio, 48000), 1000, delta=6)
                np.testing.assert_allclose(audio[:, 1], audio[:, 0] * (-0.5 if stereo else 1), atol=1e-4)
                self.assertEqual(transport.stats()["failure"], "")
                self.assertGreater(transport.stats()["progress"], 0)
                self.assertAlmostEqual(plugin.deck_status()["position"], 21 * 512 / 48000, places=7)

    def test_large_downsampled_block_is_primed_through_its_last_frame(self):
        song = self.tone(rate=192000, seconds=0.25)
        rate, frames = 44100, 65536
        for base, pitch in ((1, 0), (2, 16)):
            with self.subTest(base=base, pitch=pitch):
                plugin, runner, _ = self.deck([song], rate=rate, frames=frames, sync=False,
                                              play=True, pitch_base=base, pitch=pitch)
                audio = runner.render_once()
                status = plugin.deck_status()
                elapsed = frames / rate * base * (1 + pitch / 100)
                self.assertFalse(status["buffering"])
                self.assertEqual(status["song_wraps"], int(elapsed / 0.25))
                self.assertAlmostEqual(status["position"], elapsed % 0.25)
                self.assertGreater(np.sqrt(np.mean(audio[-2048:, 0] ** 2)), 0.15)

    def test_fractional_seek_matches_continuous_stereo_after_ring_wrap(self):
        rate, frames, pitch = 96000, 512, 11.25
        path = self.root / "independent-stereo.wav"
        audio = np.random.default_rng(7481).uniform(-0.5, 0.5, (rate * 4, 2))
        with wave.open(str(path), "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes((audio * 32767).astype("<i2").tobytes())
        plugin, runner, _ = self.deck([path], frames=frames, pitch=pitch, sync=False, play=True)
        # Run beyond the source read-ahead ring's wrap, yielding to its actual
        # decoder. The channels deliberately contain unrelated broadband audio.
        for block in range(241):
            runner.render_once()
            self.assertFalse(plugin.deck_status()["buffering"])
            if block % 8 == 0:
                time.sleep(0.001)
        position = plugin.deck_status()["position"]
        self.assertAlmostEqual(position, 241 * frames / 48000 * (1 + pitch / 100), places=8)
        reference = runner.render_once()
        restored, restored_runner, _ = self.deck(
            [path], frames=frames, pitch=pitch, sync=False, play=True, position=position)
        resumed = restored_runner.render_once()
        # Ignore only the new deck's documented 5 ms start ramp. Seek priming,
        # fractional phase and both channel histories must match uninterrupted DSP.
        np.testing.assert_allclose(resumed[240:], reference[240:], rtol=0, atol=1e-5)
        self.assertAlmostEqual(restored.deck_status()["position"], plugin.deck_status()["position"], places=8)

    def test_pcm24_and_float_wav_decoding(self):
        rate = 48000
        samples = np.sin(np.arange(rate // 2) * (2 * math.pi * 1000 / rate)) * 0.25
        pcm = np.round(samples * 8388607).astype(np.int32)
        pcm_bytes = np.column_stack((pcm & 255, (pcm >> 8) & 255, (pcm >> 16) & 255)).astype(np.uint8).tobytes()
        for name, encoding, bits, data in (("pcm24", 1, 24, pcm_bytes),
                                           ("float32", 3, 32, samples.astype("<f4").tobytes())):
            with self.subTest(encoding=name):
                path = self.root / f"{name}.wav"
                width = bits // 8
                path.write_bytes(struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE",
                                             b"fmt ", 16, encoding, 1, rate, rate * width, width, bits,
                                             b"data", len(data)) + data)
                plugin, runner, _ = self.deck([path])
                plugin.set_parameter("play", True)
                self.render(runner, 5)
                audio = self.render(runner, 8)
                self.assertAlmostEqual(float(np.sqrt(np.mean(audio[:, 0] ** 2))), 0.25 / math.sqrt(2), delta=0.002)
                np.testing.assert_array_equal(audio[:, 0], audio[:, 1])

    def test_pause_preserves_cursor_and_ramps_without_autoplay(self):
        plugin, runner, _ = self.deck([self.tone()])
        plugin.set_parameter("play", True)
        self.render(runner, 10)
        plugin.set_parameter("play", False)
        paused = plugin.deck_status()["position"]
        first = runner.render_once()
        self.assertEqual(plugin.deck_status()["position"], paused)
        np.testing.assert_array_equal(runner.render_once(), 0)
        self.assertLess(float(np.max(np.abs(np.diff(first[:, 0])))), 0.01)
        plugin.set_parameter("play", True)
        runner.render_once()
        self.assertAlmostEqual(plugin.deck_status()["position"] - paused, 512 / 48000, places=7)
        plugin.deck_command("play_toggle")
        plugin.deck_command("play_toggle")
        self.assertTrue(plugin.deck_status()["play"])

    def test_pitch_nudge_frequency_cursor_and_release(self):
        plugin, runner, _ = self.deck([self.tone(seconds=8)])
        plugin.set_parameter("play", True)
        plugin.set_parameter("pitch", 8)
        self.render(runner, 24)
        start = plugin.deck_status()["position"]
        pitched = self.render(runner, 24)
        self.assertAlmostEqual(self.frequency(pitched, 48000), 1080, delta=5)
        self.assertAlmostEqual(plugin.deck_status()["position"] - start, 24 * 512 / 48000 * 1.08, delta=1e-5)
        plugin.set_parameter("nudge", 1)
        self.render(runner, 16)
        start = plugin.deck_status()["position"]
        nudged = self.render(runner, 24)
        self.assertAlmostEqual(self.frequency(nudged, 48000), 1101.6, delta=5)
        self.assertAlmostEqual(plugin.deck_status()["position"] - start, 24 * 512 / 48000 * 1.08 * 1.02, delta=1e-5)
        plugin.set_parameter("nudge", 0)
        self.render(runner, 16)
        released = self.render(runner, 24)
        self.assertAlmostEqual(self.frequency(released, 48000), 1080, delta=5)
        self.assertEqual(plugin.deck_status()["phase_offset"], 0)

    def test_playing_seek_blends_only_the_latest_target_without_a_silence_dip(self):
        rate, frames = 16000, 64  # The 80-frame crossfade must span blocks.
        path = self.root / "seek-levels.wav"
        old, stale, target = [(16384, 8192), (28672, 28672), (8192, 16384)]
        with wave.open(str(path), "wb") as output:
            output.setparams((2, 2, rate, 0, "NONE", "not compressed"))
            output.writeframes(np.repeat(np.array([old, stale, target], dtype="<i2"),
                                         2 * rate, axis=0).tobytes())
        plugin, runner, _ = self.deck([path], rate=rate, frames=frames, sync=False, play=True)
        self.render(runner, 2)  # Clear the startup gain ramp.
        chunks = [runner.render_once()]
        plugin.set_parameter("seek", 2.5)
        plugin.deck_command("seek", 4.5)
        deadline = time.monotonic() + 1
        while plugin.deck_status()["loading"]:
            chunks.append(runner.render_once())
            self.assertLess(time.monotonic(), deadline, plugin.deck_status())
            time.sleep(0.001)
        chunks.append(self.render(runner, 2))

        rendered = np.concatenate(chunks)
        # Use the renderer's steady output as the reference. The target
        # swaps channels, so the same sinc response applies to both ends.
        start = rendered[0]
        finish = start[::-1]
        first = np.flatnonzero(np.abs(rendered[:, 0] - start[0]) > 1e-4)[0]
        weights = np.clip((np.arange(len(rendered)) - first + 1) / 80, 0, 1)[:, None]
        np.testing.assert_allclose(rendered, start + weights * (finish - start), atol=1e-4)
        self.assertGreater(plugin.deck_status()["position"], 4.5)

    def test_cue_jump_preserves_playing_and_paused_states(self):
        plugin, runner, _ = self.deck([self.tone(seconds=2)], cue=0.25, sync=False)
        for playing in (False, True):
            with self.subTest(playing=playing):
                plugin.set_parameter("play", playing)
                plugin.deck_command("seek", 1.0)
                self.await_state(plugin, runner, lambda s: not s["loading"] and s["position"] >= 1.0)

                plugin.deck_command("cue_jump")
                status = self.await_state(plugin, runner, lambda s: not s["loading"])
                self.assertEqual(status["play"], playing)
                self.assertEqual(status["cue"], 0.25)
                self.assertAlmostEqual(status["position"], 0.25, delta=512 / 48000 + 1e-8)
                runner.render_once()
                position = plugin.deck_status()["position"]
                if playing:
                    self.assertGreater(position, status["position"])
                else:
                    self.assertEqual(position, 0.25)

    def test_seek_cue_and_playback_wrap_to_start_not_cue(self):
        plugin, runner, _ = self.deck([self.tone(seconds=2)], phase_offset=0.2)
        plugin.deck_command("seek", 0.75)
        self.await_state(plugin, runner, lambda s: not s["loading"] and abs(s["position"] - 0.75) < 1e-8)
        plugin.deck_command("cue_set")
        plugin.set_parameter("play", True)
        self.render(runner, 10)
        plugin.deck_command("cue")
        status = self.await_state(plugin, runner, lambda s: not s["loading"] and not s["play"])
        self.assertAlmostEqual(status["cue"], 0.75)
        self.assertEqual(status["song_wraps"], 0)
        self.assertAlmostEqual(status["position"], 0.75)
        plugin.set_parameter("play", True)
        plugin.deck_command("seek", 1.95)
        self.await_state(plugin, runner, lambda s: not s["loading"] and s["position"] >= 1.95)
        status = self.await_state(plugin, runner, lambda s: s["position"] < 0.1)
        self.assertTrue(status["play"])
        self.assertFalse(status["ended"])
        self.assertEqual(status["cue"], 0.75)
        self.assertEqual(status["song_wraps"], 1)
        self.assertEqual(status["armed_loop_wraps"], 0)
        audio = self.render(runner, 4)
        self.assertGreater(np.sqrt(np.mean(audio[:, 0] ** 2)), 0.15)
        self.assertLess(plugin.deck_status()["position"], 0.1)
        plugin.deck_command("seek", -10)
        plugin.set_parameter("play", False)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(status["position"], 0)
        self.assertEqual(status["phase_offset"], 0.2)
        request_id = status["request_id"]
        plugin.set_parameter("index", 1)
        runner.render_once()
        self.assertEqual(plugin.deck_status()["phase_offset"], 0.2)
        self.assertEqual(plugin.deck_status()["request_id"], request_id)

    def test_short_stereo_loop_matches_contiguous_audio_at_fractional_speed(self):
        short = self.tone("short", seconds=257 / 48000, stereo=True)
        repeated = self.root / "repeated.wav"
        with wave.open(str(short), "rb") as source, wave.open(str(repeated), "wb") as target:
            length = source.getnframes()
            target.setparams(source.getparams())
            target.writeframes(source.readframes(length) * 32)
        plugin, runner, _ = self.deck([short], pitch=8, play=True)
        _, reference, _ = self.deck([repeated], pitch=8, play=True)

        audio = self.render(runner, 6)
        np.testing.assert_allclose(audio, self.render(reference, 6), atol=1e-6)
        status = plugin.deck_status()
        self.assertTrue(status["play"])
        self.assertFalse(status["buffering"])
        self.assertAlmostEqual(status["position"], (6 * 512 * 1.08 % length) / 48000)
        self.assertEqual(status["song_wraps"], int(6 * 512 * 1.08 // length))

    def test_restore_and_play_from_cue_at_duration_stay_ended(self):
        plugin, runner, _ = self.deck([self.tone(seconds=2)], cue=2)
        status = plugin.deck_status()
        self.assertTrue(status["ended"])
        self.assertFalse(status["play"])
        plugin.set_parameter("play", True)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(status["position"], 2)
        self.assertTrue(status["ended"])
        self.assertFalse(status["play"])

    def test_play_from_paused_eof_preserves_pending_seek(self):
        plugin, runner, _ = self.deck([self.tone(seconds=2)], position=2, cue=0.25)
        self.assertTrue(plugin.deck_status()["ended"])
        # No render between commands: the earlier position cannot have committed.
        plugin.set_parameter("seek", 1.25)
        plugin.set_parameter("play", True)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertTrue(status["play"])
        self.assertFalse(status["ended"])
        self.assertAlmostEqual(status["position"], 1.25 + 512 / 48000)
        self.assertGreater(np.sqrt(np.mean(runner.render_once()[:, 0] ** 2)), 0.15)

    def test_seek_knob_at_duration_wraps_only_while_playing(self):
        plugin, runner, _ = self.deck([self.tone(seconds=2)], cue=0.75)
        plugin.set_parameter("play", True)
        self.render(runner, 16)
        self.assertGreater(plugin.deck_status()["position"], 0.1)
        duration = plugin.parameter("seek")["range"][1]
        self.assertEqual(duration, 2)

        plugin.set_parameter("seek", duration)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertTrue(status["play"])
        self.assertFalse(status["ended"])
        self.assertLessEqual(status["position"], 512 / 48000)
        self.assertEqual(status["cue"], 0.75)
        self.assertGreater(np.sqrt(np.mean(self.render(runner, 4)[:, 0] ** 2)), 0.15)

        plugin.set_parameter("play", False)
        plugin.deck_command("seek", duration)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(status["position"], duration)
        self.assertTrue(status["ended"])
        self.assertFalse(status["play"])
        np.testing.assert_array_equal(runner.render_once(), 0)

    def test_newest_selection_failed_load_and_active_cancellation(self):
        paths = [self.tone("a"), self.tone("b", rate=96000), self.tone("c", frequency=700), self.root / "missing.wav"]
        plugin, runner, _ = self.deck(paths)
        plugin.set_parameter("pitch", -2)
        plugin.set_parameter("phase_offset", -0.3)
        plugin.set_parameter("play", True)
        self.render(runner, 2)
        plugin.set_parameter("index", 2)
        plugin.set_parameter("index", 3)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual((status["track_id"], status["requested_track_id"]), ("track-3", "track-3"))
        self.assertEqual((status["play"], status["position"], status["cue"], status["pitch"], status["nudge"]),
                         (False, 0, 0, 0, 0))
        self.assertEqual(status["phase_offset"], 0)
        self.assertEqual(status["song_states"]["track-2"], self.default_song)
        plugin.set_parameter("phase_offset", 0.3)
        plugin.set_parameter("play", True)
        self.render(runner, 2)
        before = plugin.deck_status()["position"]
        remembered = plugin.deck_status()["song_states"]
        plugin.set_parameter("index", 4)
        status = self.await_state(plugin, runner, lambda s: bool(s["error"]))
        self.assertEqual(status["track_id"], "track-3")
        self.assertEqual(status["requested_track_id"], "track-4")
        self.assertTrue(status["play"])
        self.assertEqual(status["phase_offset"], 0.3)
        self.assertGreaterEqual(status["position"], before)
        for track in ("track-1", "track-2", "track-4"):
            self.assertEqual(status["song_states"][track], remembered[track])
        plugin.set_parameter("index", 2)
        plugin.set_parameter("index", 3)
        status = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.render(runner, 12)
        self.assertEqual(plugin.deck_status()["track_id"], "track-3")
        self.assertTrue(plugin.deck_status()["play"])
        self.assertEqual(status["error"], "")
        self.assertEqual(plugin.deck_status()["phase_offset"], 0.3)
        self.assertEqual(plugin.deck_status()["song_states"]["track-2"], remembered["track-2"])

    def test_background_unavailable_entries_do_not_fail_or_select_the_deck(self):
        corrupt = self.root / "corrupt.wav"
        corrupt.write_bytes(b"not an audio file")
        paths = [self.tone("active", seconds=12), self.root / "missing.wav",
                 corrupt, self.tone("unreliable")]
        plugin, runner, _ = self.deck(paths, cue=0.25, pitch=1.5, sync=False)
        before = plugin.deck_status()
        status = self.await_state(plugin, runner, lambda s: all(
            bpm is not None for bpm in s["song_bpms"].values()))
        self.assertEqual(status["song_bpms"], {f"track-{i}": 0 for i in range(1, 5)})
        self.assertEqual(status["analyzing_track_id"], "")
        self.assertEqual(status["song_states"], before["song_states"])
        self.assertEqual(status["request_id"], before["request_id"])
        self.assertEqual(status["track_id"], "track-1")
        self.assertEqual(status["error"], "")
        self.assertTrue(status["ready"])
        plugin.set_parameter("play", True)
        self.assertGreater(np.max(np.abs(self.render(runner, 8))), 0.1)
        plugin.set_parameter("index", 2)
        failed = self.await_state(plugin, runner, lambda s: bool(s["error"]))
        self.assertEqual(failed["track_id"], "track-1")
        self.assertEqual(failed["requested_track_id"], "track-2")
        self.assertTrue(failed["play"])
        self.assertEqual(failed["song_bpms"]["track-2"], 0)

    def test_loop_return_rejects_replaced_audio_and_keeps_playing_original(self):
        for rate, seconds in ((16000, 1.25), (32000, 8), (16000, 16)):
            with self.subTest(rate=rate, seconds=seconds):
                song = self.tone(f"loop-{rate}-{seconds}", rate=16000, seconds=16, bpm=120)
                plugin, runner, _ = self.deck([song], rate=16000, sync=False, play=True,
                                              position=1, loop_state="looping", loop_start=1,
                                              loop_bars=0.25, active_loop_bars=0.25)
                # The first return is already primed. The next open sees a
                # shorter file, a changed rate or unrelated audio of the same size.
                self.tone("replacement", rate=rate, seconds=seconds, frequency=300).replace(song)
                status = self.await_state(plugin, runner, lambda s: s["loop_error"] or
                                          s["armed_loop_wraps"] >= 2)
                self.assertEqual(status["armed_loop_wraps"], 1)
                self.assertEqual(status["loop_state"], "armed")
                self.assertIn("Could not buffer", status["loop_error"])
                self.render(runner, 4)
                self.assertGreater(plugin.deck_status()["position"], 1.6)

    def test_updated_loop_never_publishes_slices_from_a_replaced_file(self):
        song = self.tone("original", rate=16000, seconds=16, bpm=120)
        plugin, runner, _ = self.deck([song], rate=16000, sync=False, play=True, position=0.3,
                                      loop_state="looping", loop_start=0.115,
                                      loop_bars=1, active_loop_bars=1)
        self.tone("replacement", rate=16000, seconds=16, bpm=120, frequency=300).replace(song)
        plugin.set_parameter("loop_bars", 2)
        # Restart the worker without switching the playing reader. The added
        # entry completes only after the new slice revision has been handled.
        plugin.update_deck_catalog(self.catalog([song, self.tone("added")]))
        deadline = time.monotonic() + 5
        while plugin.deck_status()["song_bpms"]["track-2"] is None:
            self.assertLess(time.monotonic(), deadline, plugin.deck_status())
            time.sleep(0.001)
        plugin.deck_command("slice_press", 1)
        self.assertEqual(plugin.deck_status()["slice_count"], 0)
        # No replacement pulse over the quiet part of the original song.
        self.assertLess(np.max(np.abs(self.render(runner, 2))), 0.001)
        self.assertGreater(plugin.deck_status()["position"], 0.3)

    def test_background_analysis_keeps_repeated_loop_returns_ready(self):
        song = self.tone("loop", rate=16000, seconds=20, bpm=120)
        other = self.sparse_wav("background.wav", 48000, 20000)
        # Half a beat uses a fresh return reader at every seam, not a local
        # phase snap. Start paused so all wraps occur during the same analysis.
        plugin, runner, _ = self.deck([song, other], rate=16000, sync=False, position=0.1,
                                      loop_state="looping", loop_start=0.1,
                                      loop_bars=1/8, active_loop_bars=1/8)
        self.await_state(plugin, runner, lambda s: s["analyzing_track_id"] == "track-2")
        plugin.set_parameter("play", True)
        status = self.await_state(plugin, runner, lambda s: s["armed_loop_wraps"] >= 4
                                  or s["analyzing_track_id"] != "track-2")
        self.assertEqual(status["analyzing_track_id"], "track-2")
        self.assertEqual(status["armed_loop_wraps"], 4)
        self.assertFalse(status["buffering"])
        self.assertEqual(status["loop_error"], "")
        # A wrap on frame zero still renders a full block plus fractional overshoot.
        self.assertAlmostEqual(status["position"], 0.1, delta=(512 + 1) / 16000)

    def test_background_analysis_feeds_playback_and_yields_to_selection_and_catalog(self):
        paths = [self.tone("playing", seconds=20),
                 self.sparse_wav("background.wav", 48000, 20000),
                 self.tone("priority", seconds=20, frequency=700)]
        plugin, runner, _ = self.deck(paths, sync=False)
        analyzing = self.await_state(plugin, runner, lambda s: s["analyzing_track_id"] == "track-2")
        self.assertIsNone(analyzing["song_bpms"]["track-2"])
        self.assertEqual(analyzing["track_id"], "track-1")
        self.assertFalse(analyzing["loading"])
        plugin.set_parameter("play", True)
        # Consume more than one entire read-ahead ring while the large private
        # analysis reader runs. The worker must still refill the playing reader.
        for _ in range(600):
            audio = runner.render_once()
            self.assertGreater(np.max(np.abs(audio)), 0.1)
            self.assertFalse(plugin.deck_status()["buffering"])
            time.sleep(0.001)
        plugin.deck_command("seek", 0.5)
        sought = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(sought["track_id"], "track-1")
        self.assertTrue(sought["play"])
        self.assertGreaterEqual(sought["position"], 0.5)
        self.assertEqual(sought["error"], "")
        self.await_state(plugin, runner, lambda s: s["analyzing_track_id"] == "track-2")
        before = plugin.deck_status()
        plugin.set_parameter("index", 3)
        requested = plugin.deck_status()
        self.assertEqual(requested["track_id"], "track-1")
        self.assertEqual(requested["requested_track_id"], "track-3")
        self.assertEqual(requested["bpm"], before["bpm"])
        selected = self.await_state(plugin, runner, lambda s: not s["loading"])
        self.assertEqual(selected["track_id"], "track-3")
        self.assertEqual(selected["error"], "")
        self.assertFalse(selected["play"])
        self.await_state(plugin, runner, lambda s: s["analyzing_track_id"] == "track-2")
        start = time.monotonic()
        plugin.update_deck_catalog(self.catalog([paths[2], self.root / "removed-missing.wav"], ids=[3, 4]))
        self.assertLess(time.monotonic() - start, 5, "Catalog edit must join cancelled background analysis")
        after = self.await_state(plugin, runner, lambda s: s["song_bpms"].get("track-4") == 0)
        self.assertEqual(set(after["song_bpms"]), {"track-3", "track-4"})
        self.assertEqual(after["analyzing_track_id"], "")
        self.assertEqual(after["track_id"], "track-3")
        self.assertEqual(after["index"], 1)
        self.assertEqual(after["error"], "")
        self.assertEqual(after["song_states"]["track-3"], selected["song_states"]["track-3"])

    def test_teardown_joins_unvisited_analysis(self):
        plugin, runner, transport = self.deck([
            self.tone("active"), self.sparse_wav("unvisited.wav", 48000, 20000)])
        self.await_state(plugin, runner, lambda s: s["analyzing_track_id"] == "track-2")
        start = time.monotonic()
        runner.shutdown()
        self.runners.remove(runner)
        del runner, plugin, transport
        gc.collect()
        self.assertLess(time.monotonic() - start, 5, "Teardown must join the background analyzer")

    def test_cd_audio_preserves_treble_at_unity_speed(self):
        for output_rate in (44100, 48000):
            reference = None
            for frequency in (1000, 12000, 16000, 20000):
                with self.subTest(output_rate=output_rate, frequency=frequency):
                    path = self.tone(f"cd-{output_rate}-{frequency}", rate=44100,
                                     seconds=1, frequency=frequency)
                    plugin, runner, _ = self.deck([path], rate=output_rate, sync=False)
                    plugin.set_parameter("play", True)
                    self.render(runner, 8)
                    audio = self.render(runner, 24)[:, 0].astype(np.float64)
                    level = float(np.sqrt(np.mean(audio ** 2)))
                    if reference is None:
                        reference = level
                        self.assertGreater(reference, 0.15)
                    gain_db = 20 * math.log10(max(level, 1e-15) / reference)
                    self.assertAlmostEqual(gain_db, 0, delta=1,
                                           msg="CD-rate playback must retain audible treble")

    def test_long_sparse_track_seek_and_constructor_failures(self):
        long_track = self.sparse_wav("long.wav", 48000, 3600)
        plugin, runner, _ = self.deck([long_track], cue=3599.5)
        self.assertEqual(plugin.deck_status()["duration"], 3600)
        self.assertEqual(plugin.deck_status()["position"], 3599.5)
        np.testing.assert_array_equal(runner.render_once(), 0)
        with self.assertRaises((RuntimeError, ValueError)):
            self.deck([self.root / "missing.wav"])
        invalid = self.root / "surround.wav"
        with wave.open(str(invalid), "wb") as output:
            output.setnchannels(3)
            output.setsampwidth(2)
            output.setframerate(48000)
            output.writeframes(b"\0" * 600)
        with self.assertRaises(ValueError):
            self.deck([invalid])
        # A failed constructor must not leave a joinable read-ahead thread.
        healthy, healthy_runner, _ = self.deck([self.tone("healthy")])
        healthy.set_parameter("play", True)
        self.assertGreater(np.max(np.abs(healthy_runner.render_once())), 0.1)

    def test_two_decks_are_isolated_and_repeated_teardown_completes(self):
        paths = [self.tone("a"), self.tone("b", frequency=700)]
        first, first_runner, _ = self.deck(paths)
        second, second_runner, _ = self.deck(paths)
        second.set_parameter("play", True)
        first.set_parameter("index", 2)
        self.await_state(first, first_runner, lambda s: not s["loading"])
        self.render(second_runner, 4)
        self.assertEqual(second.deck_status()["track_id"], "track-1")
        self.assertTrue(second.deck_status()["play"])
        self.assertGreater(second.deck_status()["position"], 0)
        deadline = time.monotonic() + 10
        for _ in range(8):
            plugin, runner, transport = self.deck(paths)
            plugin.set_parameter("index", 2)
            runner.shutdown()
            self.runners.remove(runner)
            del plugin, runner, transport
            gc.collect()
            self.assertLess(time.monotonic(), deadline, "Deck teardown must join cancelled preparation")


if __name__ == "__main__":
    unittest.main()
