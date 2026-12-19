"""Daemon socket trust, session limits and shutdown."""

from contextlib import nullcontext
from functools import partial
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _test_context import enter_context
from vcpi import deps
from vcpi.audio_state import PluginSnapshot, TrackSnapshot
from vcpi.client import _read_response_lines
from vcpi.commands.audio_setup import AUDIO_SETUP_REQUEST
from vcpi.commands.clock_panel import CLOCK_PANEL_REQUEST
from vcpi.commands.deck_panel import DECK_PANEL_REQUEST
from vcpi.commands.midi_setup import MIDI_SETUP_REQUEST
from vcpi.commands.mixer import MIXER_PANEL_REQUEST
from vcpi.commands.sequencer_panel import SEQUENCER_PANEL_REQUEST
from vcpi.commands.sessions_panel import SESSIONS_PANEL_REQUEST
from vcpi.commands.track_setup import TRACK_SETUP_REQUEST
from vcpi.host import VcpiCore
from vcpi.link import LinkSync
from vcpi.models import NUM_TRACKS
from vcpi.paths import connect_socket
from vcpi.sequencer import Sequencer
from vcpi.server import VcpiServer, _CommandRequest
from vcpi.sessions import persistence
from vcpi.sessions.restore import RestoreResult
from vcpi.sessions.snapshot import SESSION_VERSION
from vcpi.timeline import MusicalTimeline


class SocketPathTests(unittest.TestCase):
    path: Path
    server: VcpiServer

    def setUp(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        self.path = root / "vcpi.sock"
        self.server = VcpiServer(Mock(), self.path)
        self.addCleanup(self.server.shutdown)

    def test_existing_file_or_symlink_is_preserved(self):
        self.path.write_text("saved set")
        for path in (self.path, self.path.with_name("link.sock")):
            with self.subTest(path=path):
                if path != self.path:
                    path.symlink_to(self.path)
                self.server.sock_path = path
                with patch.object(socket.socket, "accept", side_effect=OSError), \
                        self.assertRaisesRegex(FileExistsError, "non-socket"):
                    self.server.start()
                self.assertEqual(path.read_text(), "saved set")

    def test_active_socket_survives_second_start_attempt(self):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.path))
            listener.listen(4)
            with patch.object(socket.socket, "accept", side_effect=OSError), \
                    self.assertRaisesRegex(FileExistsError, "already accepting"):
                self.server.start()
            self.server.shutdown()
            with socket.socket(socket.AF_UNIX) as peer:
                peer.connect(str(self.path))

    def test_stale_socket_is_replaced_and_removed_on_shutdown(self):
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        with patch.object(socket.socket, "accept", side_effect=OSError):
            self.server.start()
        self.assertTrue(self.path.is_socket())
        self.server.shutdown()
        self.assertFalse(self.path.exists())

    def test_custom_path_keeps_group_access(self):
        self.path.parent.chmod(0o770)
        with patch.object(socket.socket, "accept", side_effect=OSError):
            self.server.start()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o770)

    def test_continuous_commands_allow_autosave_and_new_connections(self):
        self.server._autosave_interval = 1
        processed, saves, accepts = [], [], []

        def enqueue(index):
            self.server._cmd_queue.put(_CommandRequest(
                str(index), "busy", threading.Event(), [None, False]))

        def run_command(line, _client_id):
            processed.append(int(line))
            if len(processed) < 100:
                enqueue(len(processed))
            return "", False

        def accept(_listener):
            accepts.append(len(processed))
            if len(processed) == 100 or len(accepts) > 100:
                raise OSError("end of connections")
            raise socket.timeout

        enqueue(0)
        self.server.host.save_session.side_effect = lambda: saves.append(len(processed))
        with (patch.object(socket.socket, "accept", accept),
              patch.object(self.server, "_run_command", run_command),
              patch("vcpi.server.time", SimpleNamespace(monotonic=lambda: len(processed)))):
            self.server.start()
        self.assertEqual(processed, list(range(100)))
        self.assertTrue(any(0 < n < 100 for n in saves))
        self.assertTrue(any(0 < n < 100 for n in accepts))

    def test_benchmark_defers_only_disruptive_checkpoints_until_lease_ends(self):
        for master_fx, disconnect in ((True, False), (True, True), (False, False)):
            with self.subTest(master_fx=master_fx, disconnect=disconnect):
                host = Mock()
                host.engine.master_effects = [object()] if master_fx else []
                host.engine.request.return_value = {}
                server = VcpiServer(host, self.path, autosave_interval=1)
                now = 0
                saves = []
                host.save_session.side_effect = lambda: saves.append(now)

                def accept(_):
                    nonlocal now
                    now += 1
                    if now == 1:
                        server._cmd_queue.put(_CommandRequest(
                            '\x03{"action":"start"}', "benchmark", threading.Event(), []))
                    elif now == 4:
                        server._cmd_queue.put(_CommandRequest(
                            '\x03{"action":"stop"}', "benchmark", threading.Event(), [],
                            disconnected=disconnect))
                    elif now == 5:
                        raise OSError("end of connections")
                    raise socket.timeout

                try:
                    with (patch.object(socket.socket, "accept", accept),
                          patch("vcpi.server.time", SimpleNamespace(monotonic=lambda: now))):
                        server.start()
                    self.assertEqual(saves, [4] if master_fx else [1, 2, 3, 4])
                finally:
                    server.shutdown()


