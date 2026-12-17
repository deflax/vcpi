"""Real spawned-owner regressions without opening audio or MIDI hardware."""

import base64
import io
import json
import math
import multiprocessing
import os
import signal
import platform
import struct
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mido
import numpy as np

from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.control import AudioEngine
from vcpi.audio.cue import CueStatus
from vcpi.audio.owner import _OwnerRuntime
from vcpi.audio.protocol import AudioProcessError, HEALTH_SIZE, INPUT_CAPACITY
from vcpi.audio.routes import AudioRoute
from vcpi.audio.backend import require_native
from vcpi.audio_state import PluginSnapshot, TrackSnapshot
from vcpi.commands.cli import HostCLI
from vcpi.deck_bank import make_catalog
from vcpi.host import VcpiCore
from vcpi.models import NUM_TRACKS
from vcpi.audio.plugin_host import NativePlugin
from vcpi.presentation.health import build_signal_snapshot
from vcpi.sessions.snapshot import SESSION_VERSION


class MeterCacheTests(unittest.TestCase):
    def test_running_peaks_do_not_survive_stop_restart_or_owner_failure(self):
        health = multiprocessing.RawArray("d", HEALTH_SIZE)
        client = RemoteAudioEngine.__new__(RemoteAudioEngine)
        client._health = health
        client._closing = client._closed = False
        client._failure = None
        client._process = SimpleNamespace(exitcode=None)
        client.tracks = [None] * NUM_TRACKS
        for index, name in ((0, "Bass"), (1, "Phones"), (15, "Drums")):
            client.tracks[index] = TrackSnapshot(name, "", PluginSnapshot(index + 1), source_type="vcv")
        host = SimpleNamespace(engine=client, outputs=SimpleNamespace(master_route=AudioRoute("USB", "ALSA")))
        with patch("vcpi.audio.control.require_native") as backend:
            device = backend.return_value.Engine.return_value
            stats = {"running": False, "realtime": {}}
            device.stats.return_value = stats
            device.stop.side_effect = lambda: stats.update(running=False)
            device.start.side_effect = lambda *_: stats.update(running=True)
            engine = AudioEngine(health_buffer=health)
        self.addCleanup(engine.shutdown)
        with patch("vcpi.audio.backend.discover_devices", return_value=[]):
            owner = _OwnerRuntime(SimpleNamespace(engine=engine), None, None, None, None)

        levels = [0.0] * NUM_TRACKS
        levels[0], levels[-1] = 0.125, 1.25
        device.track_peaks.return_value = levels
        cue, direct = [0.0] * NUM_TRACKS, [0.0] * NUM_TRACKS
        cue[0], cue[1] = 0.25, 0.5
        direct[0], direct[-1] = 0.75, 0.375
        device.route_peaks.return_value = cue, direct
        device.master_peak.return_value = 1.5
        engine.start()
        owner.publish_track_health()
        self.assertSequenceEqual(client.track_peaks, levels)
        self.assertEqual(client.track_peak(NUM_TRACKS - 1), 1.25)
        with self.assertRaises(ValueError):
            client.track_peak(NUM_TRACKS)  # Must not return track one's cue level.
        self.assertEqual(engine.master_peak, 1.5)
        self.assertEqual(client.master_peak, 1.5)
        self.assertEqual(build_signal_snapshot(host), {
            "running": True, "fault": False, "master_routed": True, "master_peak": 1.5,
            "tracks": [[1, "Bass", 0.125, 0.25, 0.75], [2, "Phones", 0.0, 0.5, 0.0],
                       [16, "Drums", 1.25, 0.0, 0.375]],
        })

        silence = [0.0] * NUM_TRACKS
        engine.stop()
        self.assertSequenceEqual(engine.track_peaks, silence)
        self.assertSequenceEqual(client.track_peaks, silence)
        self.assertEqual(client.track_peak(NUM_TRACKS - 1), 0.0)
        self.assertEqual(engine.master_peak, 0.0)
        self.assertEqual(client.master_peak, 0.0)
        self.assertEqual(build_signal_snapshot(host), {
            "running": False, "fault": False, "master_routed": False, "master_peak": 0.0, "tracks": [],
        })
        engine.start()
        self.assertSequenceEqual(client.track_peaks, silence)
        self.assertEqual(client.master_peak, 0.0)
        self.assertEqual(build_signal_snapshot(host)["tracks"], [])

        # A driver stop can also be detected by an ordinary non-meter refresh.
        engine.refresh_health(include_peaks=True)
        stats["running"] = False
        engine.refresh_health()
        engine.start()
        self.assertEqual(build_signal_snapshot(host)["tracks"], [])

        engine.refresh_health(include_peaks=True)
        self.assertSequenceEqual(client.track_peaks, levels)
        self.assertEqual(client.master_peak, 1.5)
        client._failure = "owner unavailable"
        self.assertSequenceEqual(client.track_peaks, silence)
        self.assertEqual(client.track_peak(NUM_TRACKS - 1), 0.0)
        self.assertEqual(client.master_peak, 0.0)
        self.assertEqual(build_signal_snapshot(host), {
            "running": False, "fault": True, "master_routed": False, "master_peak": 0.0, "tracks": [],
        })
        engine.stream_error = RuntimeError("output unavailable")
        self.assertEqual(engine.master_peak, 0.0)


