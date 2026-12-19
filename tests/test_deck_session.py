"""Deck identity, session restore, routed input and daemon commands."""

import io
import json
import os
import pickle
import signal
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import wave

import numpy as np

from vcpi.audio.protocol import CONTROL_LIMIT, STATE_LIMIT
from vcpi.controllers.midi_input import MidiInputController
from vcpi.client import _read_response_lines
from vcpi.commands.cli import HostCLI
from vcpi.deck_bank import make_catalog
from vcpi.deps import HAS_MIDO, mido
from vcpi.host import VcpiCore
from vcpi.server import VcpiServer
from vcpi.sessions.snapshot import SESSION_VERSION, snapshot


class DeckSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vcpi-deck-session-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, rate in (("first", 44100), ("second", 32000)):
            with wave.open(str(self.root / f"{name}.wav"), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(rate)
                audio.writeframes(struct.pack("<h", 4096) * (rate * 2))
        self.entries = [{"id": name, "path": str(self.root / f"{name}.wav"),
                         "title": name.title()} for name in ("first", "second")]
        self.session = self.root / "session.json"
        self.hosts = []
        self.addCleanup(self.close_hosts)

    def close_hosts(self):
        for host in reversed(self.hosts):
            host.shutdown(save=False)

    def host(self):
        host = VcpiCore(session_path=str(self.session))
        self.hosts.append(host)
        return host

    def pulse_song(self, bpm=120):
        rate = 16000
        audio = np.zeros(rate * 40)
        t = np.arange(int(0.025 * rate)) / rate
        pulse = 0.7 * np.exp(-t * 180) * np.cos(2 * np.pi * 800 * t)
        for beat in np.arange(0.137, 40 - 0.025, 60 / bpm):
            begin = round(beat * rate)
            audio[begin:begin + len(pulse)] += pulse
        song = self.root / "pulse.wav"
        with wave.open(str(song), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            stream.writeframes((audio * 32767).astype("<i2").tobytes())
        return song

    def await_status(self, host, index, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = host.engine.tracks[index].deck
            if predicate(status):
                return status
            time.sleep(0.01)
        self.fail(f"deck status did not converge: {host.engine.tracks[index].deck}")

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "requires POSIX process termination")
    def test_cli_reloads_a_failed_deck_in_its_existing_slot(self):
        host = self.host()
        track = host.load_deck(0, self.entries[0]["path"], "Lead Deck", sync_filter=False)
        host.engine.set_track_state(0, gain=0.4, eq_mid=3, muted=True)
        host.route(4, 0)
        os.kill(track.worker_pid, signal.SIGKILL)
        deadline = time.monotonic() + 3
        while host.engine.tracks[0].worker_failure is None:
            if time.monotonic() >= deadline:
                self.fail("failed deck worker was not reported")
            time.sleep(0.01)

        output = io.StringIO()
        cli = HostCLI(host, stdout=output, owns_host=False)
        cli.onecmd(f'track 1 deck "{self.entries[1]["path"]}" --no-sync-filter')
        replacement = host.engine.tracks[0]
        self.assertIn("track 1 = Lead Deck", output.getvalue())
        self.assertIsNone(replacement.worker_failure)
        self.assertNotEqual(replacement.generation, track.generation)
        self.assertEqual(replacement.deck["tracks"][0]["path"], self.entries[1]["path"])
        self.assertAlmostEqual(replacement.gain, 0.4)
        self.assertEqual(replacement.eq_mid, 3)
        self.assertTrue(replacement.muted)
        self.assertEqual(replacement.midi_channels, {4})

    def test_deck_titles_come_from_tags_after_load_and_restore(self):
        song = self.root / "first.wav"
        wav = song.read_bytes()
        info = b"INFOIART\x04\x00\x00\x00DJ\x00\x00INAM\x04\x00\x00\x00Cut\x00"
        body = wav[8:] + b"LIST" + struct.pack("<I", len(info)) + info
        song.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
        host = self.host()

        def commands():
            output = io.StringIO()
            cli = HostCLI(host, stdout=output, owns_host=False)
            for command in ("status", "show 1", "show 1 playlist"):
                output.seek(0)
                output.truncate()
                cli.onecmd(command)
                yield command, output.getvalue()

        host.load_deck(0, str(self.root), sync_filter=False)
        host.save_session()
        saved = json.loads(self.session.read_text())["tracks"][0]
        self.assertEqual(saved["name"], "Deck 1")
        self.assertEqual(saved["deck"]["tracks"][0]["title"], "first")
        for command, output in commands():
            with self.subTest(stage="saved", command=command):
                self.assertIn("DJ - Cut", output)
                if command == "show 1":
                    self.assertRegex(output, r"1 \(current\)\s*\|\s*DJ - Cut")

        host.load_deck(0, str(self.root / "second.wav"), sync_filter=False)
        for command, output in commands():
            with self.subTest(stage="replaced", command=command):
                self.assertIn("second", output)
                self.assertNotIn("DJ - Cut", output)

        host.restore_session(start_audio=False)
        for command, output in commands():
            with self.subTest(stage="restored", command=command):
                self.assertIn("DJ - Cut", output)

    def test_sync_filter_default_and_optout_survive_both_hops_and_session_restore(self):
        self.pulse_song()
        host = self.host()
        restored = self.host()
        for enabled in (True, False, True):
            with self.subTest(sync_filter=enabled):
                options = {} if enabled else {"sync_filter": False}
                track = host.load_deck(0, str(self.root), **options)
                self.assertIs(track.deck["sync_filter"], enabled)
                self.assertEqual([Path(entry["path"]).name for entry in track.deck["tracks"]],
                                 ["first.wav", "pulse.wav", "second.wav"])
                self.assertEqual(track.deck["index"], 2 if enabled else 1)
                self.assertFalse(track.deck["play"])
                if enabled:
                    self.assertGreater(track.deck["song_bpms"][track.deck["track_id"]], 0)
                host.save_session()
                data = json.loads(self.session.read_text())
                saved = data["tracks"][0]["deck"]
                self.assertIs(saved["sync_filter"], enabled)
                for field in ("song_bpms", "analyzing_track_id", "bpm", "beat_confidence"):
                    self.assertNotIn(field, saved)
                restored.restore_session(start_audio=False)
                self.assertIs(restored.engine.tracks[0].deck["sync_filter"], enabled)
                self.assertEqual(restored.engine.tracks[0].deck["track_id"], saved["track_id"])
                if enabled:
                    del saved["sync_filter"]
                    self.session.write_text(json.dumps(data))
                    restored.restore_session(start_audio=False)
                    self.assertIs(restored.engine.tracks[0].deck["sync_filter"], True)
                    self.assertIs(snapshot(restored)["tracks"][0]["deck"]["sync_filter"], True)

    def test_deck_restore_fallback_preserves_the_saved_selection(self):
        self.pulse_song()
        host = self.host()
        host.load_deck(0, str(self.root))
        host.engine.set_track_state(0, gain=0.375)
        host.save_session()
        data = json.loads(self.session.read_text())
        deck = data["tracks"][0]["deck"]
        fallback = deck["track_id"]
        deck["track_id"] = deck["tracks"][0]["id"]
        self.assertNotEqual(deck["track_id"], fallback)
        original = json.dumps(data)
        self.session.write_text(original)

        restored = self.host()
        result = restored.restore_session(start_audio=False)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("saved song", result.errors[0])
        track = restored.engine.tracks[0]
        self.assertEqual(track.deck["track_id"], fallback)
        self.assertFalse(track.deck["play"])
        self.assertAlmostEqual(track.gain, 0.375)
        restored.save_session()
        self.assertEqual(self.session.read_text(), original)

    def test_invalid_sync_filter_rejected_before_host_or_session_mutation(self):
        song = self.pulse_song()
        host = self.host()
        host.load_deck(0, str(song), "Original")
        host.engine.set_parameter(0, "play", True)
        host.engine.set_track_state(0, gain=0.375, muted=True)
        host.save_session()
        before = snapshot(host)
        deck = before["tracks"][0]["deck"]
        previous = host.engine.tracks[0]
        for invalid in (None, 0, 1, "true", "false", [], {}):
            with self.subTest(sync_filter=invalid):
                with patch.object(host.engine, "request") as request, \
                        patch.object(host.midi, "clear_track_holds") as clear_holds:
                    with self.assertRaisesRegex(ValueError, "sync_filter"):
                        host.load_deck(0, str(song), "Replacement", sync_filter=invalid)
                    with self.assertRaisesRegex(ValueError, "sync_filter"):
                        host.restore_deck(0, {**deck, "sync_filter": invalid}, "Replacement")
                    request.assert_not_called()
                    clear_holds.assert_not_called()
                malformed = {**before, "bpm": 135, "focus": 2, "master_gain": 0.1,
                             "tracks": [{**before["tracks"][0],
                                         "deck": {**deck, "sync_filter": invalid}}]}
                self.session.write_text(json.dumps(malformed))
                with patch.object(host.outputs, "pause") as pause:
                    with self.assertRaisesRegex(ValueError, "sync_filter"):
                        host.restore_session(start_audio=False)
                    pause.assert_not_called()
                self.assertEqual(snapshot(host), before)
                current = host.engine.tracks[0]
                self.assertEqual((current.worker_pid, current.generation),
                                 (previous.worker_pid, previous.generation))

    def test_no_sync_ready_replacement_preserves_loaded_source_and_playback(self):
        song = self.pulse_song()
        host = self.host()
        host.load_deck(0, str(song), "Original")
        host.engine.set_parameter(0, "sync", False)
        host.engine.set_parameter(0, "play", True)
        host.engine.set_track_state(0, gain=0.375, muted=True)
        host.engine.sync_state()
        before = snapshot(host)
        previous = host.engine.tracks[0]
        deck = before["tracks"][0]["deck"]
        with self.assertRaisesRegex((ValueError, RuntimeError), "No sync-ready playlist entries"):
            host.load_deck(0, str(self.root / "first.wav"), "Replacement", bpm_hint=120)
        self.assertEqual(snapshot(host), before)
        with self.assertRaisesRegex((ValueError, RuntimeError), "No sync-ready playlist entries"):
            host.restore_deck(0, {**deck, "tracks": self.entries, "track_id": "first",
                                  "song_states": {}}, "Replacement")
        self.assertEqual(snapshot(host), before)
        current = host.engine.tracks[0]
        self.assertEqual((current.worker_pid, current.generation),
                         (previous.worker_pid, previous.generation))

    def test_inline_playlist_restores_live_position_and_play_without_manifest(self):
        host = self.host()
        host.load_deck(0, str(self.root), "A", sync_filter=False)
        entries = [dict(entry) for entry in host.engine.tracks[0].deck["tracks"]]
        selected = entries[1]["id"]
        host.restore_deck(0, {
            **host.engine.tracks[0].deck, "track_id": selected,
            "song_states": {}, "cue": 0.25, "position": 0.75, "pitch": -1.25,
            "pitch_base": 1.75, "grid_octave": -1,
        }, "A")
        cli = HostCLI(host, stdout=io.StringIO(), owns_host=False)
        cli.onecmd("set 1 .midi_in 4")
        host.engine.set_track_state(0, gain=0.4, muted=True, eq_low=-12, eq_mid=3, eq_high=-6)
        host.engine.set_parameter(0, "play", True)
        host.engine.set_parameter(0, "nudge", 1)
        host.engine.set_parameter(0, "sync", False)
        host.engine.set_parameter(0, "phase_offset", -0.375)
        host.track_focus.select(5)
        host.save_session()
        saved = json.loads(self.session.read_text())
        entry = saved["tracks"][0]
        self.assertEqual(saved["focus"], 6)
        self.assertNotIn("native_state", entry)
        self.assertEqual((entry["eq_low"], entry["eq_mid"], entry["eq_high"]), (-12, 3, -6))
        self.assertEqual(entry["deck"]["tracks"], entries)
        self.assertEqual(entry["deck"]["track_id"], selected)
        self.assertEqual(entry["deck"]["cue"], 0.25)
        self.assertEqual(entry["deck"]["pitch"], -1.25)
        self.assertFalse(entry["deck"]["sync"])
        self.assertIs(entry["deck"]["sync_filter"], False)
        self.assertEqual(entry["deck"]["phase_offset"], -0.375)
        self.assertTrue(entry["deck"]["play"])
        self.assertAlmostEqual(entry["deck"]["position"], 0.75)
        self.assertEqual(entry["deck"]["song_states"][selected]["position"], 0.75)
        for state in (entry["deck"], entry["deck"]["song_states"][selected]):
            self.assertEqual((state["grid_octave"], state["pitch_base"]), (-1, 1.75))
        self.assertNotIn("nudge", entry["deck"]["song_states"][selected])
        restored = self.host()
        restored.restore_session()
        track = restored.engine.tracks[0]
        self.assertEqual(track.name, "A")
        self.assertAlmostEqual(track.gain, 0.4)
        self.assertTrue(track.muted)
        self.assertEqual((track.eq_low, track.eq_mid, track.eq_high), (-12, 3, -6))
        self.assertEqual(restored.channel_map, {3: 0})
        self.assertEqual(restored.track_focus.snapshot()[0], 5)
        status = self.await_status(restored, 0, lambda state: state.get("track_id") == selected)
        self.assertTrue(status["play"])
        self.assertFalse(status["sync"])
        self.assertIs(status["sync_filter"], False)
        self.assertFalse(track.plugin.values["sync"])
        self.assertEqual(status["nudge"], 0)
        self.assertAlmostEqual(status["pitch"], -1.25)
        self.assertEqual((status["grid_octave"], status["pitch_base"]), (-1, 1.75))
        self.assertEqual(status["phase_offset"], -0.375)
        self.assertEqual(track.plugin.values["phase_offset"], -0.375)
        self.assertAlmostEqual(status["cue"], 0.25)
        self.assertAlmostEqual(status["position"], 0.75, places=3)
        self.assertEqual(track.plugin.values["index"], 2)
        self.assertEqual(status["tracks"], entries)

    def test_loop_sizes_and_states_roundtrip_through_session_file(self):
        song = self.pulse_song()
        host = self.host()
        host.load_deck(0, str(song), bpm_hint=120)
        original = snapshot(host)["tracks"][0]["deck"]
        restored = self.host()
        for state, bars, active, anchor, position in (
            ("off", 32, 0, None, 4), ("armed", 1/16, 0, None, 4),
            ("looping", 1/32, 1/32, 3.25, 3.28125), ("resize queued", 1/16, 0.5, 3.25, 4),
            ("exit queued", 16, 4, 1.25, 4),
        ):
            with self.subTest(state=state):
                saved_loop = dict(loop_state=state, loop_bars=bars,
                                  active_loop_bars=active, loop_start=anchor)
                host.restore_deck(0, {**original, **saved_loop, "position": position,
                                      "play": True, "song_states": {}})
                host.save_session()
                saved = json.loads(self.session.read_text())["tracks"][0]["deck"]
                self.assertEqual({key: saved[key] for key in saved_loop}, saved_loop)
                restored.restore_session(start_audio=False)
                track = restored.engine.tracks[0]
                self.assertEqual({key: track.deck[key] for key in saved_loop}, saved_loop)
                self.assertEqual(track.deck["position"], position)
                self.assertEqual(track.plugin.values["loop_bars"], bars)
                self.assertIs(track.plugin.values["loop"], state not in ("off", "exit queued"))

    def test_daemon_shutdown_checkpoint_restores_active_loop(self):
        host = self.host()
        song = self.pulse_song()
        host.load_deck(0, str(song), bpm_hint=120)
        deck = snapshot(host)["tracks"][0]["deck"]
        first = deck["tracks"][0]["id"]
        second = {**deck["tracks"][0], "id": "other-song"}
        inactive = {"position": 11, "cue": 0, "pitch": 0, "phase_offset": 0,
                    "sync": True, "play": False, "grid_octave": 1, "pitch_base": 0.85,
                    "loop": {"loop_state": "looping", "loop_bars": 2,
                             "active_loop_bars": 2, "loop_start": 10}}
        host.restore_deck(0, {**deck, "tracks": [*deck["tracks"], second], "position": 32,
                              "play": True, "song_states": {},
                              "loop_state": "looping", "loop_bars": 4,
                              "active_loop_bars": 4, "loop_start": 31})
        host.engine.deck_command(0, "play_toggle")
        stopped = host.engine.tracks[0].deck
        self.assertFalse(stopped["play"])
        self.assertEqual(stopped["loop_state"], "looping")
        current = snapshot(host)["tracks"][0]["deck"]
        host.restore_deck(0, {**current, "song_states": {**current["song_states"], second["id"]: inactive}})
        host.shutdown()

        restored = self.host()
        restored.restore_session(start_audio=False)
        track = restored.engine.tracks[0]
        self.assertIs(track.plugin.values["loop"], True)
        self.assertEqual(track.deck["loop_state"], "looping")
        self.assertEqual(track.deck["loop_start"], 31)
        self.assertEqual(track.deck["active_loop_bars"], 4)
        self.assertFalse(track.deck["play"])
        self.assertEqual(track.deck["song_states"][second["id"]], inactive)
        self.assertEqual(track.deck["song_states"][first]["loop"]["loop_start"], 31)

    def test_mixed_bpm_hints_roundtrip_in_current_format(self):
        host = self.host()
        host.load_deck(0, str(self.root), bpm_hint=174, sync_filter=False)
        deck = snapshot(host)["tracks"][0]["deck"]
        entries = deck["tracks"]
        self.assertEqual([entry["bpm_hint"] for entry in entries], [174, 174])
        entries[1]["bpm_hint"] = 87.25
        entries.append({key: value for key, value in
                        {**entries[0], "id": "unhinted"}.items() if key != "bpm_hint"})
        host.restore_deck(0, deck)
        host.save_session()
        saved = json.loads(self.session.read_text())
        self.assertEqual(saved["tracks"][0]["deck"]["tracks"], entries)
        self.assertNotIn("bpm_hint", saved["tracks"][0]["deck"])
        self.assertNotIn("bpm_hint", saved["tracks"][0]["deck"]["tracks"][2])

        restored = self.host()
        restored.restore_session(start_audio=False)
        self.assertEqual(restored.engine.tracks[0].deck["tracks"], entries)
        self.assertEqual(snapshot(restored)["tracks"][0]["deck"]["tracks"], entries)

    def test_unvisited_song_bpms_reach_host_cache_and_stay_out_of_sessions(self):
        song = self.pulse_song(83)
        entries = [
            dict(self.entries[0]),
            {"id": "slow", "path": str(song), "title": "Slow", "bpm_hint": 83},
            {"id": "fast", "path": str(song), "title": "Fast", "bpm_hint": 174},
            {"id": "missing", "path": str(self.root / "absent.wav"), "title": "Missing"},
        ]
        host = self.host()
        host.engine.request("load_deck", track_index=0, catalog=make_catalog(
            "analysis", entries, track_id="first", cue=0.1, pitch=2, position=0.25,
            sync=False, phase_offset=0.125, sync_filter=False))
        track = host.engine.tracks[0]
        identity = (track.worker_pid, track.generation)
        transport = {key: track.deck[key] for key in (
            "track_id", "requested_track_id", "position", "cue", "pitch", "play",
            "sync", "phase_offset", "bpm")}
        ids = {entry["id"] for entry in entries}
        # Only read the control cache while both native owners publish asynchronously.
        with patch.object(host.engine, "request", side_effect=AssertionError("unexpected RPC")):
            status = self.await_status(
                host, 0, lambda state: set(state.get("song_bpms", {})) == ids
                and all(value is not None for value in state["song_bpms"].values())
                and state.get("analyzing_track_id") == "", timeout=15)
        self.assertEqual({key: status[key] for key in transport}, transport)
        self.assertEqual((track.worker_pid, track.generation), identity)
        self.assertEqual(status["song_bpms"]["first"], 0)
        self.assertEqual(status["song_bpms"]["missing"], 0)
        self.assertAlmostEqual(status["song_bpms"]["slow"], 83, delta=0.2)
        self.assertAlmostEqual(status["song_bpms"]["fast"], 166, delta=0.2)
        self.assertEqual(status["tracks"], entries)
        self.assertFalse(status["error"])
        self.assertFalse(track.worker_failure)
        expected = dict(status["song_bpms"])
        host.save_session()
        self.assertEqual(host.engine.tracks[0].deck["song_bpms"], expected)
        self.assertEqual(host.engine.tracks[0].deck["analyzing_track_id"], "")
        saved = json.loads(self.session.read_text())
        saved_deck = saved["tracks"][0]["deck"]
        self.assertEqual(saved_deck["tracks"], entries)
        for field in ("song_bpms", "analyzing_track_id", "bpm", "beat_confidence"):
            self.assertNotIn(field, saved_deck)
            self.assertTrue(all(field not in entry for entry in saved_deck["tracks"]))
        # A readable entry that wasn't in the load pass must not start analysis
        # on restore, even though its audio would produce a reliable grid.
        entries = [*entries, {**entries[1], "id": "uncached", "bpm_hint": 120}]
        saved_deck["tracks"] = entries
        self.session.write_text(json.dumps(saved))
        restored = self.host()
        restored.restore_session(start_audio=False)
        completed = self.await_status(
            restored, 0, lambda state: len(state.get("song_bpms", {})) == len(entries)
            and all(bpm is not None for bpm in state["song_bpms"].values()))
        self.assertEqual(completed["tracks"], entries)
        self.assertEqual(completed["track_id"], "first")
        self.assertEqual(completed["song_bpms"], {**expected, "uncached": 0})
        self.assertEqual(completed["analyzing_track_id"], "")

    def test_k2_phase_detents_accumulate_clamp_and_leave_focus_alone(self):
        host = self.host()
        host.load_deck(0, self.entries[0]["path"], sync_filter=False)
        host.load_deck(1, str(self.pulse_song()), bpm_hint=120)
        controller = host.midi.xonek2
        controller.on_midi(([0x9E, 41, 127], 0))  # Focus the second deck.
        focus = host.track_focus.snapshot()
        self.assertEqual(focus[0], 1)
        host.engine.set_parameter(1, "sync", True)
        host.engine.set_parameter(1, "play", True)
        host.engine.set_parameter(1, "phase_offset", 0.125)

        for values, expected in (((1, 1, 127), 0.125 + 1 / 128),
                                 ((63, 63), 0.5), ((64, 64), -0.5)):
            for value in values:
                controller.on_midi(([0xBE, 20, value], 0))
            self.await_status(host, 1, lambda s: s["phase_offset"] == expected)

        controller.on_midi(([0x9E, 13, 127], 0))  # Plain left press resets before the next detent.
        controller.on_midi(([0xBE, 20, 127], 0))
        self.await_status(host, 1, lambda s: s["phase_offset"] == -1 / 128)
        self.assertEqual(host.track_focus.snapshot(), focus)
        self.assertEqual(host.engine.tracks[0].deck["phase_offset"], 0)

    def test_unshifted_k2_confirmation_can_return_to_loaded_song(self):
        host = self.host()
        track = host.load_deck(0, str(self.root), sync_filter=False)
        first, second = (entry["id"] for entry in track.deck["tracks"])
        controller = host.midi.xonek2

        def tap(note):
            controller.on_midi(([0x9E, note, 127], 0))
            controller.on_midi(([0x8E, note, 127], 0))

        host.screen_pages.enable_follow()
        tap(14)
        self.assertEqual(host.screen_pages.snapshot(), ("playlist", "follow"))
        tap(37)  # Cue Jump also brings the Decks page back in Follow mode.
        self.assertEqual(host.screen_pages.snapshot(), ("decks", "follow"))
        tap(27)
        tap(27)  # Return to playlist mode before using the encoder.
        controller.on_midi(([0xBE, 21, 1], 0))
        self.assertEqual(host.screen_pages.snapshot(), ("playlist", "follow"))
        tap(14)
        # With audio stopped the second song is still pending when we turn back.
        pending = self.await_status(host, 0, lambda s: s["loading"] and s["requested_track_id"] == second)
        self.assertEqual(pending["track_id"], first)
        controller.on_midi(([0xBE, 21, 127], 0))
        tap(14)
        status = self.await_status(host, 0, lambda s: not s["loading"] and s["requested_track_id"] == first)
        self.assertEqual(status["track_id"], first)

    def test_sort_bpm_renumbers_slots_and_persists_without_reloading(self):
        song = self.pulse_song(83)
        entries = [
            {"id": "fast", "path": str(song), "title": "Fast", "bpm_hint": 174},
            dict(self.entries[0]),
            {"id": "slow", "path": str(song), "title": "Slow", "bpm_hint": 83},
            {"id": "tied", "path": str(song), "title": "Tied", "bpm_hint": 83},
            {"id": "missing", "path": str(self.root / "absent.wav"), "title": "Missing"},
        ]
        host = self.host()
        host.engine.request("load_deck", track_index=0, catalog=make_catalog(
            "sort", entries, track_id="fast", cue=0.1, pitch=2, position=0.25,
            sync=False, phase_offset=0.125, sync_filter=False))
        before = self.await_status(host, 0, lambda s: not s["analyzing_track_id"]
                                   and all(s["song_bpms"].get(e["id"]) is not None for e in entries))
        keep = {key: before[key] for key in ("track_id", "position", "cue", "pitch",
                                             "phase_offset", "play", "song_states", "song_bpms")}
        track = host.engine.tracks[0]
        server = VcpiServer(host)
        text, _ = server._run_command("track 1 deck sort bpm", "test")
        self.assertNotIn("Error:", text)
        after = host.engine.tracks[0]
        self.assertEqual((after.worker_pid, after.generation), (track.worker_pid, track.generation))
        self.assertEqual({key: after.deck[key] for key in keep}, keep)
        self.assertEqual(after.plugin.values["index"], 3)
        expected = [entries[i] for i in (2, 3, 0, 1, 4)]
        self.assertEqual(after.deck["tracks"], expected)

        host.save_session()
        restored = self.host()
        restored.restore_session(start_audio=False)
        self.assertEqual(restored.engine.tracks[0].deck["tracks"], expected)
        self.assertEqual(restored.engine.tracks[0].deck["index"], 3)

        text, _ = server._run_command("set 1 index 2", "test")
        self.assertNotIn("Error:", text)
        self.await_status(host, 0, lambda s: s["requested_track_id"] == "tied")
        # A MIDI selection resolved using the old layout must still target the
        # same song when it reaches the owner after slot numbers have changed.
        host.engine.enqueue_deck_selection(0, 3, "slow", generation=after.generation)
        self.await_status(host, 0, lambda s: s["requested_track_id"] == "slow")
        self.assertEqual(host.engine.tracks[0].deck["requested_index"], 1)

    def test_malformed_bpm_hints_preserve_existing_deck_on_load_and_restore(self):
        host = self.host()
        host.load_deck(0, str(self.root / "first.wav"), "Original", bpm_hint=174,
                       sync_filter=False)
        self.await_status(host, 0, lambda state: state.get("state") == "ready")
        host.engine.set_track_state(0, gain=0.375, muted=True)
        previous = host.engine.tracks[0]
        deck = snapshot(host)["tracks"][0]["deck"]
        for hint in (True, False, "174", [], {}, 59.999, 200.001,
                     float("nan"), float("inf"), float("-inf"), None):
            with self.subTest(hint=hint):
                if hint is not None:
                    with self.assertRaisesRegex(ValueError, "BPM hint"):
                        host.load_deck(0, str(self.root / "second.wav"),
                                       "Replacement", bpm_hint=hint)
                malformed = {**deck, "tracks": [
                    {**entry, "bpm_hint": hint} for entry in deck["tracks"]]}
                with self.assertRaisesRegex(ValueError, "BPM hint"):
                    host.restore_deck(0, malformed, "Replacement")
                current = host.engine.tracks[0]
                self.assertEqual((current.worker_pid, current.generation),
                                 (previous.worker_pid, previous.generation))
                self.assertEqual(current.name, "Original")
                self.assertEqual(current.gain, 0.375)
                self.assertTrue(current.muted)
                self.assertEqual(snapshot(host)["tracks"][0]["deck"], deck)

    def test_synced_session_restores_selected_song_phase_offset(self):
        host = self.host()
        host.load_deck(0, str(self.root), sync_filter=False)
        entry = host.engine.tracks[0].deck["tracks"][1]
        selected = entry["id"]
        # Restore the desired selection directly: stopped output cannot commit a queued switch.
        host.restore_deck(0, {**host.engine.tracks[0].deck, "track_id": selected},
                          name=host.engine.tracks[0].name)
        host.engine.set_parameter(0, "phase_offset", 0.5)
        host.save_session()
        saved = json.loads(self.session.read_text())
        self.assertEqual(saved["tracks"][0]["deck"]["track_id"], selected)
        self.assertEqual(saved["tracks"][0]["deck"]["phase_offset"], 0.5)
        restored = self.host()
        with self.assertLogs("vcpi.sessions.restore", level="INFO") as captured:
            restored.restore_session(start_audio=False)
        self.assertIn(f"[session] track 1: {entry['title']}",
                      [record.getMessage() for record in captured.records])
        status = self.await_status(restored, 0, lambda state: state.get("state") == "ready")
        self.assertEqual(status["track_id"], selected)
        self.assertEqual(status["phase_offset"], 0.5)
        self.assertTrue(status["sync"])
        self.assertFalse(status["play"])
        self.assertEqual(restored.engine.tracks[0].plugin.values["phase_offset"], 0.5)

    def test_all_song_states_roundtrip_with_selected_live_overlay(self):
        host = self.host()
        host.load_deck(0, str(self.root), sync_filter=False)
        deck = host.engine.tracks[0].deck
        first, second = (entry["id"] for entry in deck["tracks"])
        states = {
            first: {"position": 0.4, "cue": 0.1, "pitch": -3,
                    "sync": False, "phase_offset": -0.2, "play": True, "grid_octave": -1, "pitch_base": 1.8},
            second: {"position": 1.2, "cue": 0.6, "pitch": 4,
                     "sync": True, "phase_offset": 0.3, "play": False, "grid_octave": 1, "pitch_base": 0.7},
        }
        host.restore_deck(0, {**deck, "track_id": second, "song_states": states,
                              "position": 0, "cue": 0, "pitch": 0, "play": True})
        status = host.engine.tracks[0].deck
        self.assertEqual(status["song_states"], states)
        self.assertEqual({key: status[key] for key in states[second]}, states[second])
        host.engine.set_parameter(0, "pitch", 5)
        host.engine.set_parameter(0, "phase_offset", 0.4)
        host.engine.set_parameter(0, "nudge", -1)
        host.save_session()
        expected = {first: states[first], second: {**states[second], "pitch": 5,
                                                   "pitch_base": 1, "phase_offset": 0.4}}
        saved = json.loads(self.session.read_text())["tracks"][0]["deck"]
        self.assertEqual(saved["song_states"], expected)
        restored = self.host()
        restored.restore_session(start_audio=False)
        current = restored.engine.tracks[0].deck
        self.assertEqual(current["song_states"], expected)
        self.assertEqual(current["nudge"], 0)
        self.assertEqual(current["track_id"], second)
        # Reload the other identity to exercise constructor map precedence.
        restored.restore_deck(0, {**saved, "track_id": first})
        current = restored.engine.tracks[0].deck
        self.assertEqual({key: current[key] for key in states[first]}, states[first])
        self.assertEqual(current["song_states"], expected)

    def test_k2_cue_light_tracks_focused_song_and_survives_saving_cue_at_start(self):
        host = self.host()
        host.load_deck(0, str(self.root / "first.wav"), sync_filter=False)
        host._stop_deck_clock()
        cue_led = []

        def send(message):
            if message[1] == 37:
                cue_led.append(message[0])

        port = SimpleNamespace(name="K2", send=send)
        with patch.object(host.midi.xonek2, "_output", port):
            host.midi.xonek2.refresh_leds()
            self.assertEqual(cue_led, [0x8E])
            host.midi.xonek2.on_midi(([0x9E, 38, 127], 0))  # Press C at position zero.
            host.midi.xonek2.on_midi(([0x8E, 38, 127], 0))
            host.engine.sync_state()
            self.assertEqual(cue_led, [0x8E, 0x9E])
            host.track_focus.select(1)
            host.track_focus.select(0)
            self.assertEqual(cue_led, [0x8E, 0x9E, 0x8E, 0x9E])
        host.save_session()

        restored = self.host()
        restored.restore_session(start_audio=False)
        restored._stop_deck_clock()
        cue_led.clear()
        with patch.object(restored.midi.xonek2, "_output", port):
            restored.midi.xonek2.refresh_leds()
            self.assertEqual(cue_led, [0x9E])
            restored.load_deck(0, str(self.root / "second.wav"), sync_filter=False)
            self.assertEqual(cue_led, [0x9E, 0x8E])
            with patch("vcpi.controllers.xone_k2.monotonic", return_value=10) as clock:
                restored.midi.xonek2.on_midi(([0x9E, 38, 127], 0))
                restored.midi.xonek2.on_midi(([0x8E, 38, 127], 0))
                restored.engine.sync_state()
                self.assertEqual(cue_led, [0x9E, 0x8E, 0x9E])
                restored.midi.xonek2.on_midi(([0x9E, 38, 127], 0))
                clock.return_value = 10.6
                restored.midi.xonek2.poll(0.5)
                restored.engine.sync_state()
                self.assertEqual(cue_led, [0x9E, 0x8E, 0x9E, 0x8E])
                restored.midi.xonek2.on_midi(([0x8E, 38, 127], 0))
                restored.engine.sync_state()
                self.assertEqual(cue_led, [0x9E, 0x8E, 0x9E, 0x8E])

    def test_waveform_and_phrase_markers_reach_host_cache_without_becoming_session_data(self):
        host = self.host()
        host.load_deck(0, str(self.pulse_song()), bpm_hint=120)
        with patch.object(host.engine, "request", side_effect=AssertionError("unexpected RPC")):
            status = self.await_status(host, 0, lambda state: state.get("waveform"))
        self.assertIsInstance(status["waveform"], bytes)
        self.assertGreater(max(status["waveform"][::3]), 0)
        detail, head = status["waveform_detail"]
        self.assertIsInstance(detail, bytes)
        self.assertGreater(max(detail[::3]), 0)
        self.assertEqual(head, 0)
        (marker,) = status["waveform_markers"]
        self.assertAlmostEqual(marker, 0.137 / 8, delta=0.005)
        for marker, seconds in zip(status["waveform_overview_markers"], (0.137, 16.137, 32.137), strict=True):
            self.assertAlmostEqual(marker, seconds / status["duration"], delta=0.005)
        host.save_session()
        deck = json.loads(self.session.read_text())["tracks"][0]["deck"]
        self.assertNotIn("waveform", deck)
        self.assertNotIn("waveform_detail", deck)
        self.assertNotIn("waveform_markers", deck)
        self.assertNotIn("waveform_overview_markers", deck)

    def test_large_song_maps_propagate_through_live_status_channels(self):
        host = self.host()
        count = 1800
        identities = [f"song-{index:04d}-" + "x" * 64 for index in range(count)]
        host.restore_deck(0, {
            "bank_id": "large-set", "bank_path": "session:large-set", "track_id": identities[0],
            "tracks": [{"id": identity, "path": str(self.root / "first.wav"),
                        "title": str(index)} for index, identity in enumerate(identities)],
            "cue": 0, "pitch": 0, "position": 0, "play": False,
            "sync": True, "phase_offset": 0, "song_states": {},
            "sync_filter": False,
        })
        host.engine.set_parameter(0, "phase_offset", 0.25)
        status = self.await_status(
            host, 0, lambda state: state.get("phase_offset") == 0.25
            and len(state.get("song_states", {})) == count
            and len(state.get("song_bpms", {})) == count)
        self.assertEqual(status["song_states"][identities[0]]["phase_offset"], 0.25)
        self.assertEqual(status["song_states"][identities[-1]]["position"], 0)
        self.assertEqual(set(status["song_bpms"]), set(identities))
        self.assertIn("analyzing_track_id", status)
        self.assertFalse(host.engine.tracks[0].worker_failure)
        for field in ("song_states", "song_bpms"):
            self.assertGreater(len(pickle.dumps(status[field])), CONTROL_LIMIT)
        self.assertLess(len(pickle.dumps(status)), STATE_LIMIT)
        host.save_session()
        saved = json.loads(self.session.read_text())["tracks"][0]["deck"]
        self.assertEqual(len(saved["song_states"]), count)
        self.assertNotIn("song_bpms", saved)
        self.assertNotIn("analyzing_track_id", saved)
        captured = host.engine.tracks[0].deck
        self.assertEqual(set(captured["song_bpms"]), set(identities))
        self.assertIn("analyzing_track_id", captured)

        restored = self.host()
        result = restored.restore_session(start_audio=False)
        self.assertEqual(result.errors, ())
        restored_deck = restored.engine.tracks[0].deck
        self.assertEqual(len(restored_deck["tracks"]), count)
        self.assertEqual(restored_deck["track_id"], identities[0])
        self.assertEqual(restored_deck["phase_offset"], 0.25)

    def test_invalid_phase_offset_restore_preserves_existing_deck(self):
        host = self.host()
        host.load_deck(0, str(self.root / "first.wav"), sync_filter=False)
        host.engine.set_parameter(0, "phase_offset", 0.25)
        host.engine.set_parameter(0, "nudge", 0.75)
        self.await_status(host, 0, lambda state: state.get("state") == "ready")
        previous = host.engine.tracks[0]
        fields = ("track_id", "cue", "pitch", "play", "sync", "nudge", "phase_offset")
        before = {key: previous.deck[key] for key in fields}
        deck = dict(snapshot(host)["tracks"][0]["deck"])
        for phase_offset in (-0.500001, 0.500001, float("-inf"), float("inf"), float("nan")):
            with self.subTest(phase_offset=phase_offset):
                with self.assertRaisesRegex(ValueError, "phase offset"):
                    host.restore_deck(0, {**deck, "phase_offset": phase_offset}, "Replacement")
                current = host.engine.tracks[0]
                self.assertEqual(current.worker_pid, previous.worker_pid)
                self.assertEqual(current.generation, previous.generation)
                self.assertEqual(current.name, previous.name)
                self.assertEqual({key: current.deck[key] for key in fields}, before)

    def test_invalid_inline_decks_report_errors_but_restore_other_tracks(self):
        deck = {"bank_path": "session:live-set", "bank_id": "live-set",
                "tracks": self.entries, "track_id": "first", "cue": 0, "pitch": 0,
                "position": 0, "play": False, "sync": True, "phase_offset": 0,
                "song_states": {}, "sync_filter": False}
        for fields in (
                {"track_id": "removed"},
                {"bank_id": ""},
                {"track_id": ""},
                {"tracks": [{"id": "first", "path": str(self.root / "missing.wav")}]},
                {"tracks": []}):
            with self.subTest(fields=fields):
                self.session.write_text(json.dumps({
                    "version": SESSION_VERSION, "tracks": [
                        {"kind": "deck", "name": "Invalid", "deck": {**deck, **fields}},
                        {"kind": "deck", "name": "Unaffected", "deck": deck},
                    ]}))
                restored = self.host()
                with self.assertLogs("vcpi.sessions", level="WARNING") as messages:
                    restored.restore_session(start_audio=False)
                self.assertIsNone(restored.engine.tracks[0])
                self.assertEqual(restored.engine.tracks[1].name, "Unaffected")
                self.assertEqual(restored.engine.tracks[1].deck["track_id"], "first")
                self.assertTrue(any("track 1 (deck)" in line for line in messages.output))

    def test_manifest_only_deck_is_rejected_without_reading_bank(self):
        bank = self.root / "live set.json"
        bank.write_text(json.dumps({"version": 1, "id": "live-set", "tracks": self.entries}))
        deck = {"bank_path": str(bank), "bank_id": "live-set", "track_id": "first",
                "cue": 0, "pitch": 0, "position": 0, "play": False,
                "sync": True, "phase_offset": 0, "song_states": {}, "sync_filter": False}
        self.session.write_text(json.dumps({
            "version": SESSION_VERSION, "tracks": [
                {"kind": "deck", "name": "Manifest", "path": str(bank), "deck": deck},
                {"kind": "deck", "name": "Unaffected",
                 "deck": {**deck, "tracks": self.entries}},
            ]}))
        restored = self.host()
        open_path = Path.open

        def open_without_bank(path, *args, **kwargs):
            self.assertNotEqual(path, bank, "session restore must not read bank manifests")
            return open_path(path, *args, **kwargs)

        with patch.object(Path, "open", open_without_bank):
            with self.assertLogs("vcpi.sessions", level="WARNING") as messages:
                restored.restore_session(start_audio=False)
        self.assertIsNone(restored.engine.tracks[0])
        self.assertEqual(restored.engine.tracks[1].name, "Unaffected")
        self.assertEqual(restored.engine.tracks[1].deck["track_id"], "first")
        self.assertTrue(any("deck tracks are required" in line for line in messages.output))

    def test_snapshot_persists_committed_selection_not_requested(self):
        host = self.host()
        host.load_deck(0, str(self.root / "first.wav"), sync_filter=False)
        selected = host.engine.tracks[0].deck["track_id"]
        with host.engine.state_lock:
            host.engine.tracks[0].deck.update(requested_track_id="second", state="loading")
            saved = snapshot(host)
        self.assertEqual(saved["tracks"][0]["deck"]["track_id"], selected)
        self.assertNotIn("requested_track_id", saved["tracks"][0]["deck"])
        self.assertNotIn("native_state", saved["tracks"][0])

    @unittest.skipUnless(HAS_MIDO, "mido required for routed MIDI")
    def test_real_routed_midi_disconnect_unroute_and_replacement_clear_nudge(self):
        host = self.host()
        host.load_deck(0, str(self.root / "first.wav"), sync_filter=False)
        host.load_deck(1, str(self.root / "first.wav"), sync_filter=False)
        host.route(0, 0)
        host.route(1, 1)
        controller = MidiInputController(host.engine)
        host.midi.inputs.append(controller)

        def send(raw):
            controller.on_midi((raw, 0.0))
            host.engine.sync_state()

        send(mido.Message("control_change", channel=0, control=20, value=127).bytes())
        self.await_status(host, 0, lambda state: state.get("pitch") == 16)
        self.assertEqual(host.engine.tracks[1].deck["pitch"], 0)
        send(mido.Message("note_on", channel=0, note=64, velocity=127).bytes())
        self.await_status(host, 0, lambda state: state.get("nudge") == 1)
        self.assertEqual(host.engine.tracks[1].deck["nudge"], 0)
        send(mido.Message("note_on", channel=0, note=64, velocity=0).bytes())
        self.await_status(host, 0, lambda state: state.get("nudge") == 0)
        send([0x90, 63, 127])
        host.unroute(0)
        host.engine.sync_state()
        self.await_status(host, 0, lambda state: state.get("nudge") == 0)
        host.route(0, 0)
        send([0x90, 64, 127])
        controller.close()
        host.engine.sync_state()
        self.await_status(host, 0, lambda state: state.get("nudge") == 0)
        send([0x90, 63, 127])
        old_generation = host.engine.tracks[0].generation
        host.remove_instrument(0)
        host.load_deck(0, str(self.root / "first.wav"), sync_filter=False)
        self.assertNotEqual(host.engine.tracks[0].generation, old_generation)
        self.assertEqual(host.engine.tracks[0].deck["nudge"], 0)
        send([0x90, 64, 127])
        self.await_status(host, 0, lambda state: state.get("nudge") == 1)
        send([0x80, 63, 0])  # late release from old generation cannot clear new hold
        self.assertEqual(host.engine.tracks[0].deck["nudge"], 1)
        send([0x80, 64, 0])
        self.await_status(host, 0, lambda state: state.get("nudge") == 0)

    @unittest.skipUnless(HAS_MIDO, "mido required for controller MIDI")
    def test_nudges_from_two_inputs_cannot_follow_a_song_switch(self):
        host = self.host()
        engine = host.engine
        engine.request("load_deck", track_index=0, name="set",
                       catalog=make_catalog("set", self.entries, sync_filter=False))
        host.route(0, 0)
        keys = MidiInputController(engine, nudges=host.midi._nudges)
        host.midi.inputs.append(keys)
        beatstep = host.midi.beatstep
        profile = beatstep.profile
        status = (0x90 if profile.pad_type == "note" else 0xB0) | profile.control_channel
        beatstep.on_midi(([status, profile.pad_numbers[4], 127], 0))
        keys.on_midi(([0x90, 64, 127], 0))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["nudge"], 0)

        # With output stopped, commit the second song in the same worker and
        # bank while the controllers can still see the first song's snapshot.
        publish = engine._apply_state

        def delayed_publication(state, **kwargs):
            keys.on_midi(([0x80, 64, 0], 0))
            publish(state, **kwargs)

        with patch.object(engine, "_apply_state", delayed_publication):
            engine.request("update_deck_catalog", track_index=0,
                           catalog=make_catalog("set", self.entries[1:], sync_filter=False))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["track_id"], "second")
        self.assertEqual(engine.tracks[0].deck["nudge"], 0)
        keys.on_midi(([0x90, 64, 127], 0))
        beatstep.on_midi(([status, profile.pad_numbers[4], 0], 0))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["nudge"], 1)
        keys.on_midi(([0x80, 64, 0], 0))
        engine.sync_state()
        self.assertEqual(engine.tracks[0].deck["nudge"], 0)

    @unittest.skipUnless(HAS_MIDO, "mido required for controller MIDI")
    def test_playlist_cleanup_keeps_new_hold_acquired_during_tag_read(self):
        host = self.host()
        path = self.entries[0]["path"]
        previous = host.load_deck(0, path, sync_filter=False)
        host.route(0, 0)
        keys = MidiInputController(host.engine, nudges=host.midi._nudges)
        host.midi.inputs.append(keys)
        keys.on_midi(([0x90, 63, 127], 0))

        def read_labels(entries):
            keys.on_midi(([0x90, 64, 127], 0))
            return {}

        with patch("vcpi.audio.client.read_song_labels", read_labels):
            current = host.load_deck(0, path, sync_filter=False)
        self.assertEqual(previous.generation, current.generation)
        self.assertNotEqual(previous.deck["bank_id"], current.deck["bank_id"])
        keys.on_midi(([0x80, 63, 0], 0))
        host.engine.sync_state()
        self.assertEqual(host.engine.tracks[0].deck["nudge"], 1)
        keys.on_midi(([0x80, 64, 0], 0))
        host.engine.sync_state()
        self.assertEqual(host.engine.tracks[0].deck["nudge"], 0)

    @unittest.skipUnless(HAS_MIDO, "mido required for controller MIDI")
    def test_generic_reroute_preserves_dedicated_controller_nudge(self):
        host = self.host()
        host.load_deck(3, str(self.root / "first.wav"), sync_filter=False)
        host.track_focus.select(3)
        profile = host.midi.beatstep.profile
        status = (0x90 if profile.pad_type == "note" else 0xB0) | profile.control_channel
        host.midi.beatstep.on_midi(([status, profile.pad_numbers[4], 127], 0))
        host.engine.sync_state()
        self.await_status(host, 3, lambda state: state.get("nudge") == -1)
        with (patch("vcpi.midi_ports.list_midi_input_ports", return_value=["Keys"]),
              patch("vcpi.midi.MidiInPort.open_input_port", return_value="Keys")):
            keys = host.midi.open_input("Keys")
        host.route(profile.control_channel, 3)
        keys.on_midi(([0x90 | profile.control_channel, 64, 127], 0))
        host.engine.sync_state()
        self.await_status(host, 3, lambda state: state.get("nudge") == 0)
        host.unroute(profile.control_channel)
        host.engine.sync_state()
        self.assertEqual(host.engine.tracks[3].deck["nudge"], -1)
        host.midi.beatstep.on_midi(([status, profile.pad_numbers[4], 0], 0))
        host.engine.sync_state()
        self.await_status(host, 3, lambda state: state.get("nudge") == 0)


    def test_commands_use_real_daemon_client_framing(self):
        host = self.host()
        server = VcpiServer(host)
        sock, peer = socket.socketpair()
        sock.settimeout(5)
        reader = sock.makefile("r", encoding="utf-8")
        writer = sock.makefile("w", encoding="utf-8")
        handler = threading.Thread(target=server._handle_client, args=(peer,), daemon=True)
        handler.start()
        try:
            self.assertIsNotNone(_read_response_lines(reader))

            def command(text):
                writer.write(text + "\n")
                writer.flush()
                pending = server._cmd_queue.get(timeout=5)
                server._cmd_queue.put(pending)
                server._drain_commands()
                return "\n".join(_read_response_lines(reader))

            self.assertIn("track 1 = A", command(
                f'track 1 deck "{self.root / "first.wav"}" --no-sync-filter --name A'))
            first = host.engine.tracks[0]
            generation, pid = first.generation, first.worker_pid
            first_id = first.deck["track_id"]
            self.assertFalse(first.deck["play"])
            self.assertIs(first.deck["sync_filter"], False)
            self.assertNotIn("Error:", command("set 1 play true"))
            self.assertNotIn("Error:", command(
                f'track 1 deck "{self.root / "second.wav"}" --no-sync-filter'))
            track = host.engine.tracks[0]
            self.assertEqual((track.generation, track.worker_pid), (generation, pid))
            self.assertEqual(track.name, "A")
            self.assertFalse(track.deck["play"])
            self.assertNotEqual(track.deck["track_id"], first_id)
            self.assertEqual(len(track.deck["tracks"]), 1)
            self.assertEqual(track.plugin.parameters["index"].range, (1, 1))
            self.assertEqual(list(track.plugin.parameters)[:3], ["index", "seek", "nudge"])
            load_directory = f'track 1 deck "{self.root}" --name Renamed --no-sync-filter'
            summary = command(load_directory)
            self.assertTrue(summary.startswith("\x04\n"))
            self.assertIn("2 audio files found recursively", summary)
            self.assertIn("cancelled", command("\x04no"))
            self.assertEqual(host.engine.tracks[0].deck["track_id"], track.deck["track_id"])
            self.assertTrue(command(load_directory).startswith("\x04\n"))
            self.assertIn("track 1 = Renamed", command("\x04yes"))
            first_id = host.engine.tracks[0].deck["track_id"]
            self.assertEqual(host.engine.tracks[0].name, "Renamed")
            self.assertIn("pitch =", command("set 1 pitch -1.25"))
            self.assertIn("seek accepted", command("track 1 deck seek 0.5"))
            self.assertIn("cue_set accepted", command("track 1 deck cue set"))
            self.assertIn("cue accepted", command("track 1 deck cue"))
            self.assertIn("rewind accepted", command("track 1 deck rewind"))
            status_text = command("show 1 playlist")
            # Plain show wraps long paths into the third column.
            paths = "".join(line.rsplit("|", 1)[-1].strip()
                            for line in status_text.splitlines() if "|" in line)
            self.assertIn(str(self.root / "first.wav"), paths)
            self.assertIn(str(self.root / "second.wav"), paths)
            self.assertIn("index", command("get 1"))
            self.assertIn(".midi_in = 1,16", command("set 1 .midi_in 16,1"))
            self.assertIn(".midi_in = 10", command("set 16 .midi_in 10"))
            self.assertIn("channel 16 is already assigned to track 1",
                          command("set 16 .midi_in 2,16"))
            for value in ("0", "17", "1,", "on", "1,off"):
                self.assertIn("Error:", command(f"set 1 .midi_in {value}"))
            self.assertIn("Error:", command("set master .midi_in 2"))
            self.assertIn(".midi_in = 10", command("get 16 .midi_in"))
            self.assertIn(".midi_in = 1,16", command("get 1"))
            self.assertEqual(host.channel_map, {0: 0, 9: 15, 15: 0})
            self.assertIn(".midi_in = 1", command("set 1 .midi_in 1"))
            self.assertIn(".midi_in = 10,16", command("set 16 .midi_in 10,16"))
            self.assertIn(".midi_in = off", command("set 1 .midi_in off"))
            self.assertEqual(host.channel_map, {9: 15, 15: 15})
            self.assertIn("request accepted", command("set 1 index 2"))
            selected = host.engine.tracks[0].deck["tracks"][1]["id"]
            status = self.await_status(host, 0, lambda state: state.get("requested_track_id") == selected)
            self.assertEqual(status["track_id"], first_id)
            self.assertNotIn("Error:", command("track 1 clear"))
            self.assertIsNone(host.engine.tracks[0])
        finally:
            sock.shutdown(socket.SHUT_RDWR)
            writer.close()
            reader.close()
            sock.close()
            handler.join(timeout=5)
