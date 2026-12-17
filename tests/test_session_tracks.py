"""Current-format session state and rejection boundaries."""

import io
import json
import struct
import tempfile
import unittest
import wave
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vcpi.audio.cue import HeadphoneCue
from vcpi.audio.routes import AudioRoute
from vcpi.audio.protocol import _encode
from vcpi.audio_state import PluginSnapshot
from vcpi.commands.cli import HostCLI
from vcpi.host import VcpiCore
from vcpi.models import InstrumentTrack, NUM_TRACKS, TrackFocus
from vcpi.audio.plugin_host import PluginHost
from vcpi.sessions.persistence import restore
from vcpi.sessions.plan import parse_session
from vcpi.sessions.restore import _restore_master_effects, _restore_tracks, apply_session
from vcpi.sessions.snapshot import SESSION_VERSION, snapshot


class TrackSessionTests(unittest.TestCase):
    def test_current_session_roundtrip_preserves_tracks_routing_and_sequences(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-track-session-") as directory:
            root = Path(directory)
            sample = root / "sample.wav"
            with wave.open(str(sample), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(44100)
                audio.writeframes(struct.pack("<h", 4096) * 64)
            path = root / "session.json"
            host = VcpiCore(session_path=str(path))
            master = AudioRoute("Mixer", "Test", (1, 2), delay_ms=2.5)
            cue = AudioRoute("Headphones", "Test", (2, 1), delay_ms=6)
            direct = AudioRoute("Mixer", "Test", (3, 4), delay_ms=10)
            try:
                host.load_deck(1, str(sample), "Bass", sync_filter=False)
                track = host.engine.set_track_state(1, gain=0.35, muted=True, solo=True)
                output = io.StringIO()
                cli = HostCLI(host, stdout=output, owns_host=False)
                cli.onecmd("set 2 .delay -8.5")
                self.assertIn(".delay = -8.5 ms", output.getvalue())
                for value in ("nan", "-1001", "1001"):
                    before = output.tell()
                    cli.onecmd(f"set 2 .delay {value}")
                    self.assertTrue(output.getvalue()[before:].startswith("Error: .delay must be between"))
                cli.onecmd("get 2 .delay")
                self.assertIn(".delay = -8.5 ms", output.getvalue().splitlines()[-1])
                host.engine.enqueue_track_change(1, generation=track.generation, trim_db=4.25)
                host.outputs.master_preference = master
                host.outputs.direct_preferences = {1: direct}
                host.outputs.cue.restore_settings(level=0.8, mix=0.5, route=cue, armed=True)
                host.route(3, 1)
                host.sequencer.set_bank(0, ["C4", "E4"], velocity=73)
                host.sequencer.link(0, 1)
                host.track_focus.select(8)
                host.save_session()
            finally:
                host.shutdown(save=False)
            restored = VcpiCore(session_path=str(path))
            try:
                restored.restore_session(start_audio=False)
                restored.sequencer.stop()
                track = restored.engine.tracks[1]
                self.assertEqual(track.name, "Bass")
                self.assertEqual(track.source_type, "deck")
                self.assertAlmostEqual(track.gain, 0.35)
                self.assertEqual(track.trim_db, 4.25)
                self.assertEqual(track.delay_ms, -8.5)
                self.assertEqual(track.deck["phase_offset"], 0)
                self.assertEqual(restored.outputs.master_preference, master)
                self.assertEqual(restored.outputs.direct_preferences, {1: direct})
                self.assertEqual(restored.outputs.cue.snapshot().preferred_route, cue)
                self.assertTrue(track.muted)
                self.assertTrue(track.solo)
                self.assertEqual(restored.channel_map, {3: 1})
                self.assertEqual(restored.sequencer.banks[0].linked_track, 1)
                self.assertEqual(restored.sequencer.banks[0].velocity, 73)
                self.assertEqual(restored.track_focus.snapshot()[0], 8)
            finally:
                restored.shutdown(save=False)

    def test_loading_a_smaller_session_clears_old_sources_routes_and_sequences(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / "deck.wav"
            with wave.open(str(sample), "wb") as audio:
                audio.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
                audio.writeframes(struct.pack("<h", 4096) * 4096)
            path = root / "session.json"
            host = VcpiCore(session_path=str(path))
            self.addCleanup(host.shutdown, save=False)
            host.load_deck(0, str(sample), sync_filter=False)
            host.route(0, 0)
            host.sequencer.set_bank(0, ["C4"])
            path.write_text(json.dumps({"version": SESSION_VERSION, "tracks": [None], "routing": {"2": 1}}))

            result = host.restore_session(start_audio=False)
            self.assertEqual(result.errors, ())
            self.assertIsNone(host.engine.tracks[0])
            self.assertEqual(host.channel_map, {1: 0})
            self.assertIsNone(host.sequencer.banks[0])

    def test_loading_fits_without_outgoing_master_and_pending_replacements(self):
        host = Mock()
        host.channel_map = {}
        host.midi.suspend_dispatch.return_value = nullcontext()
        host.midi.retire_for_restore.return_value = []
        host.sequencer.restore.return_value = []
        host.outputs.resume.return_value = []
        old = InstrumentTrack("a" * 6000, "old.vst3", None, source_type="pd")
        tracks = host.engine.tracks = [None, old]
        master = host.engine.master_effects = [PluginSnapshot(1, name="b" * 6000)]
        host.remove_instrument.side_effect = lambda index: tracks.__setitem__(index, None)
        host.remove_effect.side_effect = lambda index, slot: master.pop(slot)
        host.engine.set_track_state.side_effect = lambda index, **fields: tracks[index]

        def admit(index, path, kind, name):
            # Scale down the owner frame: either old item would overflow it.
            candidate = tracks.copy()
            candidate[index] = InstrumentTrack(name, path, None, source_type=kind)
            _encode((candidate, master), 16 * 1024)
            tracks[index] = candidate[index]
            return tracks[index]

        host.restore_patch.side_effect = admit
        names = ["c" * 12000, "Small"]
        plan = parse_session({"version": SESSION_VERSION, "tracks": [
            {"kind": "pd", "path": "new.vst3", "name": name, "native_state": "YQ=="}
            for name in names
        ]})
        result = apply_session(host, plan, start_audio=True)
        self.assertEqual(result.errors, ())
        self.assertEqual([track.name for track in tracks], names)
        self.assertEqual(master, [])
        host.outputs.resume.assert_called_once_with()

    def test_malformed_structure_fails_before_pausing_live_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            for fields in ({"routing": []}, {"routing": {"17": 1}}, {"routing": {"1": True}},
                           {"master_gain": "bad"}, {"tracks": ["bad"]}, {"sequences": {}},
                           *({"tracks": [{"name": value}]} for value in (0, True, [], {})),
                           *({"tracks": [{"delay_ms": value}]} for value in ("8", True, -1001, 1001)),
                           *({"tracks": [{field: value}]}
                             for field in ("enabled", "muted", "solo")
                             for value in ("false", 0, None))):
                with self.subTest(fields=fields):
                    path.write_text(json.dumps({"version": SESSION_VERSION, **fields}))
                    host = Mock()
                    with self.assertRaises(ValueError):
                        restore(host, path)
                    self.assertEqual(host.mock_calls, [])

    def test_invalid_track_routes_reject_before_pausing_live_audio(self):
        route = {"name": "Mixer", "hostapi_name": "ALSA", "channels": [3, 4]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            for routes in (
                None, [], {"0": route}, {"01": route}, {str(NUM_TRACKS + 1): route},
                {"1": None}, {"1": {"selector": "Mixer"}}, {"1": {**route, "hostapi_name": ""}},
                *({"1": {**route, "channels": pair}} for pair in ([0, 1], [1, 1], [True, 2], [1])),
            ):
                for field in ("direct_outputs", "track_inputs"):
                    with self.subTest(field=field, routes=routes):
                        path.write_text(json.dumps({
                            "version": SESSION_VERSION, "connections": {field: routes},
                        }))
                        host = Mock()
                        with self.assertRaisesRegex(ValueError, f"connections.{field}"):
                            restore(host, path)
                        self.assertEqual(host.mock_calls, [])

    def test_rejected_effect_chunks_leave_only_restored_effects_in_each_chain(self):
        track = InstrumentTrack("Source", "source.vst3", None, source_type="pd")
        host = Mock()
        host.engine.tracks = [track]
        host.engine.master_effects = []
        host.engine.set_track_state.return_value = track

        def chain(index):
            return host.engine.master_effects if index is None else host.engine.tracks[index].effects

        def load_effect(path, index, _name):
            chain(index).append(path)

        def restore_state(_index, chunk, *, fx_index):
            if fx_index is not None and chunk == b"bad":
                raise ValueError("effect rejected native state")

        host.load_effect.side_effect = load_effect
        host.remove_effect.side_effect = lambda index, slot: chain(index).pop(slot)
        host.engine.load_plugin_state.side_effect = restore_state
        effects = [{"path": "bad.vst3", "native_state": "YmFk"},
                   {"path": "good.vst3", "native_state": "Z29vZA=="}]
        errors = []
        _restore_tracks(host, [{
            "kind": "pd", "path": "source.vst3", "native_state": "c291cmNl", "effects": effects,
        }], errors)
        _restore_master_effects(host, effects, errors)

        self.assertEqual(track.effects, ["good.vst3"])
        self.assertEqual(host.engine.master_effects, ["good.vst3"])
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("bad.vst3" in error for error in errors))

    def test_patch_eq_survives_session_snapshot_and_restore(self):
        host = Mock()
        host.channel_map = {}
        host.outputs.master_preference = None
        host.outputs.direct_preferences = {}
        host.outputs.input_preferences = {}
        host.link_requested = False
        host.midi.preferred_inputs = []
        host.midi.preferred_midimix_ports = {"input": None, "output": None}
        host.midi.preferred_xonek2_ports = {"input": None, "output": None}
        host.engine.state_lock = nullcontext()
        host.engine.master_effects = []
        host.track_focus = TrackFocus()
        host.outputs.cue = HeadphoneCue(host.engine, host.track_focus)
        for kind in ("vcv", "pd"):
            with self.subTest(kind=kind):
                track = InstrumentTrack(
                    kind, "/saved/backend.vst3", PluginSnapshot(1, native_state=b"state"),
                    source_type=kind, eq_low=-12.0, eq_mid=3.0, eq_high=-6.0,
                )
                host.engine.tracks = [track]
                data = snapshot(host)
                restored = Mock()
                restored.engine.set_track_state.return_value = track
                errors = []
                _restore_tracks(restored, data["tracks"], errors)
                self.assertEqual(errors, [])
                fields = restored.engine.set_track_state.call_args.kwargs
                self.assertEqual((fields["eq_low"], fields["eq_mid"], fields["eq_high"]),
                                 (-12.0, 3.0, -6.0))

    def test_unsupported_versions_reject_before_touching_host_or_file(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-session-version-") as directory:
            path = Path(directory) / "session.json"
            for version in (None, *range(SESSION_VERSION), SESSION_VERSION + 1, True,
                            float(SESSION_VERSION), str(SESSION_VERSION)):
                with self.subTest(version=version):
                    data = {"master_gain": 0.1, "bpm": 99, "tracks": []}
                    if version is not None:
                        data["version"] = version
                    original = json.dumps(data)
                    path.write_text(original)
                    host = Mock()
                    with self.assertRaises(ValueError):
                        restore(host, path)
                    self.assertEqual(host.mock_calls, [])
                    self.assertEqual(path.read_text(), original)

    def test_unsupported_sources_never_load_as_plugins(self):
        for kind in ("plugin", "wav", "unknown-source", None):
            for path in ("/unsupported/source", None):
                with self.subTest(kind=kind, path=path):
                    host = Mock()
                    errors = []
                    host.engine.tracks = [None]
                    entry = {"path": path, "name": "Old source"}
                    if kind is not None:
                        entry["kind"] = kind
                    _restore_tracks(host, [entry], errors)
                    self.assertEqual(len(errors), 1)
                    self.assertIn("unsupported track source kind", errors[0])
                    host.restore_patch.assert_not_called()
                    host.restore_deck.assert_not_called()
                    host.engine.set_track_state.assert_not_called()

    def test_patch_sources_restore_backend_before_embedded_state(self):
        for kind, patch_field in (("vcv", "vcv_patch_path"), ("pd", "pd_patch_path")):
            with self.subTest(kind=kind):
                host = Mock()
                entry = {
                    "kind": kind,
                    "path": "/saved/backend.vst3",
                    "name": "Saved patch",
                    patch_field: "/deleted/original.patch",
                    "native_state": "saved native chunk",
                }
                errors = []
                with patch("vcpi.sessions.restore._restore_plugin_state") as restore_state:
                    host.attach_mock(restore_state, "restore_state")
                    _restore_tracks(host, [entry], errors)
                self.assertEqual(errors, [])
                host.restore_patch.assert_called_once_with(
                    0, entry["path"], kind, entry["name"])
                host.restore_state.assert_called_once_with(host, 0, entry)
                self.assertEqual(
                    [call[0] for call in host.mock_calls],
                    ["restore_patch", "engine.set_track_state", "restore_state"])
                fields = host.engine.set_track_state.call_args.kwargs
                self.assertEqual(fields[patch_field], entry[patch_field])
                self.assertNotIn("source_type", fields)
                host.load_vcv.assert_not_called()
                host.load_pd.assert_not_called()

    def test_restore_patch_selects_dedicated_backend_without_importing_patch_file(self):
        for kind, resolver in (("vcv", "_resolve_cardinal_path"),
                               ("pd", "_resolve_plugdata_path")):
            with self.subTest(kind=kind):
                owner = PluginHost.__new__(PluginHost)
                owner.sample_rate, owner.buffer_size = 44100, 512
                owner.engine = SimpleNamespace(tracks=[None] * NUM_TRACKS)
                owner._resolve_cardinal_path = Mock(return_value=Path("/saved/Cardinal.vst3"))
                owner._resolve_plugdata_path = Mock(return_value=Path("/saved/plugdata.vst3"))
                with patch("vcpi.audio.plugin_host.NativePlugin") as native:
                    track = owner.restore_patch(0, "/saved/backend.vst3", kind, "Saved patch")
                getattr(owner, resolver).assert_called_once_with("/saved/backend.vst3")
                other = "_resolve_plugdata_path" if kind == "vcv" else "_resolve_cardinal_path"
                getattr(owner, other).assert_not_called()
                self.assertIs(owner.engine.tracks[0], track)
                self.assertEqual(track.source_type, kind)
                self.assertEqual(track.name, "Saved patch")
                native.assert_called_once_with(track.path, 44100, 512, "instrument")
                native.return_value.load_preset.assert_not_called()

    def test_patch_loaders_reject_unsupported_kinds_before_loading_native_plugins(self):
        owner = PluginHost.__new__(PluginHost)
        host = VcpiCore.__new__(VcpiCore)
        with patch("vcpi.audio.plugin_host.NativePlugin") as native:
            for kind in ("plugin", "deck", "unknown", None):
                for loader in (owner.restore_patch, owner._load_patch_plugin, host.restore_patch):
                    with self.subTest(kind=kind, loader=loader.__name__):
                        with self.assertRaisesRegex(ValueError, "unsupported patch source kind"):
                            loader(0, "/unused.vst3", kind)
            native.assert_not_called()

    def test_shared_focus_roundtrip_precedes_device_connections(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-focus-session-") as directory:
            path = Path(directory) / "focus.json"
            host = VcpiCore(session_path=str(path))
            try:
                host.track_focus.select(NUM_TRACKS - 1)
                host.save_session()
                self.assertEqual(json.loads(path.read_text())["focus"], NUM_TRACKS)
                host.track_focus.select(2)
                observed = []
                with patch("vcpi.sessions.restore._restore_connections",
                           side_effect=lambda host, *args, **kwargs:
                           observed.append(host.track_focus.snapshot()[0])):
                    host.restore_session(start_audio=False)
                self.assertEqual(observed, [NUM_TRACKS - 1])
                self.assertEqual(host.midi.beatstep._focused_index(), NUM_TRACKS - 1)
            finally:
                host.shutdown(save=False)

    def test_invalid_focus_rejects_before_mutating_running_host(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-focus-validation-") as directory:
            path = Path(directory) / "invalid.json"
            focus = TrackFocus()
            focus.select(3)
            host = SimpleNamespace(
                track_focus=focus, engine=SimpleNamespace(running=True),
                outputs=SimpleNamespace(pause=Mock()), timeline=SimpleNamespace(bpm=123))
            for value in (0, NUM_TRACKS + 1, -1, True, False, 1.0, "1", None):
                with self.subTest(value=value):
                    path.write_text(json.dumps({"version": SESSION_VERSION, "focus": value, "bpm": 99}))
                    with self.assertRaisesRegex(ValueError, "focus"):
                        restore(host, path)
                    host.outputs.pause.assert_not_called()
                    self.assertTrue(host.engine.running)
                    self.assertEqual(host.timeline.bpm, 123)
                    self.assertEqual(focus.snapshot()[0], 3)

    def test_invalid_headphone_cue_rejects_before_mutating_host(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            for payload in (None, [], {"device": 2}, {"device": " "}, {"armed": True},
                            {"device": "Headphones", "armed": 1}, *(
                {name: value}
                for name in ("level", "mix")
                for value in (None, True, "0.5", -0.01, 1.01, float("nan"), float("inf"))
            )):
                with self.subTest(payload=payload):
                    path.write_text(json.dumps({"version": SESSION_VERSION, "headphone_cue": payload}))
                    host = Mock()
                    with self.assertRaisesRegex(ValueError, "headphone_cue"):
                        restore(host, path)
                    self.assertEqual(host.mock_calls, [])