class AudioProcessTests(unittest.TestCase):
    def native_bundle(self, name, environment_variable):
        if sys.platform == "darwin":
            directories = ("~/Library/Audio/Plug-Ins/VST3", "/Library/Audio/Plug-Ins/VST3")
            binary_suffix = Path("Contents/MacOS")
        elif sys.platform.startswith("linux"):
            directories = ("~/.vst3", "/usr/lib/vst3", "/usr/local/lib/vst3")
            architecture = {"arm64": "aarch64", "amd64": "x86_64"}.get(
                platform.machine(), platform.machine())
            binary_suffix = Path("Contents") / f"{architecture}-linux"
        else:
            self.skipTest("native audio supports Linux and macOS")
        configured = os.environ.get(environment_variable)
        candidates = ([Path(configured).expanduser()] if configured else
                      [Path(directory).expanduser() / name for directory in directories])
        for bundle in candidates:
            if (bundle / binary_suffix).is_dir():
                return bundle.resolve()
        self.skipTest(
            f"install a native {name} in a user/system VST3 directory "
            f"or set {environment_variable}")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="vcpi-process-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.sample = self.root / "sample.wav"
        with wave.open(str(self.sample), "wb") as sample:
            sample.setnchannels(1)
            sample.setsampwidth(2)
            sample.setframerate(44100)
            sample.writeframes(struct.pack("<h", 4096) * 64)
        self.host = VcpiCore(session_path=str(self.root / "session.json"))
        self.addCleanup(self.host.shutdown, save=False)

    def load_track(self, index, name):
        catalog = make_catalog("process-test", [
            {"id": "audio", "path": str(self.sample), "title": "Audio"},
        ], sync=False, sync_filter=False)
        # Exercise replacement of the worker, not an in-place playlist edit.
        self.host.engine.request("load_deck", track_index=index, catalog=catalog, name=name)
        return self.host.engine.tracks[index]

    def command_output(self, command):
        output = io.StringIO()
        HostCLI(self.host, stdout=output, owns_host=False).onecmd(command)
        return output.getvalue()

    def test_status_and_show_audio_report_headphone_cue_state(self):
        self.host.track_focus.select(3)
        route = AudioRoute("USB Phones", "ALSA", (3, 4))
        for cue, expected, detail in (
            (CueStatus(), "closed", "not opened"),
            (CueStatus(route=route, armed=True, level=0.25, mix=0.5),
             "USB Phones (ALSA) ch 3 4 | on (track 4) | level=0.25 | mix=0.5", "pre-fader"),
            (CueStatus(route=route, armed=True, level=0.25, mix=1),
             "USB Phones (ALSA) ch 3 4 | on (master) | level=0.25 | mix=1", "master mix"),
            (CueStatus(route=route, level=0.25, mix=0.5),
             "USB Phones (ALSA) ch 3 4 | off | level=0.25 | mix=0.5", "disarmed"),
            (CueStatus(error="cue device disconnected"),
             "closed | cue device disconnected", "cue device disconnected"),
        ):
            with (
                self.subTest(cue=cue),
                patch.object(self.host.outputs.cue, "snapshot", return_value=cue),
                patch.object(self.host.engine, "_health", [1, *self.host.engine._health[1:]]),
            ):
                self.assertIn(f": {expected}", next(
                    line for line in self.command_output("status").splitlines() if "Headphone cue" in line))
                diagnose = self.command_output("show audio")
                self.assertIn(detail, diagnose)
                self.assertRegex(diagnose, r"Output peak\s+\|\s+\d")
                self.assertRegex(diagnose.splitlines()[-1], r"^Problems\s+\|")

        self.load_track(0, "First deck")
        self.load_track(1, "Second deck")
        headings = [line for line in self.command_output("show audio").splitlines() if line.startswith("== ")]
        self.assertEqual(headings, [
            "== Track 1 — First deck ==",
            "== Track 2 — Second deck ==",
            "== Live audio diagnostics ==",
            "== Audio output ==",
        ])

        with (
            patch.object(self.host.engine, "_failure", "owner unavailable"),
            patch.object(self.host.engine, "request", side_effect=AudioProcessError("owner unavailable")),
        ):
            diagnose = self.command_output("show audio")
            status = self.command_output("status")
        self.assertRegex(diagnose, r"Headphone cue\s+\|\s+closed")
        self.assertIn("== Live audio diagnostics ==", diagnose)
        self.assertRegex(diagnose, r"Unavailable\s+\|\s+owner unavailable")
        self.assertRegex(diagnose.splitlines()[-1], r"^Problems\s+\|\s+owner unavailable\s+\|\s+failed")
        self.assertRegex(status, r"Audio\s+: STOPPED")
        self.assertRegex(status.splitlines()[-2], r"Audio failure\s+: owner unavailable")

    def test_status_shows_unresolved_startup_master_as_pending(self):
        self.host.outputs.resume(master_override="Unavailable USB Interface")
        status = self.command_output("status")
        self.assertRegex(status, r"Master output\s+: closed\s+\|")
        self.assertRegex(status, r"Preferred master\s+: pending \| Unavailable USB Interface")
        labels = [line.split(":", 1)[0].strip("| ") for line in status.splitlines() if " : " in line]
        self.assertEqual(labels[-6:], ["Audio", "Master output", "Headphone cue",
                                       "Clock", "Transport", "Audio failure"])

    def test_status_reports_xonek2_midi_ports_independently(self):
        self.host._stop_deck_clock()
        for input_name, output_name in (
            (None, None), ("K2 input port", "K2 LED port"), (None, "K2 LED port"),
        ):
            ports = SimpleNamespace(input_port_name=input_name, output_port_name=output_name)
            with self.subTest(ports=ports), patch.object(self.host.midi, "xonek2", ports):
                status = self.command_output("status")
                self.assertRegex(status, rf"Xone:K2 IN\s+: {input_name or 'closed'} +\|")
                self.assertRegex(status, rf"Xone:K2 OUT\s+: {output_name or 'closed'} +\|")

    def test_rejected_queued_loop_does_not_block_cli_play(self):
        track = self.load_track(4, "paused")
        engine = self.host.engine
        self.assertFalse(track.deck["play"])
        engine.enqueue_deck_command(4, "loop_toggle")
        engine.enqueue_deck_clock(4, 120, 0, 0)

        output = io.StringIO()
        HostCLI(self.host, stdout=output, owns_host=False).onecmd("set 5 play 1")

        self.assertEqual(output.getvalue().strip(), "play = True")
        self.assertTrue(engine.tracks[4].deck["play"])
        self.assertIsNone(engine.tracks[4].worker_failure)
        self.assertEqual(engine.tracks[4].worker_pid, track.worker_pid)

    def test_k2_flashes_only_accepted_jumps_from_the_audio_owner(self):
        rate = 16000
        audio = np.zeros(16 * rate)
        t = np.arange(rate // 40) / rate
        pulse = 0.7 * np.exp(-t * 180) * np.cos(2 * np.pi * 800 * t)
        for start in range(round(0.137 * rate), len(audio) - len(pulse), rate // 2):
            audio[start:start + len(pulse)] = pulse
        with wave.open(str(self.sample), "wb") as sample:
            sample.setnchannels(1)
            sample.setsampwidth(2)
            sample.setframerate(rate)
            sample.writeframes((audio * 32767).astype("<i2").tobytes())
        catalog = make_catalog("jumps", [
            {"id": "audio", "path": str(self.sample), "title": "Audio", "bpm_hint": 120},
        ], sync=False)
        self.host.engine.request("load_deck", track_index=0, catalog=catalog, name="Jump Deck")
        notes = []
        backward_jump = threading.Event()

        def send(message):
            status, note, _ = message
            if status == 0x9E and note in (29, 30) and note not in notes:
                notes.append(note)
                if note == 29:
                    backward_jump.set()

        k2 = self.host.midi.xonek2
        with patch.object(k2, "_output", SimpleNamespace(name="K2", send=send)):
            for status, note in ((0x9E, 29), (0x8E, 29),  # At the start: rejected.
                                 (0x9E, 31), (0x9E, 30), (0x8E, 30), (0x8E, 31),
                                 (0x9E, 29), (0x8E, 29)):
                k2.on_midi(([status, note, 127], 0))
            self.assertTrue(backward_jump.wait(2), notes)
            self.assertEqual(notes, [30, 29])

    def test_fast_k2_rotary_burst_does_not_accelerate_playing_phase(self):
        self.load_track(0, "Rotary deck")
        engine = self.host.engine
        engine.set_parameter(0, "sync", True)
        engine.enqueue_deck_command(0, "play_toggle")
        for elapsed in (0, 0.020, 0.020):
            self.host.midi.xonek2.on_midi(([0xBE, 20, 1], elapsed))
        engine.sync_state()
        self.assertTrue(engine.tracks[0].deck["play"])
        self.assertEqual(engine.tracks[0].deck["phase_offset"], 3 / 128)
        engine.set_parameter(0, "sync", False)
        self.host.midi.xonek2.on_midi(([0xBE, 20, 5], 0))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["phase_offset"], 3 / 128)

    def test_k2_manual_pitch_takes_over_and_sync_can_immediately_relock(self):
        self.load_track(1, "Pitch deck")
        host, engine = self.host, self.host.engine
        host.track_focus.select(1)
        host.screen_pages.enable_follow()
        host.screen_pages.activity("mixer")

        def midi(status, number, value):
            host.midi.xonek2.on_midi(([status, number, value], 0))

        def assert_pitch(expected, *, sync):
            engine.sync_state()
            track = engine.tracks[1]
            self.assertAlmostEqual(track.deck["pitch"], expected)
            self.assertAlmostEqual(track.plugin.values["pitch"], expected)
            self.assertEqual(track.deck["sync"], sync)
            self.assertEqual(track.deck["phase_offset"], 0)

        engine.set_parameter(1, "pitch", 1.25)
        engine.set_parameter(1, "sync", True)
        midi(0x9E, 31, 127)
        midi(0x8E, 31, 127)
        midi(0x9E, 13, 127)  # Reset leaves a synced deck alone.
        midi(0x8E, 13, 127)
        assert_pitch(1.25, sync=True)

        host.screen_pages.activity("mixer")
        midi(0xBE, 20, 3)  # Take over without a separate Sync press.
        midi(0x9E, 39, 127)  # Relock immediately, with no snapshot between these controls.
        midi(0x8E, 39, 127)
        assert_pitch(1.55, sync=True)
        for delta in (5, 127):
            midi(0xBE, 20, delta)
        assert_pitch(1.95, sync=False)
        self.assertEqual(host.screen_pages.snapshot(), ("decks", "follow"))

        for delta, count, expected in ((63, 3, 16), (64, 6, -16), (1, 1, -15.9)):
            with self.subTest(expected=expected):
                for _ in range(count):
                    midi(0xBE, 20, delta)
                assert_pitch(expected, sync=False)
        midi(0x9E, 13, 127)
        midi(0x8E, 13, 127)
        midi(0x9E, 31, 127)
        midi(0x8E, 31, 127)
        assert_pitch(0, sync=False)

    def test_held_k2_nudge_does_not_resume_through_a_quick_pause(self):
        self.load_track(0, "Nudge deck")
        engine, k2 = self.host.engine, self.host.midi.xonek2
        engine.set_parameter(0, "play", True)
        k2.on_midi(([0x9E, 24, 127], 0))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["nudge"], -1)
        k2.on_midi(([0x9E, 26, 127], 0))
        engine.enqueue_deck_command(0, "play_toggle")
        engine.enqueue_deck_command(0, "play_toggle")
        k2.on_midi(([0x8E, 26, 127], 0))  # The slower pad is still held.
        engine.sync_state()
        self.assertTrue(engine.tracks[0].deck["play"])
        self.assertEqual(engine.tracks[0].deck["nudge"], 0)
        k2.on_midi(([0x8E, 24, 127], 0))
        k2.on_midi(([0x9E, 26, 127], 0))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["nudge"], 1)

    def test_beatstep_transport_controls_sequences_without_stopping_or_starting_decks(self):
        self.load_track(0, "playing")
        self.load_track(1, "paused")
        self.load_track(2, "about to be replaced")
        engine = self.host.engine
        beatstep = self.host.midi.beatstep

        # No snapshot barrier between the play commands and MIDI Stop.
        engine.enqueue_deck_command(0, "play_toggle")
        engine.enqueue_deck_command(2, "play_toggle")
        beatstep.on_midi(([0xFC], 0))
        engine.sync_state()
        self.assertFalse(self.host.timeline.running)
        self.assertTrue(engine.tracks[0].deck["play"])
        self.assertTrue(engine.tracks[2].deck["play"])

        beatstep.on_midi(([0xFC], 0))
        self.load_track(2, "replacement")
        beatstep.on_midi(([0xFB], 0))
        engine.sync_state()
        self.assertTrue(self.host.timeline.running)
        self.assertTrue(engine.tracks[0].deck["play"])
        self.assertFalse(engine.tracks[1].deck["play"])
        self.assertFalse(engine.tracks[2].deck["play"])

    def test_applied_async_controls_and_routing_survive_session_round_trip(self):
        host = self.host
        self.load_track(15, "original")
        host.route(15, 15)
        host.sequencer.set_bank(15, ["C4", "E4"])
        host.sequencer.link(15, 15)
        self.addCleanup(host.sequencer.stop)
        host.engine.enqueue_track_change(15, gain=0.8, muted=True)
        host.engine.enqueue_track_change(15, gain=0.25, muted=False, solo=True)
        host.engine.enqueue_master_gain(0.7)
        host.save_session()
        saved = json.loads(host.session_path.read_text())
        self.assertEqual(saved["version"], SESSION_VERSION)
        self.assertNotIn("params", saved["tracks"][15])
        self.assertNotIn("native_state", saved["tracks"][15])
        self.assertEqual(saved["tracks"][15]["gain"], 0.25)
        self.assertFalse(saved["tracks"][15]["muted"])
        self.assertTrue(saved["tracks"][15]["solo"])
        self.assertEqual(saved["routing"], {"16": 16})
        self.assertEqual(saved["sequences"][15]["linked_track"], 16)
        self.assertEqual(saved["master_gain"], 0.7)
        restored = VcpiCore(session_path=str(host.session_path))
        self.addCleanup(restored.shutdown, save=False)
        restored.restore_session()
        self.addCleanup(restored.sequencer.stop)
        self.assertEqual(restored.sequencer.banks[15].linked_track, 15)
        self.assertEqual(restored.engine.tracks[15].name, "original")
        self.assertEqual(restored.engine.tracks[15].gain, 0.25)
        self.assertFalse(restored.engine.tracks[15].muted)
        self.assertTrue(restored.engine.tracks[15].solo)
        self.assertEqual(restored.channel_map, {15: 15})
        self.assertEqual(restored.engine.master_gain, 0.7)
        self.assertIsNone(restored.outputs.master_name)

    def test_native_session_chunks_round_trip_all_rpc_targets_without_parameter_replay(self):
        plugin_path = self.native_bundle("plugdata.vst3", "PLUGDATA_VST3_PATH")
        effect_path = self.native_bundle("DragonflyRoomReverb.vst3", "DRAGONFLY_VST3_PATH")
        patch_path = self.root / "voice.pd"
        patch_path.write_text(
            "#N canvas 0 0 300 200 10;\n"
            "#X obj 20 20 osc~ 440;\n"
            "#X obj 20 60 dac~;\n"
            "#X connect 0 0 1 0;\n"
            "#X connect 0 0 1 1;\n",
            encoding="utf-8",
        )
        host = self.host
        host.load_pd(0, str(patch_path), plugdata_path=str(plugin_path))
        host.load_effect(str(effect_path), 0)
        host.load_effect(str(effect_path), None)
        targets = ((0, None), (0, 0), (None, 0))
        expected = {}
        for track_index, fx_index in targets:
            plugin = host.engine._plugin(track_index, fx_index)
            name = next(
                name for name, parameter in plugin.parameters.items()
                if parameter.kind == "float" and parameter.is_automatable
                and len(parameter.range) == 2
                and all(math.isfinite(value) for value in parameter.range)
                and parameter.range[0] < parameter.range[1])
            low, high = plugin.parameters[name].range
            actual = host.engine.set_parameter(
                track_index, name, low + (high - low) * 0.3, fx_index)
            expected[(track_index, fx_index)] = (name, actual)
        host.save_session()
        saved = json.loads(host.session_path.read_text())
        entries = (saved["tracks"][0], saved["tracks"][0]["effects"][0],
                   saved["master_effects"][0])
        for entry, target in zip(entries, targets):
            # A stray parameter dictionary must never override the native chunk.
            name, actual = expected[target]
            parameter = host.engine._plugin(*target).parameters[name]
            entry["params"] = {name: parameter.range[1]}
        host.session_path.write_text(json.dumps(saved))
        patch_path.unlink()
        self.load_track(1, "additional")
        restored = VcpiCore(session_path=str(host.session_path))
        self.addCleanup(restored.shutdown, save=False)
        restored.restore_session()
        for (track_index, fx_index), (name, actual) in expected.items():
            plugin = restored.engine._plugin(track_index, fx_index)
            self.assertAlmostEqual(plugin.values[name], actual)

    def test_plugdata_patch_worker_failure_and_native_session_round_trip(self):
        bundle = self.native_bundle("plugdata.vst3", "PLUGDATA_VST3_PATH")
        patches = self.root / "patches"
        patches.mkdir()
        main = patches / "relative.pd"
        main.write_text(
            "#N canvas 0 0 400 300 10;\n"
            "#X obj 20 20 notein;\n"
            "#X obj 20 60 vcpi-helper;\n"
            "#X obj 20 100 dac~;\n"
            "#X connect 0 0 1 0;\n"
            "#X connect 1 0 2 0;\n"
            "#X connect 1 0 2 1;\n",
            encoding="utf-8",
        )
        (patches / "vcpi-helper.pd").write_text(
            "#N canvas 0 0 300 200 10;\n"
            "#X obj 20 20 inlet;\n"
            "#X obj 20 50 mtof;\n"
            "#X obj 20 80 osc~;\n"
            "#X obj 20 110 outlet~;\n"
            "#X connect 0 0 1 0;\n"
            "#X connect 1 0 2 0;\n"
            "#X connect 2 0 3 0;\n",
            encoding="utf-8",
        )
        (patches / "broken.pd").write_text("not a Pure Data patch", encoding="utf-8")
        with patch.dict(os.environ, {
            "VCPI_PATCHES_DIR": str(patches),
            "PLUGDATA_VST3_PATH": str(bundle),
        }):
            host = VcpiCore(session_path=str(self.root / "pd-session.json"))
            self.addCleanup(host.shutdown, save=False)
            track, _, used_plugin, used_patch = host.load_pd_patch(
                0, "relative", name="relative voice")
            self.assertEqual(used_plugin, str(bundle))
            self.assertEqual(used_patch, main.resolve())
            self.assertEqual(track.source_type, "pd")
            self.assertEqual(track.pd_patch_path, str(main.resolve()))
            self.assertEqual(track.display_label, "pd::relative")
            generation, worker_pid = track.generation, track.worker_pid
            self.assertNotEqual(worker_pid, host.engine.owner_pid)
            with self.assertRaises(ValueError):
                host.load_pd_patch(0, "broken.pd")
            retained = host.engine.tracks[0]
            self.assertEqual(retained.generation, generation)
            self.assertEqual(retained.worker_pid, worker_pid)
            self.assertEqual(retained.source_type, "pd")
            self.assertEqual(retained.pd_patch_path, str(main.resolve()))
            host.engine.set_track_state(0, gain=0.375, eq_low=-12, eq_mid=3, eq_high=-6)
            host.save_session()
            saved = json.loads(host.session_path.read_text())
            entry = saved["tracks"][0]
            self.assertIsNone(host.engine.tracks[0].plugin.native_state)
            self.assertEqual(saved["version"], SESSION_VERSION)
            self.assertNotIn("params", entry)
            main.unlink()
            host.engine.shutdown()
            restored = VcpiCore(session_path=str(host.session_path))
            self.addCleanup(restored.shutdown, save=False)
            restored.restore_session()
            track = restored.engine.tracks[0]
            self.assertIsNotNone(track)
            self.assertEqual(track.source_type, "pd")
            self.assertEqual(track.pd_patch_path, str(main.resolve()))
            self.assertEqual(track.display_label, "pd::relative")
            self.assertEqual(track.name, "relative voice")
            self.assertEqual(track.path, str(bundle))
            self.assertEqual(track.gain, 0.375)
            self.assertEqual((track.eq_low, track.eq_mid, track.eq_high), (-12, 3, -6))
            restored.save_session()
            restored_entry = json.loads(restored.session_path.read_text())["tracks"][0]
            self.assertIsNone(restored.engine.tracks[0].plugin.native_state)
            restored.engine.shutdown()

            # Render the chunk captured after the fresh-process restore. The
            # deleted main file cannot provide this patch, while its relative
            # abstraction must still resolve for MIDI to produce the right tone.
            plugin = NativePlugin(str(bundle), 44100, 512, "instrument")
            plugin.load_saved_state(base64.b64decode(
                restored_entry["native_state"], validate=True))
            backend = require_native()
            transport = backend.Transport(str(self.root / "pd-restored.mmap"), 512, True)
            runner = backend.TrackRunner(transport, plugin.native, 44100, 512)
            try:
                transport.send_midi(bytes((0x90, 69, 100)))
                for _ in range(8):
                    runner.render_once()
                audio = np.concatenate([runner.render_once() for _ in range(64)])
                self.assertTrue(np.isfinite(audio).all())
                self.assertGreater(float(np.abs(audio).max()), 1e-4)
                signal = audio[:, 0]
                spectrum = np.abs(np.fft.rfft(signal * np.hanning(len(signal))))
                frequencies = np.fft.rfftfreq(len(signal), 1 / 44100)
                self.assertAlmostEqual(
                    float(frequencies[np.argmax(spectrum)]), 440,
                    delta=44100 / len(signal))
            finally:
                runner.shutdown()

    def test_full_stopped_midi_queue_does_not_block_removal(self):
        self.load_track(0, "retiring")
        engine = self.host.engine
        message = mido.Message("note_on", note=60)
        # Drain the client ingress queue between bursts so only the stopped
        # owner's FIFO reaches capacity.
        for _ in range(2):
            for _ in range(INPUT_CAPACITY // 2):
                engine.enqueue_midi(0, message)
            engine.request("diagnose")
        engine.enqueue_midi(0, mido.Message("note_off", note=60))
        engine.enqueue_master_gain(0.375)
        engine.request("remove_instrument", track_index=0)
        self.assertIsNone(engine.tracks[0])
        self.assertEqual(engine.request("diagnose")["output"]["master_gain"], 0.375)

    def test_retired_instance_inputs_cannot_change_replacement_state(self):
        host = self.host
        retired = self.load_track(0, "retired")
        self.load_track(0, "replacement")
        host.engine.set_track_state(0, gain=0.375)
        host.engine.enqueue_track_change(0, generation=retired.generation, gain=0.9, muted=True)
        host.save_session()
        saved = json.loads(host.session_path.read_text())
        self.assertEqual(saved["tracks"][0]["name"], "replacement")
        self.assertEqual(saved["tracks"][0]["gain"], 0.375)
        self.assertFalse(saved["tracks"][0]["muted"])

    def test_generic_instrument_operations_are_rejected_without_replacing_track(self):
        host = self.host
        retained = self.load_track(0, "retained")
        with self.assertRaises(ValueError):
            host.engine.request("load_instrument", track_index=0, path="/unused.vst3")
        for source_type in ("plugin", "deck", "unknown", None):
            with self.subTest(source_type=source_type):
                with self.assertRaises(ValueError):
                    host.restore_patch(0, "/unused.vst3", source_type)
                with self.assertRaisesRegex(ValueError, "unsupported patch source kind"):
                    host.engine.request("restore_patch", track_index=0,
                                        path="/unused.vst3", source_type=source_type)
        self.assertEqual(host.engine.tracks[0].generation, retained.generation)
        host.engine.set_track_state(0, gain=0.375)
        self.assertEqual(host.engine.tracks[0].gain, 0.375)

    def test_failed_load_keeps_previous_source_and_owner_usable(self):
        host = self.host
        self.load_track(0, "retained")
        missing = make_catalog("missing", [
            {"id": "missing", "path": str(self.root / "missing.wav"), "title": "Missing"},
        ])
        with self.assertRaises((RuntimeError, ValueError)):
            host.engine.request("load_deck", track_index=0, catalog=missing, name="missing")
        host.engine.set_track_state(0, gain=0.375)
        host.save_session()
        saved = json.loads(host.session_path.read_text())
        self.assertEqual(saved["tracks"][0]["name"], "retained")
        self.assertEqual(saved["tracks"][0]["deck"]["tracks"][0]["path"], str(self.sample))
        self.assertEqual(saved["tracks"][0]["gain"], 0.375)

    def test_dead_owner_rejects_mutations_and_shutdown_preserves_last_good_file(self):
        host = self.host
        host.engine.set_master_gain(0.5)
        host.save_session()
        previous = host.session_path.read_bytes()
        process = host.engine._process
        process.terminate()
        process.join(timeout=2)
        self.assertFalse(host.engine.running)
        self.assertIsNotNone(host.engine.failure)
        with self.assertRaises(AudioProcessError):
            host.engine.set_master_gain(0.9)
        with self.assertRaises(AudioProcessError):
            host.save_session()
        with self.assertLogs("vcpi.host", level="WARNING"):
            host.shutdown()
        self.assertEqual(host.session_path.read_bytes(), previous)
        self.assertFalse(process.is_alive())
        self.assertTrue(all(not thread.is_alive() for thread in host.engine._threads))
        host.shutdown()

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires POSIX process termination")
    def test_track_crash_is_local_and_can_be_replaced(self):
        host = self.host
        first = self.load_track(0, "healthy")
        second = self.load_track(1, "crashing")
        self.assertNotEqual(first.worker_pid, second.worker_pid)
        self.assertNotEqual(first.worker_pid, host.engine.owner_pid)
        os.kill(second.worker_pid, signal.SIGKILL)
        with host.engine.state_lock:
            reported = host.engine._state_condition.wait_for(
                lambda: host.engine.tracks[1].worker_failure is not None,
                timeout=5,
            )
        self.assertTrue(reported)
        self.assertIsNone(host.engine.failure)
        failure = host.engine.tracks[1].worker_failure
        for _ in range(3):
            host.engine.enqueue_deck_clock(1, 120, 0, 0)
        failed = host.engine.request("diagnose")["tracks"][1]
        self.assertEqual(failed["worker_failure"], failure)
        host.engine.set_track_state(0, gain=0.375)
        self.assertEqual(host.engine.tracks[0].worker_pid, first.worker_pid)
        self.assertEqual(host.engine.tracks[0].gain, 0.375)
        replacement = self.load_track(1, "recovered")
        self.assertNotEqual(replacement.worker_pid, second.worker_pid)
        self.assertIsNone(replacement.worker_failure)
        host.save_session()
        saved = json.loads(host.session_path.read_text())
        self.assertEqual(saved["tracks"][0]["name"], "healthy")
        self.assertEqual(saved["tracks"][1]["name"], "recovered")

    @unittest.skipUnless(hasattr(signal, "SIGSTOP"), "requires POSIX process suspension")
    def test_hung_track_snapshot_preserves_session_and_output_owner(self):
        host = self.host
        track = self.load_track(0, "retained")
        host.save_session()
        previous = host.session_path.read_bytes()
        os.kill(track.worker_pid, signal.SIGSTOP)
        with self.assertRaises(RuntimeError):
            host.save_session()
        self.assertEqual(host.session_path.read_bytes(), previous)
        self.assertIsNone(host.engine.failure)
        host.engine.set_master_gain(0.375)
        self.assertEqual(host.engine.master_gain, 0.375)
        with host.engine.state_lock:
            reported = host.engine._state_condition.wait_for(
                lambda: host.engine.tracks[0].worker_failure is not None,
                timeout=5,
            )
        self.assertTrue(reported)

    @unittest.skipUnless(
        hasattr(signal, "SIGUSR1") and hasattr(signal, "SIGSTOP"),
        "requires POSIX signals",
    )
    def test_interrupted_track_rpc_retires_owners_and_preserves_good_session(self):
        host = self.host
        track = self.load_track(0, "retained")
        host.save_session()
        previous = host.session_path.read_bytes()
        os.kill(track.worker_pid, signal.SIGSTOP)

        def interrupt(signum, frame):
            raise KeyboardInterrupt

        previous_handler = signal.signal(signal.SIGUSR1, interrupt)
        timer = threading.Timer(0.05, os.kill, args=(os.getpid(), signal.SIGUSR1))
        try:
            timer.start()
            with self.assertRaises(KeyboardInterrupt):
                host.engine.sync_state()
        finally:
            timer.join()
            signal.signal(signal.SIGUSR1, previous_handler)
            host.shutdown(save=False)
        self.assertEqual(host.session_path.read_bytes(), previous)
        self.assertEqual(host.engine._process.exitcode, 0)
        self.assertTrue(all(not thread.is_alive() for thread in host.engine._threads))
        with self.assertRaises(ProcessLookupError):
            os.kill(track.worker_pid, 0)

    @unittest.skipUnless(hasattr(signal, "SIGSTOP"), "requires POSIX suspension")
    def test_hung_deck_command_leaves_another_deck_controllable(self):
        healthy = self.load_track(0, "healthy")
        stalled = self.load_track(1, "stalled")
        engine = self.host.engine
        os.kill(stalled.worker_pid, signal.SIGSTOP)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            engine.deck_command(1, "cue_set")
        engine.deck_command(0, "cue_set")
        self.assertIsNone(engine.failure)
        self.assertEqual(engine.tracks[0].worker_pid, healthy.worker_pid)
        self.assertTrue(engine.tracks[0].deck["cue_set"])

    @unittest.skipUnless(hasattr(signal, "SIGSTOP"), "requires POSIX suspension")
    def test_large_state_send_timeout_is_terminal_and_releases_transfer_thread(self):
        engine = self.host.engine
        os.kill(engine.owner_pid, signal.SIGSTOP)
        with self.assertRaises(AudioProcessError):
            engine._rpc("load_plugin_state", {
                "track_index": 0, "fx_index": None,
                "state": b"x" * (1024 * 1024),
            }, timeout=0.05)
        with self.assertRaises(AudioProcessError):
            engine.set_master_gain(0.4)
        engine.shutdown()
        self.assertFalse(engine._process.is_alive())
        self.assertTrue(all(not thread.is_alive() for thread in engine._threads))

    @unittest.skipUnless(hasattr(signal, "SIGSTOP"), "requires POSIX process suspension")
    def test_timed_out_rpc_is_terminal_not_a_late_accepted_change(self):
        engine = self.host.engine
        engine.set_master_gain(0.7)
        os.kill(engine.owner_pid, signal.SIGSTOP)
        with self.assertRaises(AudioProcessError):
            engine._rpc("set_master_gain", {"value": 0.2}, timeout=0.05)
        self.assertEqual(engine.master_gain, 0.7)
        with self.assertRaises(AudioProcessError):
            engine.set_master_gain(0.4)
        engine.shutdown()
        self.assertFalse(engine._process.is_alive())
        self.assertNotIn(engine.owner_pid, [child.pid for child in multiprocessing.active_children()])


if __name__ == "__main__":
    unittest.main()