class MixerSocketTests(unittest.TestCase):
    def test_invalid_or_stale_edit_cannot_change_a_channel(self):
        track = TrackSnapshot("Lead", "", PluginSnapshot(1), generation=11, source_type="pd")
        tracks = [track] + [None] * (NUM_TRACKS - 1)
        engine = SimpleNamespace(
            state_lock=threading.RLock(), tracks=tracks, running=False,
            master_gain=1.0, set_track_state=Mock(), set_master_gain=Mock(),
        )
        cue = SimpleNamespace(snapshot=lambda: SimpleNamespace(route=None, armed=False, level=0.1, mix=0.0))
        server = VcpiServer(SimpleNamespace(engine=engine, outputs=SimpleNamespace(cue=cue)), Path("unused.sock"))
        read, _ = server._run_command(MIXER_PANEL_REQUEST + ' {"target":1}', "mixer")
        generation = json.loads(read)["generation"]
        tracks[0] = TrackSnapshot("Replacement", "", PluginSnapshot(2), generation=12, source_type="pd")
        for target, version, name, value, message in (
            (1, generation, ".gain", 0.1, "changed"),
            (16, None, ".gain", 0.1, "changed"),
            (1, 12, ".mute", 1, "on or off"),
            ("master", None, ".gain", 1.1, "between"),
            ("master", None, ".solo", True, "unknown mixer control"),
        ):
            request = {"target": target, "generation": version, "name": name, "value": value}
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, message):
                server._run_command(MIXER_PANEL_REQUEST + " " + json.dumps(request), "mixer")
        engine.set_track_state.assert_not_called()
        engine.set_master_gain.assert_not_called()


class DeckSocketTests(unittest.TestCase):
    def setUp(self):
        self.deck = TrackSnapshot(
            "Set", "", PluginSnapshot(1), source_type="deck", generation=11,
            deck={"tracks": [{"id": "fast", "title": "Fast"}, {"id": "slow", "title": "Slow"}],
                  "song_bpms": {"fast": 140, "slow": 100}, "track_id": "fast",
                  "requested_track_id": "fast", "track_title": "Fast"},
        )
        self.engine = SimpleNamespace(
            state_lock=threading.Lock(), tracks=[None, self.deck] + [None] * (NUM_TRACKS - 2),
            set_parameter=Mock(), deck_command=Mock(return_value=None),
        )
        host = SimpleNamespace(engine=self.engine, track_focus=SimpleNamespace(snapshot=lambda: (0, None)))
        self.server = VcpiServer(host, Path("unused.sock"))

    def request(self, **payload):
        reply, _ = self.server._run_command(DECK_PANEL_REQUEST + " " + json.dumps(payload), "decks")
        return json.loads(reply)["deck"]

    def test_selection_tracks_requested_and_applied_songs_separately(self):
        initial = self.request()
        self.assertEqual([(row["id"], row["slot"]) for row in initial["songs"]], [("slow", 2), ("fast", 1)])
        self.engine.set_parameter.side_effect = lambda *_: self.deck.deck.update(
            loading=True, requested_track_id="slow")
        pending = self.request(track=2, generation=11, action="select", slot=2, song_id="slow")
        self.assertEqual((pending["loaded"], pending["requested"], pending["switching"]), ("fast", "slow", True))

        self.deck.deck.update(loading=False, error="Could not read song")
        failed = self.request(track=2)
        self.assertEqual((failed["loaded"], failed["requested"], failed["error"]),
                         ("fast", "slow", "Could not read song"))

        self.deck.deck.update(track_id="slow", track_title="Slow", error="")
        loaded = self.request(track=2)
        self.assertEqual((loaded["loaded"], loaded["requested"], loaded["title"]), ("slow", None, "Slow"))

    def test_stale_actions_cannot_control_a_replaced_track_or_reordered_playlist(self):
        for generation, slot, message in ((10, 2, "deck changed"), (11, 1, "playlist changed"),
                                          (11, None, "playlist changed")):
            with self.subTest(generation=generation, slot=slot), self.assertRaisesRegex(ValueError, message):
                self.request(track=2, generation=generation, action="select", slot=slot, song_id="slow")
        self.engine.set_parameter.assert_not_called()
        self.engine.deck_command.return_value = False
        with self.assertRaisesRegex(ValueError, "loaded song changed"):
            self.request(track=2, generation=11, action="cue", song_id="fast")
        self.engine.deck_command.assert_called_once_with(1, "cue", expected_song_id="fast")

    def test_performance_controls_target_loaded_song_and_report_queued_loop_state(self):
        self.deck.deck.update(bpm=140, sync=True, sync_active=True, loop_state="looping",
                              loop_bars=8, active_loop_bars=8)

        def apply(index, action, value, *, expected_song_id):
            self.assertEqual((index, expected_song_id), (1, "fast"))
            if action == "sync":
                self.deck.deck.update(sync=value, sync_active=value)
            elif action == "loop_bars":
                self.deck.deck.update(loop_bars=value, loop_state="resize queued")
            elif action == "loop":
                self.deck.deck.update(loop_state="exit queued")

        self.engine.deck_command.side_effect = apply
        target = {"track": 2, "generation": 11, "song_id": "fast"}
        self.assertFalse(self.request(**target, action="sync", value=False)["performance"]["sync"])
        resized = self.request(**target, action="loop_bars", value="1/2")["performance"]
        self.assertEqual((resized["loop_state"], resized["loop_bars"], resized["active_loop_bars"]),
                         ("resize queued", "1/2", "8"))
        exited = self.request(**target, action="loop", value=False)["performance"]
        self.assertEqual((exited["loop_state"], exited["active_loop_bars"]), ("exit queued", "8"))

    def test_performance_blocks_gridless_loops_active_loop_jumps_and_switching(self):
        target = {"track": 2, "generation": 11, "song_id": "fast"}
        self.deck.deck.update(bpm=0)
        gridless = self.request()["performance"]
        self.assertIn("beat grid", gridless["blockers"]["sync"].lower())
        self.assertIn("beat grid", gridless["blockers"]["loop"].lower())
        self.assertIn("beat grid", gridless["blockers"]["phrase"].lower())
        with self.assertRaisesRegex(ValueError, "(?i)beat grid"):
            self.request(**target, action="loop", value=True)
        self.deck.deck.update(bpm=140, loop_state="armed", loop_bars=4)
        armed = self.request()["performance"]
        self.assertEqual(armed["loop_state"], "armed")
        self.assertIsNone(armed["active_loop_bars"])
        self.assertIn("loop", armed["blockers"]["phrase"].lower())
        with self.assertRaisesRegex(ValueError, "(?i)loop"):
            self.request(**target, action="phrase_next")
        self.deck.deck.update(loading=True, requested_track_id="slow", loop_state="off")
        self.assertTrue(all(self.request()["performance"]["blockers"].values()))
        with self.assertRaisesRegex(ValueError, "(?i)switch|song"):
            self.request(**target, action="sync", value=True)
        self.engine.deck_command.assert_not_called()

    def test_phrase_request_distinguishes_pending_seek_and_unavailable_direction(self):
        self.deck.deck.update(bpm=140)
        target = {"track": 2, "generation": 11, "song_id": "fast"}
        self.engine.deck_command.return_value = False
        with self.assertRaisesRegex(ValueError, "(?i)phrase"):
            self.request(**target, action="phrase_previous")
        self.engine.deck_command.assert_called_once_with(1, "phrase_previous", expected_song_id="fast")

        def jump(*args, **kwargs):
            self.deck.deck.update(loading=True, requested_seek=27.25)
            return True

        self.engine.deck_command.side_effect = jump
        pending = self.request(**target, action="phrase_next")
        self.assertFalse(pending["switching"])
        self.assertEqual(pending["performance"]["pending_seek"], 27.25)
        self.deck.deck.update(loading=False, requested_track_id="slow", track_id="slow", requested_seek=None)
        with self.assertRaisesRegex(ValueError, "(?i)song changed"):
            self.request(**target, action="loop_bars", value="4")
        self.assertEqual(self.engine.deck_command.call_count, 2)

    def test_timeline_uses_loaded_overview_while_another_song_is_switching(self):
        deck = self.deck.deck
        deck.update(duration=120.0, position=30.25, cue_set=True, cue=0.0, bpm=120,
                    waveform=bytes((15, 99, 55, 240, 2, 1)), waveform_overview_markers=(0.2, 0.6),
                    waveform_markers=(0.8,), loop_state="resize queued", loop_start=24.0,
                    loop_bars=4, active_loop_bars=8, loading=True, requested_seek=47.5)
        self.assertNotIn("timeline", self.request(track=2))
        view = self.request(track=2, timeline=True)["timeline"]
        self.assertEqual(view["levels"], "0ff0")
        self.assertEqual(view["phrases"], [0.2, 0.6])
        self.assertEqual((view["position"], view["cue"], view["pending"]), (30.25, 0, 47.5))
        self.assertEqual(view["loop"], [24, 40])  # Held eight bars, not the requested four.

        deck.update(requested_track_id="slow")
        switching = self.request(track=2, timeline=True)
        self.assertEqual((switching["loaded"], switching["requested"]), ("fast", "slow"))
        self.assertEqual(switching["timeline"]["levels"], view["levels"])
        self.assertEqual(switching["timeline"]["phrases"], view["phrases"])
        self.assertIsNone(switching["timeline"]["pending"])

        deck.update(track_id="slow", loading=False, waveform=bytes((48, 0, 0)),
                    waveform_overview_markers=(), loop_state="off", cue_set=False)
        committed = self.request(track=2, timeline=True)["timeline"]
        self.assertEqual(committed["levels"], "30")
        self.assertEqual(committed["phrases"], [])
        self.assertIsNone(committed["loop"])
        self.assertIsNone(committed["cue"])

    def test_timeline_can_show_position_before_analysis_and_omits_an_unstarted_loop(self):
        self.deck.deck.update(position=2.5, duration=12.0, loop_state="armed", bpm=120)
        view = self.request(track=2, generation=11, song_id="fast", action="cue_set", timeline=True)["timeline"]
        self.assertIsNone(view["levels"])
        self.assertEqual(view["position"], 2.5)
        self.assertIsNone(view["loop"])
        self.deck.deck.update(track_id=None, duration=0)
        self.assertIsNone(self.request(track=2, timeline=True)["timeline"])
        with self.assertRaises(ValueError):
            self.request(track=2, timeline=1)

    def test_deck_removal_returns_empty_view(self):
        self.engine.tracks[1] = None
        self.assertIsNone(self.request(track=2))


