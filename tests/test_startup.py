"""Startup/session behavior with real host state and hardware-free device edges."""

import contextlib
import io
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _test_context import enter_context
from vcpi.audio.control import AudioEngine
from vcpi.audio.routes import AudioRoute
from vcpi.commands.cli import HostCLI
from vcpi.deps import HAS_MIDO
from vcpi.host import VcpiCore
from vcpi.link import LinkSync, validate_bpm
from vcpi.main import _boot_host, _build_parser, _cmd_serve
from vcpi.models import InstrumentTrack
from vcpi.presentation.screen_state import DecksState, TrackState, screen_state
from vcpi.sessions.snapshot import SESSION_VERSION


def route_data(name, channels=(1, 2)):
    return {"name": name, "hostapi_name": "Test", "channels": list(channels)}


class DeviceEngine(AudioEngine):
    """Keep real mixer state; replace only output hardware and process transport."""

    outputs = ("Built-in", "Studio Output")

    def __init__(self, sample_rate=44100, buffer_size=512):
        super().__init__(sample_rate, buffer_size)
        self.state_lock = self._lock
        self.audio_output_name = None
        self.listeners = []
        self.opened_outputs = []
        self.audio_devices = [
            dict(index=index, name=name, hostapi_name="Test", max_input_channels=0,
                 max_output_channels=4)
            for index, name in enumerate(self.outputs)
        ]
        self.opened_pairs = []
        self.output_channels = 0
        self.failure = None

    def add_state_listener(self, listener):
        self.listeners.append(listener)

    def remove_state_listener(self, listener):
        self.listeners.remove(listener)

    def sync_state(self):
        pass

    def request(self, operation, **arguments):
        if operation == "stop_audio":
            self._running = False
            self.output_channels = 0
            return
        if operation != "start_audio":
            raise AssertionError(operation)
        name = arguments["output_device"]["name"]
        if name not in self.outputs:
            raise ValueError("output unavailable")
        self.audio_output_name = name
        self.audio_output_index = self.outputs.index(name)
        pair = arguments["master_channels"]
        self.opened_pairs.append(pair)
        self.output_channels = max(pair)
        self.opened_outputs.append(name)
        self._running = True


class MidiHardware:
    names = ("Saved Keyboard", "Live Keyboard", "MIDI Mix")
    opened = []

    def get_port_count(self):
        return len(self.names)

    def get_port_name(self, index):
        return self.names[index]

    def open_port(self, index):
        self.opened.append(self.names[index])

    def get_message(self):
        return None

    def ignore_types(self, **kwargs):
        pass


    def send_message(self, data):
        pass

    def close_port(self):
        pass

    def delete(self):
        pass


class LinkHardware:
    created_tempos = []

    def __init__(self, bpm):
        self.tempo = bpm
        self.beat = 0.0
        self.enabled = False
        self.num_peers = 0
        self.playing = False
        self.created_tempos.append(bpm)

    def request_beat(self, beat):
        self.beat = beat

    def force_beat(self, beat):
        self.beat = beat


class StartupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "session.json"
        self.parser = _build_parser()
        enter_context(self, patch("vcpi.host.RemoteAudioEngine", DeviceEngine))
        enter_context(self, patch("vcpi.link.HAS_LINK", True))
        enter_context(self, patch("vcpi.link.aalink", SimpleNamespace(Link=LinkHardware)))
        enter_context(self, patch("vcpi.midi.HAS_RTMIDI", True))
        enter_context(self, patch("vcpi.midi.rtmidi", SimpleNamespace(
            MidiIn=MidiHardware, MidiOut=MidiHardware)))
        LinkHardware.created_tempos = []
        MidiHardware.opened = []

    def session(self, **fields):
        self.path.write_text(json.dumps({"version": SESSION_VERSION, **fields}))

    def boot(self, *options):
        args = self.parser.parse_args(["serve", "--session", str(self.path), *options])
        host = _boot_host(args)
        self.addCleanup(host.shutdown, save=False)
        return host

    def test_blocked_port_discovery_does_not_interrupt_deck_clock(self):
        scanning, release, fed = threading.Event(), threading.Event(), threading.Event()

        def blocked_ports():
            scanning.set()
            release.wait(2)
            return []

        def deck_clock(index, bpm, beat, sampled_at, *, generation):
            if index == 0 and generation == 7 and scanning.is_set() and not release.is_set():
                fed.set()

        with patch("vcpi.midi_ports._DISCOVERY_INTERVAL", 0.01):
            host = self.boot("--no-restore")
            tracks = [SimpleNamespace(source_type="deck", generation=7)]
            with (patch.object(host.engine, "enqueue_deck_clock", side_effect=deck_clock, create=True),
                  patch.object(host.engine, "tracks", tracks),
                  patch("vcpi.midi_ports.list_midi_input_ports", side_effect=blocked_ports)):
                try:
                    self.assertTrue(scanning.wait(1), "port monitor did not enter discovery")
                    self.assertTrue(fed.wait(1), "deck clock stalled during device enumeration")
                finally:
                    release.set()

    def test_follow_starts_on_overview_after_restore_then_tracks_live_controls(self):
        self.session(focus=3)
        host = self.boot()
        host._stop_deck_clock()
        self.assertEqual(host.track_focus.snapshot()[0], 2)
        self.assertEqual(host.screen_pages.snapshot(), ("overview", "follow"))
        tracks = host.engine.tracks.copy()
        tracks[1] = InstrumentTrack("Deck", "/deck", object(), source_type="deck")
        with patch.object(host.engine, "tracks", tracks):
            host.track_focus.select(0)
            self.assertEqual(host.screen_pages.page, "track")
            host.track_focus.select(1)
            self.assertEqual(host.screen_pages.page, "decks")
            host.midi.midimix.on_midi(([0x90, 26, 127], 0))
            self.assertEqual((host.screen_pages.page, host.midi.midimix.bank_offset), ("mixer", 8))
            host.midi.xonek2.on_midi(([0x9E, 41, 127], 0))
            self.assertIsInstance(screen_state(host), DecksState)
            self.assertEqual(host.track_focus.snapshot()[0], 1)
            bpm = host.timeline.cached_snapshot.bpm
            host.midi.xonek2.on_midi(([0x9E, 31, 127], 0))  # Tap L, then turn the lower-right encoder.
            host.midi.xonek2.on_midi(([0x8E, 31, 127], 0))
            host.midi.xonek2.on_midi(([0xBE, 21, 3], 0))
            self.assertAlmostEqual(host.timeline.cached_snapshot.bpm, bpm + 0.3)
            self.assertEqual(host.screen_pages.page, "overview")

    def test_selecting_the_same_track_returns_follow_to_the_focused_track(self):
        host = self.boot("--no-restore")
        cli = HostCLI(host, stdout=io.StringIO(), owns_host=False)
        focus_before = host.track_focus.snapshot()
        selectors = {
            "MIDI Mix": lambda: host.midi.midimix.on_midi(([0x90, 3, 127], 0)),
            "Xone:K2": lambda: host.midi.xonek2.on_midi(([0x9E, 40, 127], 0)),
            "focus": lambda: cli.onecmd("focus 1"),
            ".focus": lambda: cli.onecmd("set 1 .focus on"),
        }
        if HAS_MIDO:
            selectors["BeatStep Pro"] = lambda: host.midi.beatstep.on_midi(([0xBF, 20, 127], 0))
        for control, select in selectors.items():
            with self.subTest(control=control):
                host.screen_pages.activity("mixer")
                select()
                self.assertEqual(screen_state(host), TrackState(1, "Empty track", "NO SOURCE"))
                self.assertEqual(host.track_focus.snapshot(), focus_before)

        host.screen_pages.activity("mixer")
        host.midi.xonek2.on_midi(([0xBE, 20, 1], 0))  # No phase control on an empty track.
        self.assertEqual(host.track_focus.snapshot(), focus_before)
        self.assertEqual(host.screen_pages.snapshot(), ("mixer", "follow"))
        host.screen_pages.select("overview")
        selectors["MIDI Mix"]()
        self.assertEqual(host.screen_pages.snapshot(), ("overview", "pinned"))
        host.screen_pages.enable_auto()
        selectors["MIDI Mix"]()
        self.assertEqual(host.screen_pages.snapshot(), ("overview", "auto"))

    def test_restore_preserves_setup_and_reopens_saved_audio(self):
        self.session(bpm=93, link_enabled=True, master_gain=0.45,
                     sample_rate=22050, buffer_size=64,
                     connections={"audio_output": route_data("Studio Output", (4, 3))})
        host = self.boot()
        self.assertEqual(host.link.bpm, 93)
        self.assertTrue(host.link.enabled)
        self.assertEqual(host.engine.master_gain, 0.45)
        self.assertEqual((host.sample_rate, host.buffer_size), (44100, 512))
        self.assertEqual(host.outputs.preferred_master_route, AudioRoute("Studio Output", "Test", (4, 3)))
        self.assertTrue(host.engine.running)
        self.assertEqual(host.engine.opened_outputs, ["Studio Output"])
        self.assertEqual(host.engine.opened_pairs, [(4, 3)])
        self.assertEqual(host.outputs.master_name, "Studio Output")

    def test_stopped_link_enable_seeds_local_tap_and_continuous_phase_before_acquisition(self):
        host = self.boot("--no-restore")
        host._stop_deck_clock()
        timeline = host.timeline
        now = timeline.snapshot().time

        def clock():
            return now

        with patch.object(timeline, "_clock", clock), patch("vcpi.link.time", SimpleNamespace(monotonic=clock)):
            timeline.start()
            timeline.stop()
            timeline.tap_tempo()
            now += 0.6
            timeline.tap_tempo()
            timeline.select_source("link")
            now += 1.5
            self.assertEqual(timeline.bpm, 100)
            self.assertNotEqual(host.link.bpm, 100)
            phase = timeline.clock_timeline()[1]
            host.start_link()
            sample = timeline.snapshot()
            self.assertEqual(sample.active_source, "link")
            self.assertFalse(sample.running)
            self.assertEqual(sample.beat, 0)
            self.assertEqual(sample.bpm, 100)
            self.assertAlmostEqual(timeline.clock_timeline()[1], phase)

    def test_failed_phase_seed_does_not_publish_a_partially_initialized_link(self):
        host = self.boot("--no-restore", "--clock-source", "link")
        host.timeline.stop()
        peer = LinkHardware(87)

        def reject_phase(beat):
            self.assertEqual(host.timeline.snapshot().active_source, "internal")
            raise RuntimeError("phase unavailable")

        with patch.object(host.link, "_make_link", return_value=peer), \
                patch.object(peer, "request_beat", reject_phase), \
                self.assertRaisesRegex(RuntimeError, "phase unavailable"):
            host.start_link()
        self.assertFalse(peer.enabled)
        self.assertFalse(host.link.enabled)
        self.assertEqual(host.timeline.bpm, 120)
        host.start_link()
        self.assertEqual(host.timeline.active_source, "link")

    def test_repeated_enable_does_not_reseed_an_existing_link_session(self):
        host = self.boot("--no-restore", "--link", "--clock-source", "internal")
        peer = host.link._link
        peer.tempo, peer.beat, peer.playing = 91, 23.5, False
        host.start_link()
        self.assertEqual((peer.tempo, peer.beat, peer.playing), (91, 23.5, False))

    def test_joining_link_keeps_peer_tempo_and_transport_and_never_forces_phase(self):
        host = self.boot("--no-restore")
        peer = LinkHardware(87)
        peer.num_peers = 1
        peer.playing = False
        with patch.object(host.link, "_make_link", return_value=peer), \
                patch.object(peer, "force_beat", side_effect=AssertionError("forced peer phase")):
            host.start_link()
        self.assertEqual(peer.tempo, 87)
        self.assertFalse(peer.playing)

    def test_restoring_local_tempo_does_not_edit_an_existing_link_session(self):
        host = self.boot("--no-restore", "--link", "--clock-source", "link")
        host._stop_deck_clock()
        host.timeline.stop()
        peer = host.link._link
        peer.num_peers, peer.tempo, peer.beat = 1, 87, 12.5
        self.assertEqual(host.timeline.active_source, "link")
        self.session(link_enabled=True, bpm=112, clock_source="internal")
        self.assertEqual(host.restore_session(start_audio=False).errors, ())
        self.assertEqual(host.timeline.bpm, 112)
        self.assertEqual((peer.tempo, peer.beat, peer.playing), (87, 12.5, False))
        host.timeline.bpm = 117
        self.assertEqual(peer.tempo, 117)

    def test_failed_link_restore_retries_after_checkpoint_and_shutdown(self):
        self.session(link_enabled=True, bpm=112)
        with patch("vcpi.link.HAS_LINK", False), self.assertLogs("vcpi.sessions.persistence", "WARNING"):
            host = self.boot()
        self.assertFalse(host.link.enabled)
        host.timeline.bpm = 117
        host.save_session()
        saved = json.loads(self.path.read_text())
        self.assertTrue(saved["link_enabled"])
        self.assertEqual(saved["bpm"], 117)
        host.shutdown()
        restored = self.boot()
        self.assertTrue(restored.link.enabled)
        self.assertEqual(restored.link.bpm, 117)

    def test_explicit_cut_cancels_pending_startup_link(self):
        with patch.object(LinkSync, "_make_link", side_effect=RuntimeError("unavailable")), \
                self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--no-restore", "--link")
        self.assertFalse(host.link.enabled)
        host.save_session()
        self.assertTrue(json.loads(self.path.read_text())["link_enabled"])
        HostCLI(host, stdout=io.StringIO(), owns_host=False).onecmd("ableton cut")
        host.shutdown()
        self.assertFalse(self.boot().link.enabled)

    def test_periodic_scan_recovers_late_master_by_name_and_backend(self):
        self.session(connections={"audio_output": route_data("Studio Output", (4, 3))})
        with patch.object(DeviceEngine, "outputs", ("Built-in",)), \
                self.assertLogs("vcpi.sessions.persistence", "WARNING"):
            host = self.boot()
        self.assertIsNone(host.outputs.master_name)
        studio = dict(host.engine.audio_devices[0], name="Studio Output", index=9)
        wrong_backend = dict(studio, hostapi_name="Other")
        opened = threading.Event()
        request = host.engine.request
        attempts = 0

        def signal_open(operation, **arguments):
            nonlocal attempts
            if operation == "start_audio":
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("interface is present but busy")
            request(operation, **arguments)
            if operation == "start_audio":
                opened.set()

        with patch.object(host.engine, "request", side_effect=signal_open), \
                patch("vcpi.audio.outputs._AUDIO_RETRY_INTERVAL", 0.01), \
                patch("vcpi.audio.outputs.cue_audio._probe_devices", side_effect=[
                    [wrong_backend], RuntimeError("probe busy"), [studio], [studio],
                ]) as probe:
            try:
                host.outputs.start_recovery()
                self.assertTrue(opened.wait(2), "late master was not opened")
            finally:
                host.outputs.stop_recovery()
            host.outputs.retry_pending()
        self.assertEqual(probe.call_count, 4)
        self.assertEqual(attempts, 2)
        self.assertEqual(host.outputs.master_name, "Studio Output")
        self.assertEqual(host.engine.opened_outputs, ["Studio Output"])
        self.assertEqual(host.engine.opened_pairs, [(4, 3)])

    def test_late_explicit_master_never_opens_saved_route(self):
        self.session(connections={"audio_output": route_data("Built-in")})
        with patch.object(DeviceEngine, "outputs", ("Built-in",)), \
                self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--output", "Studio Output")
        self.assertIsNone(host.outputs.master_name)
        studio = dict(host.engine.audio_devices[0], name="Studio Output", index=9)
        with patch("vcpi.audio.outputs.cue_audio._probe_devices", return_value=[studio]):
            host.outputs.retry_pending()
        self.assertEqual(host.engine.opened_outputs, ["Studio Output"])
        self.assertEqual(host.engine.opened_pairs, [(1, 2)])

    def test_partial_session_retains_unavailable_master_identity_and_channel_order(self):
        target = route_data("Studio Output", (4, 3))
        self.session(connections={"audio_output": target})
        with patch.object(DeviceEngine, "outputs", ("Built-in",)), \
                self.assertLogs("vcpi.sessions.persistence", "WARNING"):
            host = self.boot()
            self.session(master_gain=0.25)
            host.restore_session()
            host.save_session()
            self.assertEqual(json.loads(self.path.read_text())["connections"]["audio_output"], target)
            host.shutdown()
        restored = self.boot()
        self.assertEqual(restored.engine.opened_outputs, ["Studio Output"])
        self.assertEqual(restored.engine.opened_pairs, [(4, 3)])
        self.assertEqual(restored.engine.master_gain, 0.25)

    def test_pending_override_survives_partial_load_and_restart_until_resolved(self):
        self.session(connections={"audio_output": route_data("Built-in")})
        with patch.object(DeviceEngine, "outputs", ("Built-in",)):
            with self.assertLogs("vcpi.main", "WARNING"):
                host = self.boot("--output", "Test::Studio Output")
            host.save_session()
            self.assertEqual(host.engine.opened_outputs, [])
            with self.assertLogs("vcpi.sessions.persistence", "WARNING"):
                host.restore_session()
                self.session(bpm=101)
                host.restore_session()
            self.assertEqual(host.engine.opened_outputs, [])
            host.shutdown()
        restored = self.boot()
        self.assertEqual(restored.engine.opened_outputs, ["Studio Output"])
        self.assertEqual(restored.engine.opened_pairs, [(1, 2)])
        restored.shutdown()
        self.assertEqual(json.loads(self.path.read_text())["connections"]["audio_output"],
                         route_data("Studio Output"))

    def test_explicit_session_stop_cancels_pending_override(self):
        with patch.object(DeviceEngine, "outputs", ("Built-in",)), self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--output", "Studio Output")
        self.session(connections={"audio_output": None})
        host.restore_session()
        host.shutdown()
        self.assertEqual(self.boot().engine.opened_outputs, [])

    def test_failed_load_resumes_pending_master_recovery(self):
        with patch.object(DeviceEngine, "outputs", ("Built-in",)), self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--output", "Studio Output")
        self.session(connections={"audio_output": None}, routing={"1": 1})
        with patch.object(host, "route", side_effect=RuntimeError("MIDI unavailable")), \
                self.assertRaisesRegex(RuntimeError, "MIDI unavailable"):
            host.restore_session()
        studio = dict(host.engine.audio_devices[0], name="Studio Output", index=9)
        with patch("vcpi.audio.outputs.cue_audio._probe_devices", return_value=[studio]):
            host.outputs.retry_pending()
        self.assertEqual(host.engine.opened_outputs, ["Studio Output"])

    def test_empty_track_inputs_round_trip_and_clear_independently(self):
        host = self.boot("--no-restore")
        host.engine.audio_devices[1]["max_input_channels"] = 8
        output = io.StringIO()
        cli = HostCLI(host, stdout=output, owns_host=False)
        cli.onecmd('set 1 .in "Studio Output" 1 2')
        cli.onecmd('set 16 .in "Studio Output" 8 7')
        self.assertNotIn("Error:", output.getvalue())
        host.save_session()
        saved = json.loads(self.path.read_text())["connections"]
        self.assertEqual(saved["track_inputs"], {
            "1": route_data("Studio Output"), "16": route_data("Studio Output", (8, 7)),
        })
        self.assertEqual(saved["direct_outputs"], {})

        restored = self.boot()
        output = io.StringIO()
        cli = HostCLI(restored, stdout=output, owns_host=False)
        cli.onecmd("get 16 --all")
        self.assertIn(".in = 'Test::Studio Output' 8 7", output.getvalue())
        cli.onecmd("set 16 .in off")
        restored.save_session()
        self.assertEqual(json.loads(self.path.read_text())["connections"]["track_inputs"],
                         {"1": route_data("Studio Output")})
        self.session(connections={})
        restored.restore_session()
        self.assertEqual(restored.outputs.input_preferences, {})

    def test_failed_load_keeps_previous_direct_preferences(self):
        saved = {"1": route_data("Missing", (8, 7)), "16": route_data("Missing", (11, 12))}
        inputs = {"2": route_data("Missing", (2, 1))}
        self.session(connections={"direct_outputs": saved, "track_inputs": inputs})
        with self.assertLogs("vcpi.sessions.persistence", "WARNING"):
            host = self.boot()
        self.session(connections={"direct_outputs": {"4": route_data("Built-in")}}, routing={"1": 1})
        with patch.object(host, "route", side_effect=RuntimeError("MIDI unavailable")), \
                self.assertRaisesRegex(RuntimeError, "MIDI unavailable"):
            host.restore_session()
        self.assertEqual(host.outputs.direct_preferences, {
            0: AudioRoute("Missing", "Test", (8, 7)), 15: AudioRoute("Missing", "Test", (11, 12)),
        })
        recovered = self.path.with_name("recovered.json")
        host.save_session(str(recovered))
        connections = json.loads(recovered.read_text())["connections"]
        self.assertEqual(connections["direct_outputs"], saved)
        self.assertEqual(connections["track_inputs"], inputs)

    def test_override_conflict_keeps_direct_route_pending_across_restart(self):
        direct = AudioRoute("Built-in", "Test", (3, 2))
        self.session(connections={"audio_output": route_data("Studio Output"),
                                  "direct_outputs": {"5": direct.saved()}})
        with self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--output", "Built-in")
        self.assertEqual(host.outputs.master_name, "Built-in")
        self.assertEqual(host.outputs.direct_preferences, {4: direct})
        host.shutdown()
        with self.assertLogs("vcpi.sessions.persistence", "WARNING"):
            restored = self.boot()
        self.assertEqual(restored.outputs.master_name, "Built-in")
        self.assertEqual(restored.outputs.direct_preferences, {4: direct})

    def test_stopping_master_during_scan_cancels_pending_open(self):
        self.session(connections={"audio_output": route_data("Studio Output")})
        with patch.object(DeviceEngine, "outputs", ("Built-in",)), \
                self.assertLogs("vcpi.sessions.persistence", "WARNING"):
            host = self.boot()
        studio = dict(host.engine.audio_devices[0], name="Studio Output", index=9)

        def stop_during_scan():
            host.outputs.stop_master()
            return [studio]

        with patch("vcpi.audio.outputs.cue_audio._probe_devices", side_effect=stop_during_scan) as probe:
            host.outputs.retry_pending()
            host.outputs.retry_pending()
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(host.engine.opened_outputs, [])
        self.assertIsNone(host.outputs.preferred_master_route)

    def test_loading_resumes_the_new_set_before_waiting_for_missing_midi(self):
        host = self.boot("--no-restore", "--output", "Built-in")
        self.session(focus=3, master_gain=0.4, connections={
            "audio_output": route_data("Studio Output"), "midi_inputs": ["Offline"]})
        during_retry = []

        def wait_for_port(_):
            during_retry.append((host.engine.running, host.outputs.master_name,
                                 host.engine.master_gain, host.track_focus.snapshot()[0]))

        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=wait_for_port)),
              self.assertLogs("vcpi.sessions.persistence", "WARNING")):
            result = host.restore_session()
        self.assertIn("Offline", "; ".join(result.warnings))
        self.assertTrue(during_retry)
        self.assertEqual(set(during_retry), {(True, "Studio Output", 0.4, 2)})
        self.assertEqual(host.engine.opened_outputs, ["Built-in", "Studio Output"])

    def test_aborted_midi_retry_does_not_roll_back_live_audio(self):
        host = self.boot("--no-restore", "--output", "Built-in")
        self.session(connections={
            "audio_output": route_data("Studio Output"), "midi_inputs": ["Offline"]})
        original = self.path.read_bytes()

        def interrupted(_):
            raise RuntimeError("MIDI retry interrupted")

        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=interrupted)),
              self.assertRaisesRegex(RuntimeError, "MIDI retry interrupted")):
            host.restore_session(str(self.path))
        self.assertEqual(host.outputs.master_name, "Studio Output")
        self.assertEqual(host.outputs.preferred_master_route, AudioRoute("Studio Output", "Test", (1, 2)))
        host.shutdown()
        self.assertEqual(self.path.read_bytes(), original)

    def test_periodic_scan_respects_a_session_loaded_without_audio(self):
        direct = AudioRoute("Studio Output", "Test", (4, 3))
        self.session(connections={"audio_output": route_data("Studio Output"),
                                  "direct_outputs": {"16": direct.saved()}})
        host = self.boot("--no-restore")
        host.restore_session(start_audio=False)
        with patch("vcpi.audio.outputs.cue_audio._probe_devices", return_value=host.engine.audio_devices) as probe:
            host.outputs.retry_pending()
        probe.assert_not_called()
        self.assertEqual(host.engine.opened_outputs, [])
        self.assertEqual(host.outputs.direct_preferences, {15: direct})
        self.session(tracks=[])
        host.restore_session(start_audio=False)
        self.assertEqual(host.outputs.direct_preferences, {})

    def test_explicit_settings_override_without_opening_saved_devices(self):
        self.session(bpm=93, link_enabled=True, connections={
            "audio_output": route_data("Saved unavailable output"), "midi_inputs": ["Saved Keyboard"],
            "midi_mix_in": "Saved Keyboard", "midi_mix_out": "Saved Keyboard"})
        host = self.boot("--bpm", "147", "--no-link", "--output", "Studio Output",
                         "--midi-input", "Live Keyboard",
                         "--midimix-input", "MIDI Mix", "--midimix-output", "MIDI Mix",
                         "--sample-rate", "48000", "--buffer-size", "256")
        self.assertEqual(host.link.bpm, 147)
        self.assertFalse(host.link.enabled)
        self.assertEqual(LinkHardware.created_tempos, [])
        self.assertEqual(host.midi.input_names, ["Live Keyboard"])
        self.assertEqual(host.midi.midimix.input_port_name, "MIDI Mix")
        self.assertEqual(host.midi.midimix.output_port_name, "MIDI Mix")
        self.assertNotIn("Saved Keyboard", MidiHardware.opened)
        self.assertEqual(host.engine.opened_outputs, ["Studio Output"])
        self.assertTrue(host.engine.running)
        self.assertEqual((host.sample_rate, host.buffer_size), (48000, 256))
        self.assertEqual(host.outputs.master_name, "Studio Output")

    def test_explicit_controller_inputs_override_only_matching_saved_generic_ports(self):
        self.session(connections={
            "midi_inputs": ["Saved Keyboard", "BeatStep 21:0", "MIDI Mix"],
            "midi_mix_out": "MIDI Mix", "xonek2_in": "Live Keyboard",
        })
        names = list(MidiHardware.names)
        with (patch.object(MidiHardware, "names", names),
              patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: names.append("BeatStep 31:0")))):
            host = self.boot("--beatstep-input", "BeatStep 31:0", "--midimix-input", "MIDI Mix")
            self.assertEqual(host.midi.input_names, ["Saved Keyboard"])
            self.assertEqual(host.midi.beatstep.input_port_name, "BeatStep 31:0")
            self.assertEqual(host.midi.midimix.input_port_name, "MIDI Mix")
            self.assertEqual(host.midi.midimix.output_port_name, "MIDI Mix")
            self.assertEqual(host.midi.xonek2.input_port_name, "Live Keyboard")
            self.assertCountEqual(MidiHardware.opened, [*names, "MIDI Mix"])
            host.shutdown()
            restored = self.boot()
            self.assertEqual(restored.midi.input_names, ["Saved Keyboard"])
            self.assertEqual(restored.midi.beatstep.input_port_name, "BeatStep 31:0")
            self.assertEqual(restored.midi.midimix.input_port_name, "MIDI Mix")

    def test_explicit_generic_inputs_override_saved_controllers_but_not_led_outputs(self):
        self.session(connections={
            "midi_mix_in": "MIDI Mix", "midi_mix_out": "MIDI Mix",
            "xonek2_in": "Saved Keyboard", "xonek2_out": "Saved Keyboard",
            "beatstep_in": "BeatStep 21:0",
        })
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "BeatStep 31:0")):
            host = self.boot("--midi-input", "MIDI Mix", "Saved Keyboard", "--midi-input", "BeatStep 31:0")
            self.assertEqual(host.midi.input_names, ["MIDI Mix", "Saved Keyboard", "BeatStep 31:0"])
            self.assertIsNone(host.midi.midimix.input_port_name)
            self.assertIsNone(host.midi.xonek2.input_port_name)
            self.assertIsNone(host.midi.beatstep.input_port_name)
            self.assertEqual(host.midi.midimix.output_port_name, "MIDI Mix")
            self.assertEqual(host.midi.xonek2.output_port_name, "Saved Keyboard")
            self.assertCountEqual(MidiHardware.opened, [*host.midi.input_names, "MIDI Mix", "Saved Keyboard"])

    def test_offline_explicit_input_supersedes_the_same_saved_role_selector(self):
        self.session(connections={"midi_inputs": ["Saved Keyboard", "Offline"]})
        with self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--beatstep-input", "Offline")
        host.shutdown()
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Offline")):
            restored = self.boot()
            self.assertEqual(restored.midi.input_names, ["Saved Keyboard"])
            self.assertEqual(restored.midi.beatstep.input_port_name, "Offline")

    def test_deferred_explicit_beatstep_supersedes_renumbered_generic_on_arrival(self):
        self.session(connections={"midi_inputs": ["Saved Keyboard", "Pads 21:0"]})
        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: None)),
              self.assertLogs("vcpi", "WARNING")):
            host = self.boot("--beatstep-input", "Pads 31:0")
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Pads 31:0")):
            host.midi.discover_beatstep()
            self.assertEqual(host.midi.beatstep.input_port_name, "Pads 31:0")
            host.shutdown()
            restored = self.boot()
            self.assertEqual(restored.midi.input_names, ["Saved Keyboard"])
            self.assertEqual(restored.midi.beatstep.input_port_name, "Pads 31:0")

    def test_saved_exact_beatstep_does_not_follow_an_explicit_renumbered_mix(self):
        self.session(connections={"beatstep_in": "Pads 21:0", "beatstep_in_exact": True})
        with patch.object(MidiHardware, "names", ("Pads 31:0",)):
            with self.assertLogs("vcpi.sessions.persistence", "WARNING"):
                host = self.boot("--midimix-input", "Pads 31:0")
            self.assertEqual(host.midi.midimix.input_port_name, "Pads 31:0")
            self.assertTrue(host.midi.beatstep_input_exact)
        with patch.object(MidiHardware, "names", ("Pads 21:0", "Pads 31:0")):
            host.midi.discover_beatstep()
            self.assertEqual(host.midi.beatstep.input_port_name, "Pads 21:0")

    def test_omitted_midi_connections_restore_and_link_uses_explicit_tempo(self):
        self.session(bpm=83, link_enabled=True, connections={
            "midi_inputs": ["Saved Keyboard"], "midi_mix_in": "MIDI Mix",
            "midi_mix_out": "MIDI Mix"})
        host = self.boot("--bpm", "151")
        self.assertEqual(host.link.bpm, 151)
        self.assertEqual(host.midi.input_names, ["Saved Keyboard"])
        self.assertEqual(host.midi.midimix.input_port_name, "MIDI Mix")
        self.assertEqual(host.midi.midimix.output_port_name, "MIDI Mix")
        self.assertEqual(LinkHardware.created_tempos, [151])

    def test_unavailable_midi_inputs_and_mix_survive_checkpoint_and_restart(self):
        self.session(connections={"midi_inputs": ["Keys 21:0", "Live Keyboard"],
                                  "midi_mix_in": "Mix 21:1", "midi_mix_out": "Mix 21:2"})
        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: None)),
              self.assertLogs("vcpi.sessions.persistence", "WARNING")):
            host = self.boot()
        self.assertEqual(host.midi.input_names, ["Live Keyboard"])
        self.assertIsNone(host.midi.midimix.input_port_name)
        self.assertIsNone(host.midi.midimix.output_port_name)
        host.timeline.bpm = 117
        host.save_session()
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["bpm"], 117)
        self.assertEqual(saved["connections"]["midi_inputs"], ["Keys 21:0", "Live Keyboard"])
        host.shutdown()

        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Mix 28:2", "Keys 28:0", "Mix 28:1")):
            restored = self.boot()
            self.assertEqual(restored.midi.input_names, ["Keys 28:0", "Live Keyboard"])
            self.assertEqual(restored.midi.midimix.input_port_name, "Mix 28:1")
            self.assertEqual(restored.midi.midimix.output_port_name, "Mix 28:2")
            restored.shutdown()
        ports = json.loads(self.path.read_text())["connections"]
        self.assertEqual(ports["midi_inputs"], ["Keys 28:0", "Live Keyboard"])
        self.assertEqual(ports["midi_mix_in"], "Mix 28:1")
        self.assertEqual(ports["midi_mix_out"], "Mix 28:2")

    def test_unavailable_midi_overrides_can_be_stopped_or_reassigned(self):
        self.session(connections={"midi_inputs": ["Saved Keyboard"],
                                  "midi_mix_in": "Saved Keyboard", "midi_mix_out": "Saved Keyboard"})
        with self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--midi-input", "Keys 21:0", "Offline", "--midimix-input", "Mix In",
                             "--midimix-output", "Mix Out")
        host.save_session()
        ports = json.loads(self.path.read_text())["connections"]
        self.assertEqual(ports["midi_inputs"], ["Keys 21:0", "Offline"])
        self.assertEqual(ports["midi_mix_in"], "Mix In")
        self.assertEqual(ports["midi_mix_out"], "Mix Out")
        host.midi.close_input("Offline")
        host.midi.close_mixer("output")
        host.midi.open_mixer("input", "MIDI Mix")
        with patch.object(MidiHardware, "names", ("Keys 28:0", "Keys 28:1")):
            host.midi.open_input("Keys 28:0")
            host.midi.open_input("Keys 28:1")
            host.midi.close_input("Keys 28:1")
        host.shutdown()
        ports = json.loads(self.path.read_text())["connections"]
        self.assertEqual(ports["midi_inputs"], ["Keys 28:0"])
        self.assertEqual(ports["midi_mix_in"], "MIDI Mix")
        self.assertIsNone(ports["midi_mix_out"])

    def test_reassigning_disconnected_midi_inputs_survives_restart(self):
        self.session(connections={
            "midi_inputs": ["Saved Keyboard", "Controls 21:0"], "midi_mix_in": "Pads",
            "midi_mix_out": "MIDI Mix", "beatstep_in": "Keys",
        })
        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: None)),
              self.assertLogs("vcpi.sessions.persistence", "WARNING")):
            host = self.boot()
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Controls 28:0", "Pads", "Keys")):
            host.midi.open_xonek2("input", "Pads")
            host.midi.open_input("Keys")
            self.assertFalse(host.midi.preferred_beatstep_input)
            host.midi.open_beatstep("Controls 28:0")
            host.shutdown()
            restored = self.boot()
            self.assertEqual(restored.midi.input_names, ["Saved Keyboard", "Keys"])
            self.assertIsNone(restored.midi.midimix.input_port_name)
            self.assertEqual(restored.midi.midimix.output_port_name, "MIDI Mix")
            self.assertEqual(restored.midi.beatstep.input_port_name, "Controls 28:0")
            self.assertEqual(restored.midi.xonek2.input_port_name, "Pads")

    def test_loading_session_replaces_active_and_pending_midi_ports(self):
        with self.assertLogs("vcpi.main", "WARNING"):
            host = self.boot("--midi-input", "Offline", "Live Keyboard",
                             "--midimix-input", "MIDI Mix", "--midimix-output", "Offline")
        self.session(connections={"midi_inputs": ["Saved Keyboard"],
                                  "midi_mix_in": "Offline Mix", "midi_mix_out": None})
        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: None)),
              self.assertLogs("vcpi.sessions.persistence", "WARNING")):
            host.restore_session()
        self.assertEqual(host.midi.input_names, ["Saved Keyboard"])
        self.assertIsNone(host.midi.midimix.input_port_name)
        host.shutdown()
        ports = json.loads(self.path.read_text())["connections"]
        self.assertEqual(ports["midi_inputs"], ["Saved Keyboard"])
        self.assertEqual(ports["midi_mix_in"], "Offline Mix")
        self.assertIsNone(ports["midi_mix_out"])

    def test_loading_reassigns_old_controller_inputs_before_opening_generic_ports(self):
        host = self.boot("--no-restore")
        host.midi.open_beatstep("Saved Keyboard")
        host.midi.open_xonek2("input", "Live Keyboard")
        self.session(connections={"beatstep_in": "Replacement BeatStep", "xonek2_in": None,
                                  "midi_inputs": ["Saved Keyboard", "Live Keyboard"]})

        with (patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: None)),
              self.assertLogs("vcpi.sessions.persistence", "WARNING")):
            host.restore_session()
        self.assertEqual(host.midi.input_names, ["Saved Keyboard", "Live Keyboard"])
        self.assertIsNone(host.midi.beatstep.input_port_name)
        self.assertIsNone(host.midi.xonek2.input_port_name)
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Replacement BeatStep")):
            host.midi.discover_beatstep()
        self.assertEqual(host.midi.beatstep.input_port_name, "Replacement BeatStep")

    @unittest.skipUnless(HAS_MIDO, "requires MIDI messages")
    def test_retained_midi_port_cannot_play_a_track_during_session_replacement(self):
        host = self.boot("--no-restore", "--midi-input", "Saved Keyboard")
        host.route(0, 0)
        controller, = host.midi.inputs
        hardware = controller._port._port
        pending, drained = threading.Event(), threading.Event()
        sent = False

        def poll():
            nonlocal sent
            if pending.is_set():
                pending.clear()
                sent = True
                return [0x90, 60, 100], 0
            if sent:
                sent = False
                drained.set()
            return None

        def play_note():
            drained.clear()
            pending.set()
            self.assertTrue(drained.wait(2))

        def publish_replacement(*args):
            host.engine.tracks[0] = InstrumentTrack("New", "new.vst3", None, source_type="vcv")
            play_note()

        self.session(tracks=[{"kind": "vcv"}], routing={"1": 1},
                     connections={"midi_inputs": ["Saved Keyboard"]})
        with (patch.object(hardware, "get_message", side_effect=poll),
              patch.object(host.engine, "enqueue_midi") as midi,
              patch("vcpi.sessions.restore._restore_tracks", side_effect=publish_replacement)):
            self.assertEqual(host.restore_session(start_audio=False).errors, ())
            midi.assert_not_called()
            play_note()
            midi.assert_called_once()

    @unittest.skipUnless(HAS_MIDO, "requires MIDI messages")
    def test_loading_releases_previous_sequence_gate_before_retiring_its_track(self):
        from vcpi.deps import mido

        host = self.boot("--no-restore")
        host.outputs.start_master("Built-in")
        host.engine.tracks[0] = InstrumentTrack("Outgoing", "", None, source_type="pd", generation=8)
        host.sequencer.set_bank(0, ["C4"])
        deliveries = []

        def remove_track(index):
            deliveries.append(("retired", host.engine.tracks[index].generation))
            host.engine.tracks[index] = None

        with (patch.object(host.sequencer, "_run", host.sequencer._stop_event.wait),
              patch.object(host.engine, "enqueue_midi",
                           side_effect=lambda _, message, generation: deliveries.append((message.type, generation))),
              patch.object(host, "remove_instrument", side_effect=remove_track)):
            host.sequencer.link(0, 0)
            host.sequencer._tick(replace(host.timeline.snapshot(), beat=4), mido)
            self.session(tracks=[None])
            host.restore_session()

        self.assertEqual(deliveries, [("note_on", 8), ("note_off", 8), ("retired", 8)])

    def test_unrestorable_sequence_bank_preserves_checkpoint_and_valid_banks(self):
        self.session(sequences=[{"notes": ["C4"]}, {"notes": ["not a note"]}])
        original = self.path.read_bytes()
        host = self.boot("--no-restore")
        result = host.restore_session()
        self.assertIn("sequence bank 2", "; ".join(result.errors))
        self.assertEqual(host.sequencer.banks[0].notes, [60])
        self.assertIsNone(host.sequencer.banks[1])
        host.shutdown()
        self.assertEqual(self.path.read_bytes(), original)

    def test_application_failure_reopens_live_output_and_preserves_checkpoint(self):
        self.session(master_gain=0.6)
        original = self.path.read_text()
        host = self.boot()
        host.outputs.start_master("Built-in")
        named = self.path.with_name("named.json")
        named.write_text(json.dumps({"version": SESSION_VERSION, "routing": {"1": 1}}))
        with patch.object(host, "route", side_effect=RuntimeError("MIDI routing unavailable")):
            with self.assertRaisesRegex(RuntimeError, "MIDI routing unavailable"):
                host.restore_session(str(named))
        self.assertEqual(host.outputs.master_name, "Built-in")
        host.shutdown()
        self.assertEqual(self.path.read_text(), original)

    def test_failed_named_application_does_not_leave_bare_save_target(self):
        host = self.boot("--no-restore")
        previous = self.path.with_name("previous.json")
        previous.write_text(json.dumps({"version": SESSION_VERSION, "master_gain": 0.6}))
        original = previous.read_bytes()
        incoming = self.path.with_name("incoming.json")
        incoming.write_text(json.dumps({"version": SESSION_VERSION, "master_gain": 0.2, "routing": {"1": 1}}))
        invalid = self.path.with_name("invalid.json")
        invalid.write_text(json.dumps({"version": 0}))
        stream = io.StringIO()
        cli = HostCLI(host, stdout=stream, owns_host=False)

        cli.onecmd(f'load "{previous}"')
        cli.onecmd(f'load "{invalid}"')
        self.assertEqual(host.loaded_session_path, previous)
        with patch.object(host, "route", side_effect=RuntimeError("MIDI routing unavailable")):
            cli.onecmd(f'load "{incoming}"')
        self.assertAlmostEqual(host.engine.master_gain, 0.2)
        cli.onecmd("save")
        self.assertIn("no session loaded", stream.getvalue())
        self.assertEqual(previous.read_bytes(), original)

    def test_rejected_startup_checkpoint_survives_autosave_and_shutdown(self):
        for original in ('{"version": 999, "master_gain": 0.6}\n', '{"version":'):
            with self.subTest(original=original):
                self.path.write_text(original)
                with self.assertLogs("vcpi.main", "WARNING"):
                    host = self.boot()
                host.engine.set_master_gain(0.25)
                host.save_session()
                self.assertEqual(self.path.read_text(), original)
                host.shutdown()
                self.assertEqual(self.path.read_text(), original)

        fresh = self.boot("--no-restore")
        fresh.shutdown()
        self.assertEqual(json.loads(self.path.read_text())["version"], SESSION_VERSION)

    def test_refused_socket_does_not_replace_checkpoint_on_no_restore(self):
        self.session(master_gain=0.25)
        original = self.path.read_bytes()
        occupied = self.path.with_suffix(".sock")
        occupied.write_text("not a socket")
        args = self.parser.parse_args([
            "serve", "--no-restore", "--session", str(self.path), "--socket", str(occupied),
        ])
        with patch("vcpi.main.config_dir", return_value=self.path.parent), \
                patch("vcpi.main.native_output", return_value=contextlib.nullcontext()), \
                patch("vcpi.main.configure_logging", return_value=20), \
                patch("vcpi.main.signal.signal"), \
                patch("vcpi.presentation.turing_smart_screen.startup_screen",
                      return_value=contextlib.nullcontext(lambda host: None)), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(FileExistsError, "non-socket"):
            _cmd_serve(args)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(occupied.read_text(), "not a socket")

    def test_no_restore_uses_defaults_and_explicit_flags(self):
        self.session(bpm=81, link_enabled=True, master_gain=0.1,
                     connections={"audio_output": route_data("Studio Output"),
                                  "track_inputs": {"1": route_data("Studio Input", (2, 1))},
                                  "direct_outputs": {"1": route_data("Studio Output", (3, 4))}})
        host = self.boot("--no-restore")
        self.assertEqual(host.link.bpm, 120)
        self.assertFalse(host.link.enabled)
        self.assertIsNone(host.outputs.preferred_master_route)
        self.assertEqual(host.outputs.direct_preferences, {})
        self.assertEqual(host.outputs.input_preferences, {})
        self.assertEqual(host.engine.opened_outputs, [])
        explicit = self.boot("--no-restore", "--bpm", "142", "--link", "--output", "Built-in")
        self.assertTrue(explicit.link.enabled)
        self.assertEqual(explicit.link.bpm, 142)
        self.assertTrue(explicit.engine.running)
        self.assertEqual(explicit.outputs.direct_preferences, {})
        self.assertEqual(explicit.outputs.input_preferences, {})
        self.assertEqual(explicit.engine.opened_outputs, ["Built-in"])
    def test_clock_source_persists_but_transport_position_does_not(self):
        host = self.boot("--no-restore", "--clock-source", "internal")
        host.timeline.stop()
        host.save_session()
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["clock_source"], "internal")
        restored = self.boot()
        self.assertEqual(restored.timeline.source, "internal")
        self.assertTrue(restored.timeline.running)
        override = self.boot("--clock-source", "beatstep")
        self.assertEqual(override.timeline.source, "beatstep")
        self.assertEqual(override.timeline.active_source, "internal")

    def test_loading_session_that_disables_beatstep_restores_its_saved_tempo(self):
        port = "Arturia BeatStep Pro"
        with patch.object(MidiHardware, "names", (*MidiHardware.names, port)):
            host = self.boot("--no-restore", "--beatstep-input", port)
            host._stop_deck_clock()
            timeline = host.timeline
            now = timeline.snapshot().time
            with patch.object(timeline, "_clock", side_effect=lambda: now):
                timeline.stop()
                for _ in range(32):
                    now += 60 / 144 / 24
                    timeline.midi_message([0xF8], now)
                self.assertEqual(timeline.active_source, "beatstep")
                self.assertAlmostEqual(timeline.bpm, 144, delta=0.01)

                self.session(bpm=95, clock_source="auto", connections={"beatstep_in": ""})
                self.assertEqual(host.restore_session(start_audio=False).errors, ())
                self.assertIsNone(host.midi.beatstep.input_port_name)
                self.assertEqual(timeline.active_source, "internal")
                self.assertEqual(timeline.bpm, 95)

    def test_explicit_clock_source_applies_before_restored_beatstep_can_stop(self):
        from vcpi.midi_ports import MidiPorts

        self.session(clock_source="beatstep", connections={"beatstep_in": "Arturia BeatStep Pro"})
        open_beatstep = MidiPorts.open_beatstep

        def open_and_stop(ports, name, **kwargs):
            open_beatstep(ports, name, **kwargs)
            ports.beatstep.on_midi(([0xFC], 0))

        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Arturia BeatStep Pro")), \
                patch.object(MidiPorts, "open_beatstep", open_and_stop):
            host = self.boot("--clock-source", "internal")
        self.assertEqual(host.midi.beatstep.input_port_name, "Arturia BeatStep Pro")
        self.assertEqual(host.timeline.source, "internal")
        self.assertTrue(host.timeline.running)

    def test_auto_controller_connection_is_dedicated_and_close_stays_closed(self):
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Arturia BeatStep Pro")):
            host = self.boot("--no-restore")
            self.assertEqual(host.midi.beatstep.input_port_name, "Arturia BeatStep Pro")
            self.assertEqual(host.midi.input_names, [])
            with self.assertRaises(ValueError):
                host.midi.open_input("Arturia BeatStep Pro")
            host.midi.close_beatstep()
            host.midi.discover_beatstep()
            self.assertIsNone(host.midi.beatstep.input_port_name)
            host.save_session()
            restored = self.boot()
            self.assertIsNone(restored.midi.beatstep.input_port_name)
            host.midi.open_beatstep("Arturia BeatStep Pro")
            self.assertEqual(host.midi.beatstep.input_port_name, "Arturia BeatStep Pro")

    def test_midi_cli_selects_exact_names_and_stops_roles_independently(self):
        host = self.boot("--no-restore")
        output = io.StringIO()
        cli = HostCLI(host, stdout=output, owns_host=False)

        def command(text):
            output.seek(0)
            output.truncate()
            cli.onecmd(text)
            return output.getvalue()

        self.assertIn("MIDI Mix", command("midi output"))
        self.assertIn("Live Keyboard", command("midi input"))
        self.assertIn("Error:", command("midi generic 1"))
        self.assertIn("Error:", command("midi generic Live"))
        self.assertEqual(MidiHardware.opened, [])
        self.assertIn("Opened: Live Keyboard", command('midi generic "Live Keyboard"'))
        self.assertIn("Opened: Saved Keyboard", command('midi generic "Saved Keyboard"'))
        self.assertIn("Error:", command("midi generic stop 0"))
        self.assertEqual(host.midi.input_names, ["Live Keyboard", "Saved Keyboard"])
        with patch.object(MidiHardware, "names", ("Saved Keyboard", "MIDI Mix")):
            command('midi generic stop "Live Keyboard"')
        self.assertEqual(host.midi.input_names, ["Saved Keyboard"])

        for retired in ('midi midimix "MIDI Mix"', 'midi midimix-leds "MIDI Mix"'):
            self.assertIn("Usage:", command(retired))
        self.assertIsNone(host.midi.midimix.input_port_name)
        self.assertIsNone(host.midi.midimix.output_port_name)
        self.assertIn("MIDI Mix input opened: MIDI Mix", command('midi midimix input "MIDI Mix"'))
        self.assertIn("MIDI Mix LED output opened: MIDI Mix", command('midi midimix leds "MIDI Mix"'))
        command("midi midimix input stop")
        self.assertIsNone(host.midi.midimix.input_port_name)
        self.assertEqual(host.midi.midimix.output_port_name, "MIDI Mix")
        command('midi midimix input "MIDI Mix"')
        command("midi midimix leds stop")
        self.assertIsNone(host.midi.midimix.output_port_name)
        self.assertEqual(host.midi.midimix.input_port_name, "MIDI Mix")

        self.assertIn("Usage:", command("midi beatstep"))
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Arturia BeatStep Pro", "BeatStep Pro 2")):
            self.assertIn("BeatStep Pro opened: BeatStep Pro 2", command('midi beatstep "BeatStep Pro 2"'))
            self.assertIn("automatic reconnection disabled", command("midi beatstep stop"))
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Arturia BeatStep Pro")):
            host.midi.discover_beatstep()
            self.assertIsNone(host.midi.beatstep.input_port_name)
            self.assertIn("BeatStep Pro opened: Arturia BeatStep Pro", command('midi beatstep "Arturia BeatStep Pro"'))
        self.assertEqual(host.midi.input_names, ["Saved Keyboard"])

    def test_xonek2_cli_rejects_ambiguous_ports_and_cleans_up_on_unplug(self):
        host = self.boot("--no-restore")
        output = io.StringIO()
        cli = HostCLI(host, stdout=output, owns_host=False)

        def command(text):
            output.seek(0)
            output.truncate()
            cli.onecmd(text)
            return output.getvalue()

        with patch.object(MidiHardware, "names", (*MidiHardware.names, "XONE:K2 A", "XONE:K2 A")):
            self.assertIn("ambiguous", command('midi xonek2 input "XONE:K2 A"').lower())
            self.assertEqual(MidiHardware.opened, [])
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "XONE:K2 A", "Xone K2 B")):
            self.assertIn("Xone:K2 MIDI input opened: XONE:K2 A", command('midi xonek2 input "XONE:K2 A"'))
            self.assertIn("already owned", command('midi generic "XONE:K2 A"'))
            self.assertIn("Xone:K2 MIDI output opened: XONE:K2 A",
                          command('midi xonek2 leds "XONE:K2 A"'))
            self.assertIn("Xone:K2 MIDI output closed", command("midi xonek2 leds stop"))
            self.assertEqual(host.midi.xonek2.input_port_name, "XONE:K2 A")
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Xone K2 B")):
            host.midi.check_xonek2_ports()
            self.assertIsNone(host.midi.xonek2.input_port_name)
            self.assertIn("Xone:K2 MIDI input opened: Xone K2 B", command('midi xonek2 input "Xone K2 B"'))
            self.assertIn("Xone:K2 MIDI input closed", command("midi xonek2 input stop"))
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "stop")):
            for branch, direction in (("input", "input"), ("leds", "output")):
                self.assertIn(f"Xone:K2 MIDI {direction} opened: stop",
                              command(f"midi xonek2 {branch} 'stop'"))
                self.assertIn(f"Xone:K2 MIDI {direction} closed",
                              command(f"midi xonek2 {branch} stop"))

    def test_xonek2_ports_reopen_by_name_after_daemon_restart(self):
        controls, leds = "Xone:K2 Controls", "Xone:K2 LEDs"
        host = self.boot("--no-restore")
        cli = HostCLI(host, stdout=io.StringIO(), owns_host=False)
        with patch.object(MidiHardware, "names", (*MidiHardware.names, f"{controls} 21:0", f"{leds} 21:1")):
            cli.onecmd(f'midi xonek2 input "{controls} 21:0"')
            cli.onecmd(f'midi xonek2 leds "{leds} 21:1"')
            host.shutdown()

        input_name, output_name = f"{controls} 28:0", f"{leds} 28:1"
        with patch.object(MidiHardware, "names", (output_name, *MidiHardware.names, input_name)):
            skipped = self.boot("--no-restore")
            self.assertIsNone(skipped.midi.xonek2.input_port_name)
            self.assertIsNone(skipped.midi.xonek2.output_port_name)
            restored = self.boot()
            self.assertEqual(restored.midi.xonek2.input_port_name, input_name)
            self.assertEqual(restored.midi.xonek2.output_port_name, output_name)
            HostCLI(restored, stdout=io.StringIO(), owns_host=False).onecmd("midi xonek2 leds stop")
            restored.shutdown()
            restarted = self.boot()
            self.assertEqual(restarted.midi.xonek2.input_port_name, input_name)
            self.assertIsNone(restarted.midi.xonek2.output_port_name)
            restarted.midi.open_xonek2("output", output_name)
            restarted.restore_session()
            self.assertIsNone(restarted.midi.xonek2.output_port_name)

    def test_unavailable_xonek2_port_survives_another_shutdown(self):
        input_name, output_name = "Xone:K2 Controls", "Xone:K2 LEDs"
        self.session(connections={"xonek2_in": input_name, "xonek2_out": output_name})
        with patch.object(MidiHardware, "names", (*MidiHardware.names, output_name)):
            with (
                patch("vcpi.sessions.restore.time", SimpleNamespace(sleep=lambda _: None)),
                self.assertLogs("vcpi.sessions.persistence", "WARNING"),
            ):
                host = self.boot()
            self.assertIsNone(host.midi.xonek2.input_port_name)
            self.assertEqual(host.midi.xonek2.output_port_name, output_name)
            host.shutdown()
        with patch.object(MidiHardware, "names", (*MidiHardware.names, input_name, output_name)):
            restored = self.boot()
            self.assertEqual(restored.midi.xonek2.input_port_name, input_name)
            self.assertEqual(restored.midi.xonek2.output_port_name, output_name)

    def test_loading_disabled_controller_session_closes_current_input(self):
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Arturia BeatStep Pro")):
            host = self.boot("--no-restore")
            self.assertIsNotNone(host.midi.beatstep.input_port_name)
            self.session(connections={"beatstep_in": ""})
            host.restore_session(start_audio=False)
            self.assertIsNone(host.midi.beatstep.input_port_name)
            host.midi.discover_beatstep()
            self.assertIsNone(host.midi.beatstep.input_port_name)

    def test_explicit_beatstep_requires_exact_name_until_first_successful_open(self):
        target = "Stage BeatStep Pro 20:0"
        other = "Stage BeatStep Pro 31:0"
        with patch.object(MidiHardware, "names", (other,)):
            with self.assertLogs("vcpi.main", "WARNING"):
                host = self.boot("--no-restore", "--beatstep-input", target)
            host.midi.discover_beatstep()
            self.assertEqual(MidiHardware.opened, [])
            host.shutdown()
            with self.assertLogs("vcpi.sessions.persistence", "WARNING"):
                restored = self.boot()
            restored.midi.discover_beatstep()
            self.assertEqual(MidiHardware.opened, [])

        with patch.object(MidiHardware, "names", (other, target)):
            restored.midi.discover_beatstep()
            self.assertEqual(restored.midi.beatstep.input_port_name, target)
            restored.shutdown()
        # A confirmed selection may follow a unique ALSA client renumbering.
        with patch.object(MidiHardware, "names", (other,)):
            restarted = self.boot()
            self.assertEqual(restarted.midi.beatstep.input_port_name, other)

    def test_invalid_beatstep_selector_metadata_rejected_before_connection_changes(self):
        host = self.boot("--no-restore", "--beatstep-input", "Live Keyboard")
        for target, exact in (("Saved Keyboard", 1), ("", True), (None, True)):
            with self.subTest(target=target, exact=exact):
                self.session(connections={"beatstep_in": target, "beatstep_in_exact": exact})
                with self.assertRaisesRegex(ValueError, "beatstep_in_exact"):
                    host.restore_session(start_audio=False)
                self.assertEqual(host.midi.beatstep.input_port_name, "Live Keyboard")

    def test_deferred_named_controller_selection_resolves_after_device_arrives(self):
        target = "Stage BeatStep Pro"
        with self.assertLogs("vcpi.main", level="WARNING"):
            host = self.boot("--no-restore", "--beatstep-input", target)
        self.assertIsNone(host.midi.beatstep.input_port_name)
        with patch.object(MidiHardware, "names", (*MidiHardware.names, "Other BeatStep Pro", target)):
            host.midi.discover_beatstep()
        self.assertEqual(host.midi.beatstep.input_port_name, target)
        self.assertEqual(host.midi.preferred_beatstep_input, target)



    def test_named_route_survives_reordering_and_explicit_stop_clears_it(self):
        host = self.boot("--no-restore")
        host.outputs.start_master("Studio Output", (3, 4))
        host.save_session()
        self.assertEqual(json.loads(self.path.read_text())["connections"]["audio_output"],
                         route_data("Studio Output", (3, 4)))
        with patch.object(DeviceEngine, "outputs", tuple(reversed(DeviceEngine.outputs))):
            restored = self.boot()
            self.assertEqual(restored.outputs.master_name, "Studio Output")
            self.assertEqual(restored.engine.audio_output_index, 0)
            self.assertEqual(restored.engine.opened_pairs, [(3, 4)])
        with self.assertRaises(ValueError):
            restored.outputs.start_master("unavailable")
        self.assertEqual(restored.outputs.master_route, AudioRoute("Studio Output", "Test", (3, 4)))
        restored.outputs.stop_master()
        restored.save_session()
        self.assertIsNone(json.loads(self.path.read_text())["connections"]["audio_output"])
        self.assertFalse(self.boot().engine.running)

    def test_shutdown_saves_active_output_for_automatic_restart(self):
        host = self.boot("--no-restore")
        host.outputs.start_master("Built-in")
        host.shutdown()
        restored = self.boot()
        self.assertTrue(restored.engine.running)
        self.assertEqual(restored.outputs.master_name, "Built-in")
        self.assertEqual(restored.engine.opened_outputs, ["Built-in"])

    def test_fresh_or_unselected_session_leaves_audio_stopped(self):
        fresh = self.boot()
        self.assertFalse(fresh.engine.running)
        self.assertEqual(fresh.engine.opened_outputs, [])
        for connections in ({}, {"audio_output": None}):
            with self.subTest(connections=connections):
                self.session(connections=connections)
                host = self.boot()
                self.assertFalse(host.engine.running)
                self.assertEqual(host.engine.opened_outputs, [])

    def test_runtime_load_disables_saved_link_and_retains_running_default_output(self):
        host = self.boot("--no-restore", "--link")
        outgoing = host.link._link
        outgoing.num_peers = 1
        host.outputs.start_master("Studio Output")
        self.session(bpm=97, link_enabled=False)
        host.restore_session()
        self.assertEqual(outgoing.tempo, 120)
        self.assertFalse(host.link.enabled)
        self.assertEqual(host.link.bpm, 97)
        self.assertTrue(host.engine.running)
        self.assertEqual(host.outputs.master_name, "Studio Output")

    def test_invalid_saved_tempo_rejected_before_mutating_live_state(self):
        host = self.boot("--no-restore")
        host.outputs.start_master("Studio Output")
        for value in (0, -1, float("nan"), float("inf"), "bad", None):
            with self.subTest(value=value):
                self.session(bpm=value, master_gain=0.1)
                with self.assertRaises(ValueError):
                    host.restore_session()
                self.assertEqual(host.link.bpm, 120)
                self.assertTrue(host.engine.running)
        self.session(bpm=-10)
        override = self.boot("--bpm", "1000000")
        self.assertEqual(override.link.bpm, 1000000)

    def test_parser_repeated_ports_names_and_socket(self):
        args = self.parser.parse_args(["serve", "--midi-input", "Saved Keyboard", "Live Keyboard",
                                       "--midi-input", "MIDI Mix", "--socket", "/tmp/live socket"])
        self.assertEqual(args.midi_input, ["Saved Keyboard", "Live Keyboard", "MIDI Mix"])
        self.assertEqual(args.socket, "/tmp/live socket")
        self.assertIsNone(args.bpm)
        self.assertIsNone(args.link)
        cli = self.parser.parse_args(["cli", "--socket", "/tmp/live socket"])
        self.assertEqual(cli.socket, args.socket)

    def test_parser_accepts_default_custom_and_disabled_autosave_intervals(self):
        for options, interval in (([], 60), (["--autosave-interval", "15"], 15),
                                  (["--autosave-interval", "0"], 0)):
            with self.subTest(interval=interval):
                args = self.parser.parse_args(["serve", *options])
                self.assertEqual(args.autosave_interval, interval)

    def test_parser_rejects_invalid_values_old_spellings_and_abbreviations(self):
        invalid = [
            ["--sample-rate", "0"], ["--sample-rate", "1.5"], ["--buffer-size", "-1"],
            ["--autosave-interval", "-1"], ["--autosave-interval", "1.5"],
            ["--midi-input"], ["--midi-input", ""], ["--midimix-input", " "],
            ["--midimix-output", ""], ["--output", ""], ["--link", "--no-link"],
            ["--sr", "44100"], ["--buf", "512"], ["--sock", "/tmp/sock"],
            ["--midi-in", "0"], ["--mix-midi", "0"], ["--mix-midi-out", "0"],
        ]
        invalid += [["--bpm", value] for value in ("0", "-1", "nan", "inf", "bad")]
        for options in invalid:
            with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.parser.parse_args(["serve", *options])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(["cli", "--sock", "/tmp/sock"])


class TempoValidationTests(unittest.TestCase):
    def test_constructor_setter_and_enable_reject_invalid_tempos(self):
        for value in (0, -1, float("nan"), float("inf"), -float("inf"), "bad", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_bpm(value)
                with self.assertRaises(ValueError):
                    LinkSync(value)
                link = LinkSync(90)
                with self.assertRaises(ValueError):
                    link.bpm = value
                self.assertEqual(link.bpm, 90)
                link._bpm = value
                with self.assertRaises(ValueError):
                    link.enable()
                self.assertFalse(link.enabled)
                self.assertIsNone(link._loop)

    def test_positive_finite_tempos_have_no_arbitrary_upper_bound(self):
        link = LinkSync("0.001")
        self.assertEqual(link.bpm, 0.001)
        link.bpm = "1000000"
        self.assertEqual(link.bpm, 1000000.0)
