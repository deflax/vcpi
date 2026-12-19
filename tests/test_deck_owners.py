"""Real spawned deck ownership and cache updates without audio devices."""

import json
import os
import struct
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from vcpi.midi_ports import MidiPorts
from vcpi.link import LinkSync
from vcpi.timeline import MusicalTimeline

from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio_state import PluginSnapshot, hydrate_tracks
from vcpi.commands.deck_panel import deck_panel_request
from vcpi.deck_bank import make_catalog
from vcpi.audio.control import AudioEngine
from vcpi.host import VcpiCore
from vcpi.models import InstrumentTrack, NUM_TRACKS, ScreenPages, TrackFocus
from vcpi.audio.plugin_host import PluginHost
from vcpi.audio.track_client import TrackWorker


class DeckOwnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="vcpi-deck-owner-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.wav = self.root / "tone.wav"
        with wave.open(str(self.wav), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(48000)
            stream.writeframes(struct.pack("<h", 4096) * 48000)
        self.entries = self.playlist_entries()

    def playlist_entries(self, count=3):
        return [{"id": str(i), "path": str(self.wav), "title": "Track " + str(i)}
                for i in range(1, count + 1)] + [
                    {"id": "missing", "path": str(self.root / "absent.wav"),
                     "title": "Missing"}]

    def remote(self):
        engine = RemoteAudioEngine(buffer_size=64)
        self.addCleanup(engine.shutdown)
        return engine

    def worker(self, **restore):
        worker = TrackWorker(44100, 64, 0, "load_deck", {
            "catalog": make_catalog("set", self.entries, sync_filter=False, **restore)})
        engine = AudioEngine(buffer_size=64)
        engine.publish_track(0, worker.track)

        def close():
            engine.clear_track(0)
            worker.shutdown()
            engine.shutdown()

        self.addCleanup(close)
        return worker, engine

    def await_status(self, worker, predicate, engine=None):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if engine is not None:
                engine.render_block()
                sequence = worker.transport.stats()["sequence"]
                while worker.transport.stats()["submitted"] < sequence:
                    if time.monotonic() >= deadline:
                        self.fail("deck render deadline expired")
                    time.sleep(0.001)
            worker.poll_deck_status()
            if predicate(worker.track.deck):
                return dict(worker.track.deck)
            time.sleep(0.005)
        self.fail(f"deck status deadline expired: {worker.track.deck}")

    def test_delayed_queued_clock_keeps_spawned_decks_aligned(self):
        rate, frames = 16000, 256
        audio = np.zeros(rate * 40)
        t = np.arange(round(rate * 0.025)) / rate
        pulse = 0.7 * np.exp(-t * 180) * np.cos(2 * np.pi * 800 * t)
        for beat in np.arange(0.137, 39.975, 0.5):
            start = round(beat * rate)
            audio[start:start + len(pulse)] += pulse
        percussion = self.root / "percussion.wav"
        with wave.open(str(percussion), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            stream.writeframes((audio * 32767).astype("<i2").tobytes())
        catalog = make_catalog("clock", [{"id": "pulse", "path": str(percussion),
                                          "title": "Pulse"}])
        engine = AudioEngine(sample_rate=rate, buffer_size=frames)
        self.addCleanup(engine.shutdown)
        workers = []

        def close_workers():
            for index, worker in enumerate(workers):
                engine.clear_track(index)
                worker.shutdown()

        self.addCleanup(close_workers)
        for index in range(2):
            worker = TrackWorker(rate, frames, index, "load_deck", {"catalog": catalog})
            workers.append(worker)
            engine.publish_track(index, worker.track)
            self.assertGreater(worker.track.deck["beat_confidence"], 0.65)

        def render(seconds):
            for _ in range(round(seconds * rate / frames)):
                engine.render_block()
                deadline = time.monotonic() + 5
                for worker in workers:
                    sequence = worker.transport.stats()["sequence"]
                    while worker.transport.stats()["submitted"] < sequence:
                        self.assertLess(time.monotonic(), deadline,
                                        "deck render deadline expired")
                        time.sleep(0.001)

        sampled_at = time.monotonic()
        for index in range(2):
            engine.enqueue_deck_clock(index, 120, 0, sampled_at,
                                      generation=workers[index].track.generation)
        engine.apply_pending_controls()
        for worker in workers:
            worker.request("set_parameter", name="play", value=True)
        render(8)

        sampled_at = time.monotonic()
        engine.enqueue_deck_clock(0, 120, 16, sampled_at,
                                  generation=workers[0].track.generation)
        engine.apply_pending_controls()
        # Simulate different queue/IPC latency without changing the sampled beat.
        time.sleep(0.08)
        engine.enqueue_deck_clock(1, 120, 16, sampled_at,
                                  generation=workers[1].track.generation)
        engine.apply_pending_controls()
        render(3)
        statuses = [worker.request("set_parameter", name="play", value=False)["deck"]
                    for worker in workers]
        self.assertGreater(statuses[0]["position"], 10)
        self.assertAlmostEqual(statuses[0]["position"], statuses[1]["position"], delta=0.012)

    def test_directory_playlist_replacement_resets_songs_and_retains_owner(self):
        engine = self.remote()
        host = VcpiCore.__new__(VcpiCore)
        host.engine = engine
        host.track_focus = TrackFocus()
        host.screen_pages = ScreenPages()
        host.timeline = MusicalTimeline(LinkSync())
        host.midi = MidiPorts(engine, host.timeline, host.track_focus, host.screen_pages, None)
        self.addCleanup(host.midi.close)
        folder = self.root / "playlist"
        folder.mkdir()
        for filename in ("b.WAV", "a.wav"):
            (folder / filename).write_bytes(self.wav.read_bytes())
        (folder / "alias.wav").symlink_to(folder / "a.wav")
        (folder / "notes.txt").write_text("not audio")
        nested = folder / "nested.wav"
        nested.mkdir()
        (nested / "hidden.wav").write_bytes(self.wav.read_bytes())

        track = host.load_deck(0, str(folder), "Directory deck", bpm_hint=174, sync_filter=False)
        original = [dict(entry) for entry in track.deck["tracks"]]
        self.assertEqual([entry["path"] for entry in original],
                         [str(folder / "a.wav"), str(folder / "b.WAV"), str(nested / "hidden.wav")])
        self.assertEqual([entry["bpm_hint"] for entry in original], [174, 174, 174])
        self.assertNotIn("bpm_hint", track.deck)
        self.assertFalse(track.deck["play"])
        selected = track.deck["track_id"]
        owner = (track.worker_pid, track.generation)
        engine.set_parameter(0, "phase_offset", 0.25)
        engine.set_parameter(0, "pitch", 2)
        engine.set_parameter(0, "play", True)
        engine.set_track_state(0, gain=0.375, muted=True)
        (folder / "c.wav").write_bytes(self.wav.read_bytes())
        updated = host.load_deck(0, str(folder), sync_filter=False)
        self.assertEqual([entry["path"] for entry in updated.deck["tracks"]],
                         [str(folder / name) for name in ("a.wav", "b.WAV", "c.wav", "nested.wav/hidden.wav")])
        self.assertTrue(all("bpm_hint" not in entry for entry in updated.deck["tracks"]))
        self.assertNotEqual(updated.deck["track_id"], selected)
        self.assertTrue({entry["id"] for entry in original}.isdisjoint(
            entry["id"] for entry in updated.deck["tracks"]))
        self.assertEqual((updated.worker_pid, updated.generation), owner)
        self.assertFalse(updated.deck["play"])
        self.assertEqual(updated.deck["position"], 0)
        self.assertEqual(updated.deck["phase_offset"], 0)
        self.assertEqual(updated.deck["pitch"], 0)
        self.assertEqual(updated.gain, 0.375)
        self.assertTrue(updated.muted)
        self.assertEqual(updated.name, "Directory deck")
        renamed = host.load_deck(0, str(folder / "a.wav"), "Renamed", bpm_hint=87.25,
                                 sync_filter=False)
        self.assertEqual(renamed.name, "Renamed")
        self.assertEqual([entry["path"] for entry in renamed.deck["tracks"]], [str(folder / "a.wav")])
        self.assertEqual(renamed.deck["tracks"][0]["bpm_hint"], 87.25)
        empty = self.root / "empty"
        empty.mkdir()
        (empty / "notes.txt").write_text("no supported files")
        with self.assertRaisesRegex(ValueError, "no supported deck audio"):
            host.load_deck(0, str(empty))

    def test_restore_prepares_saved_id_paused_without_rendering(self):
        worker, _ = self.worker(track_id="2", cue=0.25, pitch=-1.25)
        status = worker.track.deck
        self.assertEqual(status["track_id"], "2")
        self.assertAlmostEqual(status["position"], 0.25)
        self.assertAlmostEqual(status["cue"], 0.25)
        self.assertEqual(status["pitch"], -1.25)
        self.assertFalse(status["play"])
        self.assertEqual(status["nudge"], 0)
        reply = worker.request("sync_state")
        self.assertIsNone(reply["state"]["plugin"].native_state)

    def test_background_analysis_reaches_status_and_rpc_snapshots_without_rendering(self):
        worker, _ = self.worker(track_id="2", cue=0.25, pitch=-1.25)
        expected = {entry["id"]: 0.0 for entry in self.entries}
        status = self.await_status(
            worker, lambda state: state.get("song_bpms") == expected
            and state.get("analyzing_track_id") == "")
        self.assertEqual(status["track_id"], "2")
        self.assertEqual(status["position"], 0.25)
        self.assertEqual(status["pitch"], -1.25)
        self.assertEqual(status["bpm"], 0)
        self.assertFalse(status["play"])
        reply = worker.request("set_parameter", name="pitch", value=2)
        self.assertEqual(reply["deck"]["song_bpms"], expected)
        self.assertEqual(reply["deck"]["analyzing_track_id"], "")
        captured = worker.request("sync_state")["state"]["deck"]
        self.assertEqual(captured["song_bpms"], expected)
        self.assertEqual(captured["analyzing_track_id"], "")

    def test_newest_selection_and_missing_asset_keep_worker_and_mixer(self):
        worker, engine = self.worker()
        pid = worker.pid
        engine.set_track_state(0, gain=0.375, muted=True)
        worker.request("set_parameter", name="pitch", value=2)
        worker.request("set_parameter", name="index", value=2)
        worker.request("set_parameter", name="index", value=3)
        status = self.await_status(worker, lambda s: s["track_id"] == "3", engine)
        self.assertFalse(status["play"])
        self.assertEqual(status["pitch"], 0)
        worker.request("set_parameter", name="index", value=4)
        status = self.await_status(worker, lambda s: bool(s["error"]), engine)
        self.assertEqual(status["track_id"], "3")
        self.assertEqual(status["requested_track_id"], "missing")
        self.assertEqual(worker.pid, pid)
        self.assertEqual(worker.track.gain, 0.375)
        self.assertTrue(worker.track.muted)

    def test_active_selection_cancels_pending_and_pause_freezes_cursor(self):
        worker, engine = self.worker()
        worker.request("set_parameter", name="index", value=2)
        worker.request("set_parameter", name="index", value=1)
        status = self.await_status(worker, lambda s: not s["loading"], engine)
        self.assertEqual(status["track_id"], "1")
        worker.request("set_parameter", name="play", value=True)
        self.await_status(worker, lambda s: s["position"] > 0, engine)
        worker.request("set_parameter", name="play", value=False)
        before = worker.request("sync_state")["state"]["deck"]["position"]
        for _ in range(8):
            engine.render_block()
            worker.request("sync_state")
        after = worker.request("sync_state")["state"]["deck"]["position"]
        self.assertAlmostEqual(after, before)

    def test_large_catalog_stages_across_both_framed_hops(self):
        engine = self.remote()
        catalog = make_catalog("set", self.playlist_entries(1800), track_id="1800",
                               sync_filter=False)
        self.assertGreater(len(catalog.encode()), 65536)
        engine.request("load_deck", track_index=0, catalog=catalog)
        track = engine.tracks[0]
        self.assertEqual(track.deck["track_id"], "1800")
        self.assertIs(track.deck["sync_filter"], False)
        self.assertEqual(len(track.deck["tracks"]), 1801)
        self.assertFalse(track.deck["play"])
        engine.set_parameter(0, "play", True)
        engine.request("update_deck_catalog", track_index=0,
                       catalog=make_catalog("set", self.playlist_entries(1900), sync_filter=False))
        updated = engine.tracks[0]
        self.assertEqual((updated.worker_pid, updated.generation), (track.worker_pid, track.generation))
        self.assertEqual(updated.plugin.token, track.plugin.token)
        self.assertEqual(updated.deck["track_id"], "1800")
        self.assertTrue(updated.deck["play"])
        self.assertEqual(len(updated.deck["tracks"]), 1901)
        self.assertEqual(updated.deck["tracks"][0]["path"], str(self.wav))
        self.assertEqual(updated.plugin.parameters["index"].range, (1, 1901))
        # A caller retaining the old publication still sees the old catalog,
        # including its matching parameter metadata.
        self.assertEqual(len(track.deck["tracks"]), 1801)
        self.assertEqual(track.plugin.parameters["index"].range, (1, 1801))

    def test_performance_actions_publish_guarded_sync_and_loop_state_through_both_owners(self):
        rate = 16000
        audio = np.zeros(12 * rate)
        t = np.arange(round(rate * 0.025)) / rate
        pulse = 0.7 * np.exp(-t * 180) * np.cos(2 * np.pi * 800 * t)
        for beat in np.arange(0.137, 11.9, 0.5):
            start = round(beat * rate)
            audio[start:start + len(pulse)] += pulse
        with wave.open(str(self.wav), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(rate)
            stream.writeframes((audio * 32767).astype("<i2").tobytes())
        engine = self.remote()
        catalog = make_catalog("performance", [{"id": "pulse", "path": str(self.wav), "title": "Pulse"}])
        engine.request("load_deck", track_index=0, catalog=catalog)
        engine.set_deck_clock(0, 120, 0, time.monotonic())
        target = {"track": 1, "generation": engine.tracks[0].generation, "song_id": "pulse"}
        host = SimpleNamespace(engine=engine)

        def action(name, value):
            return deck_panel_request(host, json.dumps({**target, "action": name, "value": value}))["deck"]["performance"]

        self.assertTrue(action("sync", True)["sync"])
        self.assertFalse(action("sync", False)["sync"])
        self.assertEqual(action("loop_bars", "1")["loop_bars"], "1")
        self.assertEqual(action("loop", True)["loop_state"], "armed")
        self.assertIs(engine.deck_command(0, "loop", False, expected_song_id="different"), False)
        self.assertEqual(engine.tracks[0].deck["loop_state"], "armed")
        self.assertEqual(action("loop", False)["loop_state"], "off")

    def test_playlist_edits_preserve_transport_and_mixer_then_remove_active(self):
        worker, engine = self.worker(track_id="2", cue=0.25, pitch=-1.25)
        engine.set_track_state(0, gain=0.375, muted=True, solo=True)
        worker.request("set_parameter", name="play", value=True)
        worker.request("set_parameter", name="nudge", value=1)
        before = worker.request("sync_state")["state"]
        entries = before["deck"]["tracks"]
        worker.request("update_deck_catalog", catalog=make_catalog("set", entries[1:], sync_filter=False))
        track = worker.track
        for key in ("track_id", "cue", "position", "play", "pitch", "nudge"):
            self.assertEqual(track.deck[key], before["deck"][key])
        self.assertEqual(track.plugin.token, before["plugin"].token)
        self.assertEqual((track.gain, track.muted, track.solo), (0.375, True, True))
        self.assertEqual(track.plugin.values["index"], 1)
        worker.request("update_deck_catalog", catalog=make_catalog("set", entries[2:], sync_filter=False))
        self.assertEqual(track.deck["track_id"], "3")
        self.assertFalse(track.deck["play"])
        self.assertEqual(track.deck["position"], 0)
        self.assertEqual(track.deck["cue"], 0)

    def test_active_duration_refreshes_seek_metadata_without_sync_rpc(self):
        longer = self.root / "longer.wav"
        with wave.open(str(longer), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(48000)
            stream.writeframes(struct.pack("<h", 4096) * 120000)
        self.entries = [
            {"id": "short", "path": str(self.wav), "title": "Short"},
            {"id": "long", "path": str(longer), "title": "Long"}]
        worker, engine = self.worker()
        self.assertEqual(worker.track.plugin.parameters["seek"].range, (0, 1))
        worker.request("set_parameter", name="index", value=2)
        self.await_status(
            worker, lambda state: state["track_id"] == "long"
            and worker.track.plugin.parameters["seek"].range == (0, 2.5), engine)
        self.assertEqual(worker.track.deck["track_id"], "long")
        self.assertEqual(list(worker.track.plugin.parameters)[:3], ["index", "seek", "nudge"])
        worker.request("set_parameter", name="seek", value=2.5)
        worker.request("set_parameter", name="nudge", value=1)
        status = self.await_status(
            worker, lambda state: state["position"] == 2.5 and state["nudge"] == 1, engine)
        self.assertFalse(status["play"])
        self.assertEqual(worker.track.plugin.values["seek"], 2.5)

    def test_failed_initial_load_retains_previous_source_and_generation(self):
        engine = self.remote()
        engine.request("load_deck", track_index=0,
                       catalog=make_catalog("set", self.entries, sync_filter=False))
        previous = engine.tracks[0]
        with self.assertRaises((RuntimeError, ValueError, FileNotFoundError)):
            engine.request("load_deck", track_index=0,
                           catalog=make_catalog("set", self.entries, track_id="missing",
                                                sync_filter=False))
        self.assertEqual(engine.tracks[0].worker_pid, previous.worker_pid)
        self.assertEqual(engine.tracks[0].generation, previous.generation)
        engine.set_track_state(0, gain=0.5)
        self.assertEqual(engine.tracks[0].gain, 0.5)

    def test_cached_status_updates_while_stopped_and_unroute_preserves_unrelated_nudge(self):
        engine = self.remote()
        engine.request("load_deck", track_index=0,
                       catalog=make_catalog("set", self.entries, sync_filter=False))
        original = engine.tracks[0]
        engine.route(2, 0)
        engine.set_parameter(0, "play", True)
        engine.set_parameter(0, "nudge", 1)
        engine.unroute(2)
        with engine.state_lock:
            ready = engine._state_condition.wait_for(
                lambda: engine.tracks[0].deck["nudge"] == 1, timeout=5)
        self.assertTrue(ready)
        engine.set_parameter(0, "index", 4)
        with engine.state_lock:
            ready = engine._state_condition.wait_for(
                lambda: bool(engine.tracks[0].deck["error"]), timeout=5)
        self.assertTrue(ready)
        self.assertEqual(engine.tracks[0].deck["track_id"], "1")
        self.assertEqual(engine.tracks[0].worker_pid, original.worker_pid)
        self.assertEqual(engine.tracks[0].generation, original.generation)
        self.assertEqual(engine.tracks[0].deck["position"], 0)
        with patch.object(engine, "request", side_effect=AssertionError("unexpected RPC")):
            self.assertEqual(engine.tracks[0].deck["tracks"][0]["title"], "Track 1")

    @unittest.skipUnless(os.environ.get("DECK_TEST_EFFECT"), "set DECK_TEST_EFFECT to a native VST3 effect")
    def test_insert_native_state_survives_bank_selection(self):
        worker, engine = self.worker()
        worker.request("load_effect", path=os.environ["DECK_TEST_EFFECT"])
        before = worker.request("sync_state")["state"]["effects"][0]
        worker.request("set_parameter", name="index", value=2)
        self.await_status(worker, lambda s: s["track_id"] == "2", engine)
        entries = worker.track.deck["tracks"]
        worker.request("update_deck_catalog", catalog=make_catalog("set", entries[1:], sync_filter=False))
        after = worker.request("sync_state")["state"]["effects"][0]
        self.assertEqual(after.token, before.token)
        self.assertEqual(after.native_state, before.native_state)


class DeckCacheTests(unittest.TestCase):
    def test_sort_waits_for_analysis_and_transport_requests(self):
        plugin = SimpleNamespace(native=Mock())
        entries = [{"id": "playing"}, {"id": "waiting"}]
        track = InstrumentTrack("deck", "bank", plugin, source_type="deck",
                                deck={"tracks": entries})
        owner = PluginHost.__new__(PluginHost)
        owner.engine = SimpleNamespace(tracks=[track])
        for loading, bpm, message in ((True, 120, "deck request"), (False, None, "BPM analysis")):
            with self.subTest(loading=loading):
                plugin.native.deck_status.return_value = {
                    "loading": loading, "track_id": "playing", "index": 1,
                    "song_bpms": {"playing": 166, "waiting": bpm},
                }
                with self.assertRaisesRegex(ValueError, message):
                    owner.sort_deck(0)
                self.assertEqual(track.deck["tracks"], entries)
                plugin.native.reorder_deck.assert_not_called()

    def test_old_epoch_and_generation_status_cannot_mutate_new_source(self):
        engine = RemoteAudioEngine.__new__(RemoteAudioEngine)
        engine._state_condition = threading.Condition()
        engine._state_listeners = []
        engine._epoch = 4
        engine._received_update = 0
        record = dict(name="deck", path="bank", plugin=PluginSnapshot(1),
                      source_type="deck", generation=7,
                      deck={"track_id": "new", "position": 0, "sync_filter": True,
                            "song_bpms": {"new": None}, "analyzing_track_id": "new"})
        engine.tracks = hydrate_tracks([record] + [None] * (NUM_TRACKS - 1))
        track = engine.tracks[0]
        self.assertFalse(hasattr(track, "render_owner"))
        stale = {"track_id": "old", "song_bpms": {"old": 150.0},
                 "analyzing_track_id": "old", "sync_filter": False}
        engine._apply_updates(3, 1, [("deck", 0, 7, stale)])
        engine._apply_updates(4, 2, [("deck", 0, 6, stale)])
        self.assertEqual(track.deck["track_id"], "new")
        self.assertEqual(track.deck["song_bpms"], {"new": None})
        self.assertEqual(track.deck["analyzing_track_id"], "new")
        self.assertIs(track.deck["sync_filter"], True)
        bpms = {"new": 0.0, "pending": None, "known": 123.5}
        engine._apply_updates(4, 3, [("deck", 0, 7, {
            "position": 2, "pitch": -2, "song_bpms": bpms,
            "analyzing_track_id": "pending", "sync_filter": False})])
        self.assertEqual(track.deck["position"], 2)
        self.assertEqual(track.plugin.values["pitch"], -2)
        self.assertEqual(track.deck["song_bpms"], bpms)
        self.assertEqual(track.deck["analyzing_track_id"], "pending")
        self.assertIs(track.deck["sync_filter"], False)
        self.assertNotIn("song_bpms", track.plugin.values)
        engine._apply_updates(4, 4, [("deck", 0, 7, {
            "song_bpms": {"new": 120.0}, "analyzing_track_id": ""})])
        self.assertEqual(track.deck["song_bpms"], {"new": 120.0})
        self.assertEqual(track.deck["analyzing_track_id"], "")