class AudioDiagnosticsSocketTests(unittest.TestCase):
    def setUp(self):
        self.output = dict(running=True, output_index=7, output_name="Studio USB", backend_label="ALSA",
                           output_channels=6, input_channels=2, master_gain=1.0, realtime={},
                           callback_count=30, render_errors=2, underruns=3, deadline_misses=4, output_peak=0.25)
        self.track = dict(index=4, name="Percussion", gain=0.8, muted=True, solo=False, realtime={},
                          midi_sent=45, midi_consumed=41, midi_pending=4, misses=9, audio_peak=0.125,
                          worker_failure="source worker disconnected")
        self.engine = SimpleNamespace(sample_rate=48000, buffer_size=256,
                                      request=Mock(return_value={"output": self.output, "tracks": [self.track]}))
        # No routing, MIDI, or plug-in interfaces: diagnostics only reads the audio owner.
        self.server = VcpiServer(SimpleNamespace(engine=self.engine), Path("unused.sock"))

    def request(self, **payload):
        output, _ = self.server._run_command(
            AUDIO_SETUP_REQUEST + " " + json.dumps(payload or {"diagnostics": True}), "diagnostics")
        return json.loads(output)["diagnostics"]

    def test_explicit_audio_sample_reports_stream_and_track_counters(self):
        engine, track = self.request()
        self.engine.request.assert_called_once_with("diagnose")
        rows = dict(engine["rows"])
        self.assertEqual(rows["Primary device"], "Studio USB (index 7)")
        self.assertEqual(rows["Stream format"], "48000 Hz; 256 frames")
        self.assertEqual(rows["Primary input channels"], "2")
        self.assertEqual([rows[label] for label in ("Render errors", "Underruns", "Deadline misses")], ["2", "3", "4"])
        self.assertIn("lifetime", engine["description"])
        self.assertIn("not current levels", engine["description"])
        self.assertEqual(track["title"], "Track 4 — Percussion")
        rows = dict(track["rows"])
        self.assertEqual([rows[label] for label in ("MIDI sent", "MIDI consumed", "MIDI pending")], ["45", "41", "4"])
        self.assertEqual(rows["Audio peak"], "0.125")
        self.assertEqual(rows["Missing blocks"], "9")
        self.assertEqual(rows["Worker failure"], "source worker disconnected")

    def test_stopped_and_failed_samples_do_not_report_stale_hardware_or_peaks(self):
        self.output["running"] = False
        engine, _ = self.request()
        rows = dict(engine["rows"])
        self.assertEqual(rows["Primary device"], "closed")
        self.assertEqual(rows["Configured format"], "48000 Hz; 256 frames")
        self.assertNotIn("Primary output channels", rows)
        # Lifetime totals are still readable if the owner exists and only the stream stopped.
        self.assertEqual(rows["Primary output peak"], "0.25")
        self.engine.request.side_effect = RuntimeError("Audio owner ended")
        engine, = self.request()
        self.assertEqual(dict(engine["rows"]), {"Unavailable": "Audio owner ended",
                                                "Configured format": "48000 Hz; 256 frames"})
        self.assertEqual(self.engine.request.call_count, 2)

    def test_diagnostics_never_accepts_route_edits(self):
        for request in ({"diagnostics": 1}, {"diagnostics": True, "selector": "Other card"}):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, "only diagnostics"):
                self.request(**request)
        self.engine.request.assert_not_called()


class MidiSetupSocketTests(unittest.TestCase):
    def test_move_requires_the_observed_owner_and_changes_only_one_channel(self):
        routes = {0: 0, 1: 0, 15: 15}
        engine = SimpleNamespace(tracks=[None] * NUM_TRACKS)
        route = Mock(side_effect=lambda channel, track: routes.__setitem__(channel, track))
        unroute = Mock(side_effect=routes.pop)
        host = SimpleNamespace(channel_map=routes, engine=engine, route=route, unroute=unroute)
        server = VcpiServer(host, Path("unused.sock"))

        def request(**payload):
            output, _ = server._run_command(MIDI_SETUP_REQUEST + " " + json.dumps(payload), "midi")
            return json.loads(output)

        conflict = request(channel=1, track=2, expected=None)
        self.assertIn("Channel 1 changed", conflict["conflict"])
        self.assertEqual(conflict["routes"][:2], [1, 1])
        route.assert_not_called()
        unroute.assert_not_called()
        with self.assertRaisesRegex(ValueError, "numbered track"):
            request(channel=1, track=True, expected=1)

        moved = request(channel=1, track=2, expected=1)
        self.assertEqual(moved["routes"][:2], [2, 1])
        route.assert_called_once_with(0, 1)
        cleared = request(channel=16, track=None, expected=16)
        self.assertIsNone(cleared["routes"][15])
        unroute.assert_called_once_with(15)
        self.assertEqual(routes, {0: 1, 1: 0})


class TrackSetupSocketTests(unittest.TestCase):
    def setUp(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory())).resolve()
        self.root = root
        self.track = TrackSnapshot("Current pads", "", PluginSnapshot(1), generation=11, source_type="pd",
                                   effects=[PluginSnapshot(2, name="Delay")])
        self.engine = SimpleNamespace(
            state_lock=threading.Lock(), master_effects=[PluginSnapshot(3, name="Limiter")],
            tracks=[self.track] + [None] * (NUM_TRACKS - 1),
        )
        self.host = SimpleNamespace(
            engine=self.engine, patches_dir=root, track_focus=SimpleNamespace(snapshot=lambda: (0, None)),
            midi=SimpleNamespace(midimix=SimpleNamespace(refresh_leds=Mock())),
            load_pd_patch=Mock(), remove_instrument=Mock(), remove_effect=Mock(), load_effect=Mock(),
            prepare_deck_load=VcpiCore.prepare_deck_load, load_deck_catalog=Mock(),
        )
        self.server = VcpiServer(self.host, root / "vcpi.sock")

    def request(self, client="setup", **payload):
        reply, _ = self.server._run_command(TRACK_SETUP_REQUEST + " " + json.dumps(payload), client)
        return json.loads(reply)

    def test_browse_and_preview_do_not_load_and_confirmation_is_one_use(self):
        (self.root / "New pads.pd").touch()
        item, = self.request(action="browse", kind="pd")["items"]
        view = self.request()
        self.assertEqual((view["target"], view["source"]["name"]), (1, "Current pads"))
        preview = self.request(action="preview", target=1, identity=view["identity"], edit="load",
                               kind="pd", value=item["value"])
        self.assertIn("Current pads", preview["confirmation"])
        self.assertIn("New pads", preview["confirmation"])
        self.host.load_pd_patch.assert_not_called()
        with self.assertRaises(ValueError):
            self.request("other", action="apply", token=preview["token"])
        self.host.load_pd_patch.assert_not_called()
        self.request(action="apply", token=preview["token"])
        self.assertEqual(self.host.load_pd_patch.call_args.args[:2], (0, item["value"]))
        with self.assertRaises(ValueError):
            self.request(action="apply", token=preview["token"])
        self.assertEqual(self.host.load_pd_patch.call_count, 1)

    def test_cancelled_clear_and_stale_master_insert_leave_existing_audio_untouched(self):
        track = self.request(target=1)
        clear = self.request(action="preview", target=1, identity=track["identity"], edit="clear")
        self.request(action="cancel", token=clear["token"])
        with self.assertRaises(ValueError):
            self.request(action="apply", token=clear["token"])
        self.host.remove_instrument.assert_not_called()

        master = self.request(target="master")
        remove = self.request(action="preview", target="master", identity=master["identity"], edit="remove", slot=1)
        self.assertIn("Limiter", remove["confirmation"])
        self.engine.master_effects.insert(0, PluginSnapshot(4, name="Compressor"))
        with self.assertRaises(ValueError):
            self.request(action="apply", token=remove["token"])
        self.host.remove_effect.assert_not_called()

    def test_confirmed_clear_rejects_a_new_playlist_on_the_same_deck_worker(self):
        self.track.source_type = "deck"
        self.track.deck = {"bank_id": "original"}
        view = self.request()
        clear = self.request(action="preview", target=1, identity=view["identity"], edit="clear")
        self.track.deck["bank_id"] = "replacement"
        with self.assertRaises(ValueError):
            self.request(action="apply", token=clear["token"])
        self.host.remove_instrument.assert_not_called()
        self.host.midi.midimix.refresh_leds.assert_not_called()

    def test_master_vst_browser_retains_the_exact_selected_bundle(self):
        copies = [self.root / "a" / "Space.vst3", self.root / "b" / "Space.vst3"]
        for bundle in copies:
            bundle.mkdir(parents=True)
        with patch("vcpi.commands.assets.vst_search_dirs", return_value=[bundle.parent for bundle in copies]):
            choices = self.request(action="browse", kind="fx")["items"]
        self.assertEqual({choice["value"] for choice in choices}, {str(bundle) for bundle in copies})
        master = self.request(target="master")
        preview = self.request(action="preview", target="master", identity=master["identity"], edit="load",
                               kind="fx", value=str(copies[1]))
        self.host.load_effect.assert_not_called()
        self.request(action="apply", token=preview["token"])
        self.assertEqual(self.host.load_effect.call_args.args[:2], (str(copies[1]), None))

    def test_directory_confirmation_applies_the_list_the_user_reviewed(self):
        audio = self.root / "Set"
        audio.mkdir()
        song = audio / "First.wav"
        song.touch()
        browser = self.request(action="browse", kind="deck", path=str(audio))
        self.assertIn(str(song), [item["value"] for item in browser["items"]])
        view = self.request(target=2)
        preview = self.request(action="preview", target=2, identity=view["identity"], edit="load",
                               kind="deck", value=browser["path"], sync_filter=False)
        self.assertIn("1 audio files", preview["confirmation"])
        self.host.load_deck_catalog.assert_not_called()
        (audio / "Second.wav").touch()
        self.request(action="apply", token=preview["token"])
        index, catalog = self.host.load_deck_catalog.call_args.args[:2]
        self.assertEqual(index, 1)
        self.assertEqual([entry["path"] for entry in json.loads(catalog)["tracks"]], [str(song)])
        self.assertFalse(json.loads(catalog)["sync_filter"])


class SessionsPanelSocketTests(unittest.TestCase):
    def setUp(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        self.named = root / "sessions"
        self.session = self.named / "Live Set.json"
        self.host = SimpleNamespace(
            engine=SimpleNamespace(sync_state=Mock(return_value=None), master_effects=[], state_lock=threading.Lock()),
            outputs=SimpleNamespace(transaction=nullcontext()),
            midi=SimpleNamespace(midimix=SimpleNamespace(refresh_leds=Mock())),
            loaded_session_name=None, loaded_session_path=None, session_path=root / "automatic.json",
            _checkpoint_blocked=False,
        )
        self.host.save_session = partial(VcpiCore.save_session, self.host)
        self.host.restore_session = partial(VcpiCore.restore_session, self.host)
        self.host._block_checkpoint = partial(VcpiCore._block_checkpoint, self.host)
        self.server = VcpiServer(self.host, root / "vcpi.sock")
        self.snapshot = enter_context(self, patch.object(persistence, "_snapshot", return_value={"version": SESSION_VERSION}))
        self.restore = enter_context(self, patch.object(persistence, "apply_session", return_value=RestoreResult()))
        enter_context(self, patch("vcpi.commands.assets.sessions_root", return_value=self.named))

    def request(self, client="sessions", **payload):
        output, _ = self.server._run_command(SESSIONS_PANEL_REQUEST + " " + json.dumps(payload), client)
        return json.loads(output)

    def saved(self, **fields):
        self.named.mkdir(exist_ok=True)
        self.session.write_text(json.dumps({"version": SESSION_VERSION, **fields}))

    def preview(self, edit, name="Live Set"):
        fields = {}
        if edit != "save-as":
            fields["revision"] = self.request(action="inspect", name=name)["revision"]
        return self.request(action="preview", edit=edit, name=name, **fields)["token"]

    def test_preview_reads_saved_metadata_without_touching_live_audio(self):
        self.saved(tracks=[None, {"kind": "pd", "name": "Lead", "native_state": "DO NOT SEND"}],
                   master_effects=[{"path": "/fx/Space.vst3", "native_state": "DO NOT SEND"}],
                   connections={"audio_output": {"name": "Studio", "hostapi_name": "ALSA", "channels": [3, 4]},
                                "midi_inputs": ["Keys"], "beatstep_in": "Pads"},
                   routing={"3": 2})
        self.assertIn("Live Set", self.request()["sessions"])
        view = self.request(action="inspect", name="Live Set")
        self.assertEqual(view["tracks"], [{"track": 2, "kind": "pd", "name": "Lead"}])
        self.assertEqual(view["master_effects"], ["Space"])
        self.assertIn("Studio", json.dumps(view["audio"]))
        self.assertIn("Keys", json.dumps(view["midi"]))
        self.assertIn("Pads", json.dumps(view["midi"]))
        self.assertNotIn("DO NOT SEND", json.dumps(view))
        self.restore.assert_not_called()
        self.host.engine.sync_state.assert_not_called()

    def test_save_as_cannot_clobber_a_file_created_during_capture(self):
        token = self.preview("save-as")
        self.host.engine.sync_state.side_effect = lambda: self.saved(bpm=133)
        with self.assertRaises(ValueError):
            self.request(action="apply", token=token)
        self.assertEqual(json.loads(self.session.read_text())["bpm"], 133)
        self.assertEqual(list(self.named.iterdir()), [self.session])
        with self.assertRaises(ValueError):
            self.preview("save-as")

    def test_overwrite_requires_review_and_detects_a_changed_file(self):
        self.saved(bpm=105)
        token = self.preview("overwrite")
        with self.assertRaises(ValueError):
            self.request("other", action="apply", token=token)
        self.saved(bpm=111)
        with self.assertRaises(ValueError):
            self.request(action="apply", token=token)
        self.host.engine.sync_state.assert_not_called()
        self.assertEqual(json.loads(self.session.read_text())["bpm"], 111)
        token = self.preview("overwrite")
        self.host.engine.sync_state.side_effect = lambda: self.saved(bpm=115)
        with self.assertRaises(ValueError):
            self.request(action="apply", token=token)
        self.assertEqual(json.loads(self.session.read_text())["bpm"], 115)
        self.assertEqual(list(self.named.iterdir()), [self.session])
        self.host.engine.sync_state.side_effect = None
        self.snapshot.return_value = {"version": SESSION_VERSION, "bpm": 120}
        self.request(action="apply", token=self.preview("overwrite"))
        self.assertEqual(json.loads(self.session.read_text())["bpm"], 120)
        self.assertFalse(self.host.session_path.exists())

    def test_load_cancel_stale_and_confirm_preserve_checkpoint_semantics(self):
        self.saved(bpm=105)
        token = self.preview("load")
        self.request(action="cancel", token=token)
        with self.assertRaises(ValueError):
            self.request(action="apply", token=token)
        token = self.preview("load")
        self.saved(bpm=110)
        with self.assertRaises(ValueError):
            self.request(action="apply", token=token)
        self.restore.assert_not_called()
        self.assertFalse(self.host.session_path.exists())

        self.restore.return_value = RestoreResult(warnings=("Offline controller",))
        outcome = self.request(action="apply", token=self.preview("load"))
        self.assertEqual(self.restore.call_args.args[1].bpm, 110)
        self.assertEqual(outcome["warnings"], ["Offline controller"])
        self.assertEqual(self.host.loaded_session_path, self.session)
        self.assertTrue(self.host.session_path.exists())

        self.restore.return_value = RestoreResult(errors=("Could not restore a plugin",))
        outcome = self.request(action="apply", token=self.preview("load"))
        self.assertEqual(outcome["errors"], ["Could not restore a plugin"])
        self.assertIsNone(self.host.loaded_session_path)
        self.assertEqual(self.host.engine.sync_state.call_count, 1)

    def test_unsupported_format_can_be_replaced_but_not_loaded(self):
        self.saved(version=SESSION_VERSION - 1)
        view = self.request(action="inspect", name="Live Set")
        self.assertIn("Unsupported session version", view["error"])
        self.assertIsNotNone(view["revision"])
        rejected = self.preview("load")
        with self.assertRaisesRegex(ValueError, "Unsupported session version"):
            self.request(action="apply", token=rejected)
        self.request(action="apply", token=self.preview("overwrite"))
        self.assertEqual(json.loads(self.session.read_text())["version"], SESSION_VERSION)
        self.restore.assert_not_called()

    def test_named_file_browser_does_not_follow_links_or_paths(self):
        outside = self.named.parent / "Outside.json"
        outside.write_text("{}")
        self.named.mkdir()
        self.session.symlink_to(outside)
        self.assertEqual(self.request()["sessions"], [])
        for name in ("Live Set", "../Outside", str(outside)):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.request(action="inspect", name=name)
        self.assertEqual(outside.read_text(), "{}")
        self.restore.assert_not_called()
        self.host.engine.sync_state.assert_not_called()


class ClockPanelSocketTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.timeline = MusicalTimeline(LinkSync(), clock=lambda: self.now)
        self.host = SimpleNamespace(timeline=self.timeline, link_requested=False,
                                    start_link=Mock(), stop_link=Mock())
        self.server = VcpiServer(self.host, Path("unused.sock"))

    def request(self, **payload):
        output, _ = self.server._run_command(CLOCK_PANEL_REQUEST + " " + json.dumps(payload), "clock")
        return json.loads(output)

    def test_start_continue_and_align_report_distinct_transport_results(self):
        self.now = 2.5
        stopped = self.request(action="transport", value="stop")
        self.assertEqual((stopped["running"], stopped["bar"], stopped["beat"]), (False, 2, 2))
        self.now = 4
        self.assertEqual(self.request(), stopped)
        resumed = self.request(action="transport", value="continue")
        self.assertEqual((resumed["running"], resumed["bar"], resumed["beat"]), (True, 2, 2))
        started = self.request(action="transport", value="start")
        self.assertEqual((started["running"], started["bar"], started["beat"]), (True, 1, 1))

        self.now = 5
        self.request(action="transport", value="stop")
        aligned = self.request(action="transport", value="align")
        self.assertEqual((aligned["running"], aligned["bar"], aligned["beat"]), (False, 1, 1))
        self.assertTrue(aligned["position_confirmed"])

    def test_read_exposes_acquisition_unconfirmed_position_and_holdover(self):
        def pulse(count):
            for _ in range(count):
                self.now += 60 / 120 / 24
                self.timeline.midi_message([0xF8])

        pulse(16)
        pending = self.request()
        self.assertEqual((pending["source"], pending["active"]), ("auto", "internal"))
        self.assertIn("acquiring beatstep", pending["status"])
        pulse(82)
        locked = self.request()
        self.assertEqual(locked["active"], "beatstep")
        self.assertFalse(locked["position_confirmed"])
        self.assertIn("position unconfirmed", locked["status"])
        self.now += 1
        self.timeline.snapshot()
        lost = self.request()
        self.assertEqual((lost["active"], lost["status"]), ("internal", "holdover"))
        self.assertTrue(lost["running"])

    def test_clock_writes_validate_values_and_use_link_lifecycle(self):
        tuned = self.request(action="bpm", value="137.25")
        self.assertEqual(tuned["bpm"], 137.25)
        selected = self.request(action="source", value="beatstep")
        self.assertEqual((selected["source"], selected["active"], selected["status"]),
                         ("beatstep", "internal", "waiting for clock"))
        for action, value in (("bpm", True), ("bpm", "nan"), ("bpm", 0), ("source", "usb"),
                              ("link", "on"), ("transport", "reset")):
            with self.subTest(action=action, value=value), self.assertRaises(ValueError):
                self.request(action=action, value=value)
        self.assertEqual(self.request(), selected)
        self.request(action="link", value=True)
        self.request(action="link", value=False)
        self.host.start_link.assert_called_once_with()
        self.host.stop_link.assert_called_once_with()


class SequencerPanelSocketTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.timeline = MusicalTimeline(LinkSync(), clock=lambda: self.now)
        self.engine = SimpleNamespace(
            running=True, enqueue_midi=Mock(),
            tracks=[TrackSnapshot("Lead", "", PluginSnapshot(1), source_type="pd", generation=11)]
                   + [None] * (NUM_TRACKS - 1),
        )
        self.host = SimpleNamespace(timeline=self.timeline, engine=self.engine)
        self.seq = self.host.sequencer = Sequencer(self.host)
        self.addCleanup(self.seq.stop)
        enter_context(self, patch.object(self.seq, "start", side_effect=lambda: setattr(self.seq, "_running", True)))
        self.server = VcpiServer(self.host, Path("unused.sock"))

    def request(self, **payload):
        output, _ = self.server._run_command(SEQUENCER_PANEL_REQUEST + " " + json.dumps(payload), "sequencer")
        return json.loads(output)

    def write(self, bank, action, **payload):
        revision = self.request(bank=bank)["revision"]
        return self.request(bank=bank, revision=revision, action=action, **payload)

    def tick(self, now):
        self.now = now
        self.seq._tick(self.timeline.snapshot(), deps.mido)

    def test_scheduled_step_is_hidden_until_launch_and_while_transport_is_stopped(self):
        self.write(1, "notes", value="C4 E4 G4 C5")
        self.tick(0.25)
        linked = self.write(1, "link", value=1)
        self.assertEqual((linked["state"], linked["step"]), ("queued", None))
        self.tick(1.99)
        self.assertEqual(self.request()["state"], "queued")
        self.engine.enqueue_midi.assert_not_called()

        self.tick(2)
        playing = self.request()
        self.assertEqual((playing["state"], playing["step"]), ("playing", 1))
        self.assertEqual(self.engine.enqueue_midi.call_args.args[1].note, 60)
        self.tick(2.5)
        self.assertEqual(self.request()["step"], 2)

        self.timeline.stop()
        stopped = self.request()
        self.assertEqual((stopped["state"], stopped["step"]), ("transport_stopped", None))
        self.tick(3)
        self.assertEqual(self.engine.enqueue_midi.call_args.args[1].type, "note_off")
        edited = self.write(1, "notes", value="A4 Bb4")
        self.assertEqual((edited["track"], edited["state"], edited["step"]), (1, "transport_stopped", None))
        self.timeline.resume()
        self.assertEqual(self.request()["state"], "queued")

    def test_unlink_and_clear_leave_other_banks_on_the_same_track(self):
        for bank in (1, 16):
            self.write(bank, "notes", value="D4")
            self.write(bank, "link", value=1)
        unlinked = self.write(1, "unlink")
        self.assertEqual((unlinked["notes"], unlinked["track"], unlinked["state"]), (["D4"], None, "unlinked"))
        self.assertEqual(unlinked["banks"][15]["track"], 1)
        cleared = self.write(1, "clear")
        self.assertEqual((cleared["notes"], cleared["state"]), ([], "empty"))
        self.assertEqual(self.request(bank=16)["track"], 1)

    def test_invalid_or_stale_edits_do_not_replace_recent_notes(self):
        self.seq.set_bank(0, ["A4"], velocity=67)
        edited = self.write(1, "notes", value="Cb4  Bb4 F#3")
        self.assertEqual(edited["notes"], ["B3", "A#4", "F#3"])
        self.assertEqual(self.seq.snapshot()[0]["velocity"], 67)
        for text in ("", "H4"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.write(1, "notes", value=text)
        self.assertEqual(self.request()["notes"], edited["notes"])
        self.seq.set_bank(0, ["G5"])
        with self.assertRaises(ValueError):
            self.request(bank=1, revision=edited["revision"], action="clear")
        self.assertEqual(self.request()["notes"], ["G5"])


class PrivateSocketTests(unittest.TestCase):
    def setUp(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        self.base = root / "runtime"
        self.base.mkdir()
        self.directory = self.base / f"vcpi-{os.getuid()}"
        enter_context(self, patch("vcpi.paths._FALLBACK_DIR", self.directory))
        self.path = self.directory / "vcpi.sock"
        self.server = VcpiServer(Mock(), self.path)
        self.addCleanup(self.server.shutdown)
        enter_context(self, patch.object(socket.socket, "accept", side_effect=OSError))

    def test_creates_private_directory_and_replaces_owned_stale_socket(self):
        self.server.start()
        self.assertEqual(self.directory.stat().st_mode & 0o077, 0)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        other = VcpiServer(Mock(), self.path)
        self.addCleanup(other.shutdown)
        other.start()
        self.assertTrue(self.path.is_socket())

    def _assert_refused(self):
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        with self.assertRaises(PermissionError):
            self.server.start()
        self.assertTrue(self.path.is_socket())
        with socket.socket(socket.AF_UNIX) as client, self.assertRaises(PermissionError):
            connect_socket(client, self.path)

    def test_refuses_symlink_directory_before_stale_socket_removal(self):
        target = self.base / "other"
        target.mkdir()
        self.directory.symlink_to(target, target_is_directory=True)
        self._assert_refused()

    def test_refuses_group_writable_directory(self):
        self.directory.mkdir()
        self.directory.chmod(0o770)
        self._assert_refused()

    def test_refuses_replaceable_directory(self):
        self.directory.mkdir()
        self.base.chmod(0o777)
        self._assert_refused()

    def test_refuses_unexpected_directory_or_socket_owner(self):
        self.directory.mkdir()
        lstat = Path.lstat
        for entry in (self.directory, self.path):
            with self.subTest(entry=entry):
                def foreign_owner(path):
                    info = lstat(path)
                    if path == entry:
                        return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
                    return info

                with patch.object(Path, "lstat", foreign_owner):
                    self._assert_refused()
                self.path.unlink()

    def test_checks_peer_against_socket_owner_before_accepting_banner(self):
        self.directory.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.path))
            listener.listen(2)
            with socket.socket(socket.AF_UNIX) as client:
                connect_socket(client, self.path)
            with socket.socket(socket.AF_UNIX) as client, \
                    patch("vcpi.paths._peer_uid", return_value=os.geteuid() + 1), \
                    self.assertRaisesRegex(PermissionError, "socket peer"):
                connect_socket(client, self.path)


class SocketSessionTests(unittest.TestCase):
    def setUp(self):
        self.server = VcpiServer(Mock())
        self.addCleanup(self.server.shutdown)

    def _connect(self):
        client, peer = socket.socketpair()
        enter_context(self, client)
        client.settimeout(2)
        self.server._start_client(peer)
        stream = enter_context(self, client.makefile("r", encoding="utf-8"))
        return client, stream

    def test_client_limit_preserves_existing_session_and_releases_slot(self):
        with patch("vcpi.server.MAX_CLIENTS", 1):
            first, reader = self._connect()
            self.assertIsNotNone(_read_response_lines(reader))
            _, rejected = self._connect()
            self.assertEqual(rejected.readline(), "")
            first.sendall(b"\n")
            self.assertEqual(_read_response_lines(reader), [])
            first.shutdown(socket.SHUT_RDWR)
            self.server._cmd_queue.get(timeout=2)  # Disconnect cleanup posted by reader.
            _, replacement = self._connect()
            self.assertIsNotNone(_read_response_lines(replacement))

    def test_oversized_frame_is_limited_in_bytes_without_waiting_for_newline(self):
        with patch("vcpi.server.MAX_REQUEST_BYTES", 8):
            client, stream = self._connect()
            self.assertIsNotNone(_read_response_lines(stream))
            client.sendall("éééé".encode())
            self.assertIn("oversized request", "\n".join(_read_response_lines(stream)))
            self.assertEqual(stream.readline(), "")

    def test_recursive_deck_confirmation_is_owned_and_loads_reviewed_catalog(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        folder = root / "Set"
        nested = folder / "Nested"
        nested.mkdir(parents=True)
        first, second = nested / "01.wav", folder / "02.FLAC"
        for path in (first, second, nested / "notes.txt"):
            path.touch()
        (nested / "alias.wav").symlink_to(first)
        (nested / "loop").symlink_to(folder, target_is_directory=True)
        self.server.host.prepare_deck_load = VcpiCore.prepare_deck_load
        self.server.host.load_deck_catalog.return_value.name = "Set"
        command = f'track 1 deck "{folder}" --no-sync-filter --name Set'

        def run(line, client="first"):
            return self.server._run_command(line, client)[0]

        summary = run(command)
        self.assertTrue(summary.startswith("\x04\n"))
        self.assertIn("2 audio files found recursively", summary)
        self.assertIn("playlist metadata bytes", summary)
        self.assertIn("track 1", summary)
        self.assertIn("no deck load is awaiting confirmation", run("\x04yes", "other"))
        self.assertIn("cancelled", run("\x04no"))
        self.assertIn("no deck load is awaiting confirmation", run("\x04yes"))
        self.server.host.load_deck_catalog.assert_not_called()

        run(command)
        (nested / "new.wav").touch()
        self.assertIn("track 1 = Set", run("\x04yes"))
        (index, catalog, name), _ = self.server.host.load_deck_catalog.call_args
        self.assertEqual((index, name), (0, "Set"))
        catalog = json.loads(catalog)
        self.assertFalse(catalog["sync_filter"])
        self.assertEqual([song["path"] for song in catalog["tracks"]], [str(second), str(first)])
        self.assertIn("no deck load is awaiting confirmation", run("\x04yes"))

    def test_oversized_recursive_deck_is_rejected_before_confirmation(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        nested = root.joinpath(*("albums" * 36,) * 3)
        nested.mkdir(parents=True)
        for index in range(500):
            (nested / f"{index:03d}{'x' * 230}.wav").touch()
        self.server.host.prepare_deck_load = VcpiCore.prepare_deck_load
        reply, _ = self.server._run_command(f'track 1 deck "{root}"', "first")
        self.assertEqual(reply.strip(), "Error: resolved deck catalog exceeds 524288 bytes")
        reply, _ = self.server._run_command("\x04yes", "first")
        self.assertIn("no deck load is awaiting confirmation", reply)
        self.server.host.load_deck_catalog.assert_not_called()

    def test_control_byte_and_undecodable_filename_do_not_break_reply_framing(self):
        replies = [("Before\n\x00\nCafé-\udcff.vst3", False), ("Next reply", False)]
        with patch.object(self.server, "_submit_command", side_effect=replies):
            client, stream = self._connect()
            self.assertIsNotNone(_read_response_lines(stream))
            client.sendall(b"status\nstatus\n")
            self.assertEqual(_read_response_lines(stream), ["Before", r"\x00", r"Café-\udcff.vst3"])
            self.assertEqual(_read_response_lines(stream), ["Next reply"])

    def test_shutdown_interrupts_idle_reader(self):
        _, stream = self._connect()
        self.assertIsNotNone(_read_response_lines(stream))
        self.server.shutdown()
        self.assertEqual(stream.readline(), "")
