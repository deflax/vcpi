"""Exercise incomplete IPC frames without native plugins or audio hardware."""

import base64
import json
import multiprocessing as mp
import os
from multiprocessing.connection import wait as wait_connections
from multiprocessing.reduction import DupFd
import pickle
import signal
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.control import AudioEngine
from vcpi.audio.owner import _OwnerRuntime, _audio_owner
from vcpi.audio.protocol import AudioProcessError, SILENT_TRACK_PEAKS, owner_timeout
from vcpi.audio.track_client import TrackWorker
from vcpi.audio.track_owner import _execute, _track_owner
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.benchmark import snapshot_issues
from vcpi.host import VcpiCore
from vcpi.models import InstrumentTrack, NUM_TRACKS
from vcpi.state_transport import encode_native_message, validate_native_message


def _state():
    return dict(epoch=0, tracks=[None] * NUM_TRACKS, master_effects=[], master_gain=1.0,
                channel_map={}, backend_label="test", audio_output_name=None,
                audio_output_index=None, output_realtime={}, output_channels=0,
                render_workers=1, audio_devices=[], native_dependencies={})


def _partial_reply(connection, message):
    data = pickle.dumps(message)
    os.write(connection.fileno(), struct.pack("!i", len(data)) + data[:1])
    # Finite fallback: a regression consumes the late success rather than hanging the suite.
    time.sleep(1)
    os.write(connection.fileno(), data[1:])


def _slow_start(rate, frames, health, control, inputs, updates, cancelled, output):
    _partial_reply(control, {"ok": True, "state": _state()})


def _slow_reply(rate, frames, health, control, inputs, updates, cancelled, output):
    control.send({"ok": True, "state": _state()})
    control.recv()
    _partial_reply(control, {"ok": True, "result": 0.25})


def _partial_status(rate, frames, index, operation, arguments, path, control, lifeline, output, status):
    control.recv()  # initial deck catalog
    os.write(status.fileno(), struct.pack("!i", 4096) + b"x")
    control.send({"ok": True, "state": dict(name="deck", path="", plugin=None, source_type="deck")})
    while control.poll(3):
        operation = control.recv()["operation"]
        control.send({"ok": True, "result": operation})
        if operation == "shutdown":
            break


def _variable_plugin(path, *args):
    plugin = SimpleNamespace(name=path, native=object(), parameters={})

    def restore(state):
        plugin.descriptive_name = "x" * 100000 if state == b"grown" else state.decode()
        plugin.get_state = lambda: state

    plugin.load_saved_state = restore
    restore(b"original")
    return plugin


def _variable_track_owner(*args):
    with patch("vcpi.audio.control.require_native"), \
         patch("vcpi.audio.backend.require_native"), \
         patch("vcpi.audio.plugin_host.PluginHost._resolve_cardinal_path", return_value="variable"), \
         patch("vcpi.audio.plugin_host.NativePlugin", side_effect=_variable_plugin):
        _track_owner(*args)


def _device_owner(rate, frames, health, control, inputs, updates, cancelled, output, block=None):
    """Run the real dispatcher and host with only driver and plugin boundaries replaced."""
    stats = {"running": False, "realtime": {}}

    def blocked(*args):
        control.send(block)
        threading.Event().wait(30)

    def start(device, master, cue):
        if device == "once" and stats.get("opened"):
            raise RuntimeError("device unavailable")
        stats.update(opened=True, running=True, output_channels=2, device=device)

    def stop():
        if stats["running"] and stats["device"] == "lost":
            raise OSError("callback ownership unproven")
        was_running = stats["running"]
        stats.update(running=False, output_channels=0)
        if was_running and stats["device"] == "abort":
            raise RuntimeError("abort and close succeeded")

    def effect(path, *args):
        if path == "variable":
            return _variable_plugin(path)
        if path == "padding":
            return SimpleNamespace(name=path, native=object(), descriptive_name="y" * 40000,
                                   parameters={}, get_state=lambda: b"padding")
        return SimpleNamespace(name=path, native=object(), amount=0.25,
                               descriptive_name="x" * 140000 if path == "huge" else path,
                               parameters={"amount": ParameterSnapshot()},
                               get_state=lambda: b"x" * (8192 if path == "large" else 1))

    with patch("vcpi.audio.control.require_native") as backend, \
         patch("vcpi.audio.backend.require_native") as tracks, \
         patch("vcpi.audio.track_client._track_owner", _variable_track_owner), \
         patch("vcpi.audio.backend.discover_devices", return_value=[]) as discover, \
         patch("vcpi.audio.plugin_host.NativePlugin", side_effect=effect), \
         patch("vcpi.state_transport.NATIVE_MESSAGE_LIMIT", 4096), \
         patch("vcpi.audio.owner.STATE_LIMIT", 128 * 1024), \
         patch("vcpi.audio.owner.INPUT_BARRIER_TIMEOUT", 0.1):
        backend.return_value.OwnershipError = OSError
        tracks.return_value.Transport.return_value.stats.return_value = dict(
            progress=0, misses=0, realtime={}, sequence=0, submitted=0, midi_consumed=0, midi_sent=0)
        device = backend.return_value.Engine.return_value
        device.stats.return_value = stats
        device.start.side_effect = start
        device.stop.side_effect = stop
        device.track_peaks.return_value = SILENT_TRACK_PEAKS
        device.route_peaks.return_value = (SILENT_TRACK_PEAKS, SILENT_TRACK_PEAKS)
        device.master_peak.return_value = 0.0
        if block == "startup":
            discover.side_effect = blocked
        elif block == "shutdown":
            device.shutdown.side_effect = blocked
        _audio_owner(rate, frames, health, control, inputs, updates, cancelled, output)


def _own_blocked_output(connection, stage):
    context = mp.get_context("spawn")
    control, child_control = context.Pipe()
    inputs, writer = context.Pipe(False)
    reader, updates = context.Pipe(False)
    process = context.Process(target=_device_owner,
                              args=(44100, 64, (None, context.RawArray("Q", 2)), child_control, inputs, updates,
                                    SimpleNamespace(value=False), None, stage))
    process.start()
    child_control.close()
    try:
        connection.send((process.pid, DupFd(process.sentinel)))
        if stage == "shutdown":
            control.recv()  # ready
            control.send({"operation": "shutdown", "arguments": {}, "after": 0})
        connection.send(control.recv())  # entered the blocked driver call
        connection.recv()
    finally:
        process.kill()
        process.join(2)
        for pipe in (control, inputs, writer, reader, updates, connection):
            pipe.close()


class OwnerLifetimeTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "requires POSIX descriptor transfer")
    def test_parent_death_stops_blocked_startup_and_teardown(self):
        context = mp.get_context("spawn")
        for stage in ("startup", "shutdown"):
            with self.subTest(stage=stage):
                connection, child = context.Pipe()
                parent = context.Process(target=_own_blocked_output, args=(child, stage))
                parent.start()
                child.close()
                sentinel = None
                try:
                    self.assertTrue(connection.poll(10))
                    pid, handle = connection.recv()
                    sentinel = handle.detach()
                    self.assertTrue(connection.poll(10))
                    self.assertEqual(connection.recv(), stage)
                    parent.kill()
                    parent.join(2)
                    self.assertTrue(wait_connections([sentinel], timeout=3),
                                    "blocked audio owner survived its control process")
                finally:
                    if sentinel is not None:
                        if not wait_connections([sentinel], timeout=0):
                            os.kill(pid, signal.SIGKILL)
                        os.close(sentinel)
                    if parent.is_alive():
                        parent.kill()
                        parent.join(2)
                    connection.close()


class WatchdogTests(unittest.TestCase):
    def test_native_progress_survives_frozen_dispatcher_health_then_stall_is_terminal(self):
        engine = RemoteAudioEngine.__new__(RemoteAudioEngine)
        engine._health = [1.0] + [0.0] * 8
        engine._signals = mp.RawArray("Q", 2)
        engine._closing = False
        failures = []
        engine._fail = lambda message, **kwargs: failures.append((message, engine._signals[0]))
        engine._process = SimpleNamespace(sentinel=1, join=lambda: None, exitcode=1)
        ticks = iter([1, 2, 3, 4, 4, 4])

        def wait(*args, **kwargs):
            if failures:
                return True
            engine._signals[0] = next(ticks)
            return False

        with patch("vcpi.audio.client.wait_connections", wait), \
             patch("vcpi.audio.client.time") as clock:
            clock.monotonic.side_effect = range(7)
            engine._watch_owner()
        self.assertIn("callback stopped", failures[0][0])
        self.assertEqual(failures[0][1], 4)


class OwnerRuntimeTests(unittest.TestCase):
    def setUp(self):
        with patch("vcpi.audio.control.require_native") as backend:
            self.device = backend.return_value.Engine.return_value
            self.device.stats.return_value = {"running": True, "realtime": {}}
            engine = AudioEngine()
        self.addCleanup(engine.shutdown)
        inputs, self.sender = mp.Pipe(duplex=False)
        self.receiver, updates = mp.Pipe(duplex=False)
        for connection in (inputs, self.sender, self.receiver, updates):
            self.addCleanup(connection.close)
        owner = SimpleNamespace(engine=engine, audio_output_name=None)
        with patch("vcpi.audio.backend.discover_devices", return_value=[]):
            self.runtime = _OwnerRuntime(owner, None, inputs, updates, SimpleNamespace(value=0))

    def test_worker_wait_coalesces_clocks_without_stranding_note_offs(self):
        runtime = self.runtime
        runtime.engine.tracks[0] = InstrumentTrack(
            "deck", "", PluginSnapshot(1), source_type="deck",
            render_owner=SimpleNamespace(failure=None))
        events = []
        for beat in range(20):
            events.append(("deck_clock", (120, beat, beat)))
        events.append(("deck", ("play_toggle", (0, None), None, None)))
        for beat in range(20, 40):
            events.append(("deck_clock", (120, beat, beat)))
        message = runtime.mido.Message("note_off", note=60)
        events.append(("midi", message.dict()))
        with patch("vcpi.audio.owner.INPUT_CAPACITY", 8), \
             patch.object(runtime.engine, "enqueue_midi") as midi, \
             patch.object(runtime, "track_request") as dispatch:
            for sequence, (kind, payload) in enumerate(events, 1):
                self.sender.send((sequence, kind, 0, 0, payload))
                runtime._service_inputs()
            midi.assert_called_once_with(0, message, generation=0)
            runtime.await_inputs(len(events))
        self.assertEqual([(call.args[1], call.kwargs.get("beat")) for call in dispatch.call_args_list],
                         [("set_deck_clock", 19), ("deck_command", None), ("set_deck_clock", 39)])

    def test_long_callback_period_bounds_cue_bursts_before_rpc_deadline(self):
        runtime = self.runtime
        period = 8.192
        runtime.engine.block_period_ms = period * 1000
        for sequence in range(1, 9):
            self.sender.send((sequence, "cue", None, None, (1, 0.1, 0)))
        with patch("vcpi.audio.owner.time") as clock:
            clock.monotonic.return_value = 0.0

            def wait_for_callback(*args):
                clock.monotonic.return_value += period

            self.device.set_cue.side_effect = wait_for_callback
            with self.assertRaisesRegex(RuntimeError, "ordering barrier timed out"):
                runtime.await_inputs(8)
            self.assertLess(clock.monotonic(), owner_timeout("diagnose", period * 1000))
            self.assertLess(runtime.received_input, 8)
            self.assertGreater(owner_timeout("shutdown", period * 1000), NUM_TRACKS * period)

    def test_native_parameter_readback_does_not_publish_adapter_metadata(self):
        from vcpi.audio.plugin_host import NativePlugin

        with patch("vcpi.audio.plugin_host.require_native") as backend:
            native = backend.return_value.Plugin.return_value
            native.metadata.return_value = {"name": "Instrument"}
            native.parameters.return_value = {"name": {}}
            values = {}
            native.set_parameter.side_effect = lambda key, value: values.update({key: round(value, 1)})
            native.get_parameter.side_effect = values.__getitem__
            native.parameter.side_effect = lambda key: dict(raw_value=values[key], string_value="40%")
            plugin = NativePlugin(__file__, 44100, 512, "effect")
        engine = self.runtime.engine
        engine.master_effects = [plugin]
        self.assertEqual(engine.set_parameter(None, "name", 0.41, fx_index=0), 0.4)
        self.runtime.send_updates()
        self.assertEqual(self.receiver.recv()[3], [("parameter", None, 0, "name", 0.4, 0.4, "40%")])
        self.assertEqual(plugin.name, "Instrument")

    def _checkpoint_track(self, stats):
        track = InstrumentTrack("instrument", "", PluginSnapshot(1), source_type="vcv")
        captures = []

        def capture(operation, *, wait_hook, state_limit):
            captures.append(stats["midi_consumed"])
            return {}

        track.render_owner = SimpleNamespace(
            track=track, request=capture, transport=SimpleNamespace(stats=lambda: stats))
        self.runtime.engine.tracks[0] = track
        return captures

    def test_checkpoint_waits_for_rendered_midi_prefix_not_newer_input(self):
        stats = dict(midi_sent=1, midi_consumed=0xffffffff, failure="")
        captures = self._checkpoint_track(stats)
        consumed = iter((0, 2))

        def render():
            stats.update(midi_consumed=next(consumed), midi_sent=3)

        with patch.object(self.runtime, "service_wait", render):
            self.runtime.execute("sync_state", {})
        self.assertEqual(captures, [2])

    def test_midi_capture_timeout_does_not_stop_audio_or_poison_next_checkpoint(self):
        stats = dict(midi_sent=2049, midi_consumed=2048, failure="")
        captures = self._checkpoint_track(stats)
        with patch("vcpi.audio.owner.time") as clock:
            clock.monotonic.side_effect = (0, 10)
            with self.assertRaisesRegex(RuntimeError, "MIDI state capture barrier timed out"):
                self.runtime.execute("sync_state", {})
        self.assertEqual(captures, [])
        self.device.stop.assert_not_called()
        stats["midi_consumed"] = 2049
        self.runtime.execute("sync_state", {})
        self.assertEqual(captures, [2049])

    def test_stopped_checkpoint_preserves_undelivered_midi(self):
        engine = self.runtime.engine
        self.device.stats.return_value["running"] = False
        engine.refresh_health()
        stats = dict(midi_sent=1, midi_consumed=0, failure="")
        captures = self._checkpoint_track(stats)
        message = self.runtime.mido.Message("note_off")
        engine.enqueue_midi(0, message)
        self.runtime.execute("sync_state", {})
        self.assertEqual(list(engine._midi_queue), [(0, message)])
        self.assertEqual(captures, [0])

    def test_checkpoint_stops_inside_the_track_that_exhausts_the_budget(self):
        runtime = self.runtime
        self.device.stats.return_value["running"] = False
        runtime.engine.refresh_health()
        captured = []

        def plugin(name):
            def read():
                captured.append(name)
                return b"1234"

            return SimpleNamespace(get_state=read)

        def worker(index):
            native = InstrumentTrack("instrument", "", plugin(f"source {index}"), source_type="vcv",
                                     effects=[plugin(f"insert {index}"), plugin(f"last {index}")])
            owner = SimpleNamespace(engine=SimpleNamespace(tracks={index: native}, _applied_updates=[]))
            track = InstrumentTrack("instrument", "", PluginSnapshot(index), source_type="vcv")

            def request(operation, *, wait_hook, **arguments):
                reply = _execute(owner, index, operation, arguments)
                track.plugin = reply["state"]["plugin"]
                track.effects = reply["state"]["effects"]
                return reply

            track.render_owner = SimpleNamespace(track=track, request=request)
            return track

        runtime.engine.tracks[:3] = [worker(i) for i in range(3)]
        runtime.engine.master_effects = [plugin("master")]
        with patch("vcpi.state_transport.NATIVE_MESSAGE_LIMIT", 18):
            with self.assertRaisesRegex(ValueError, "native state message exceeds"):
                runtime.execute("sync_state", {})
        self.assertEqual(captured, ["source 0", "insert 0", "last 0", "source 1", "insert 1"])
        first = runtime.engine.tracks[0]
        for snapshot in (first.plugin, *first.effects):
            self.assertIsNone(snapshot.native_state)

    def test_native_validation_counts_chunks_and_metadata_before_encoding(self):
        chunk = b"x" * 2048
        message = {"state": {"plugin": PluginSnapshot(1, native_state=chunk),
                             "effects": [PluginSnapshot(2, native_state=chunk)]}}
        # Pickle memoizes equal references; both chunks still cost memory on save.
        with patch("vcpi.state_transport.NATIVE_MESSAGE_LIMIT", 4100):
            with self.assertRaisesRegex(ValueError, "native state message exceeds"):
                validate_native_message(message, 4096)

    def test_native_framing_must_fit_the_last_bytes_of_the_budget(self):
        message = {"operation": "load_plugin_state", "arguments": {"state": b"x" * 70000}}
        data = encode_native_message(message, 4096)
        self.assertEqual(pickle.loads(data), message)
        with patch("vcpi.state_transport.NATIVE_MESSAGE_LIMIT", len(data) - 1):
            with self.assertRaisesRegex(ValueError, "native state message exceeds"):
                encode_native_message(message, 4096)

    def test_checkpoint_chunks_do_not_stay_in_owner_caches(self):
        runtime = self.runtime
        self.device.stats.return_value["running"] = False
        runtime.engine.refresh_health()
        runtime.engine.master_effects = [SimpleNamespace(get_state=lambda: b"master")]
        track = InstrumentTrack("instrument", "", PluginSnapshot(1), source_type="vcv",
                                effects=[PluginSnapshot(2)])

        def capture(operation, *, wait_hook, state_limit):
            track.plugin.native_state = b"instrument"
            track.effects[0].native_state = b"insert"
            return {}

        track.render_owner = SimpleNamespace(track=track, request=capture)
        runtime.engine.tracks[0] = track
        state = pickle.loads(runtime.execute("sync_state", {}))["state"]
        self.assertEqual(state["tracks"][0]["plugin"].native_state, b"instrument")
        self.assertEqual(state["tracks"][0]["effects"][0].native_state, b"insert")
        self.assertEqual(state["master_effects"][0].native_state, b"master")
        for plugin in (track.plugin, track.effects[0], runtime.master_snapshots[0]):
            self.assertIsNone(plugin.native_state)
        with patch("vcpi.state_transport.NATIVE_MESSAGE_LIMIT", 1):
            with self.assertRaisesRegex(ValueError, "native state message exceeds"):
                runtime.execute("sync_state", {})
        for plugin in (track.plugin, track.effects[0], runtime.master_snapshots[0]):
            self.assertIsNone(plugin.native_state)
        later = Mock(return_value=b"later")
        runtime.engine.master_effects.append(SimpleNamespace(get_state=later))
        with patch("vcpi.state_transport.NATIVE_MESSAGE_LIMIT", 20):
            with self.assertRaisesRegex(ValueError, "native state message exceeds"):
                runtime.execute("sync_state", {})
        later.assert_not_called()

    def test_deck_recovery_preserves_mixer_at_native_attachment(self):
        runtime = self.runtime
        previous = InstrumentTrack("failed", "", PluginSnapshot(1), source_type="deck",
                                   gain=0.25, trim_db=6, muted=True, solo=True, enabled=False,
                                   eq_low=1, eq_mid=-2, eq_high=3, delay_ms=-8.5)
        previous.render_owner = SimpleNamespace(shutdown=lambda: None)
        runtime.engine.tracks[0] = previous
        staged = SimpleNamespace(
            pid=123, result=None, transport=SimpleNamespace(stats=lambda: {"realtime": {}}),
            track=InstrumentTrack("recovered", "", PluginSnapshot(2), source_type="deck"))
        with patch("vcpi.audio.track_client.TrackWorker", return_value=staged):
            reply = pickle.loads(runtime.execute("load_deck", {"track_index": 0, "preserve_mixer": True}))
        slot, transport, gain, mute, solo, eq, enabled, delay = self.device.attach.call_args.args
        self.assertAlmostEqual(gain, 0.25 * 10 ** 0.3)
        self.assertEqual((slot, transport, mute, solo, eq, enabled),
                         (0, staged.transport, True, True, (1, -2, 3), False))
        self.assertEqual(delay, -8.5)
        record = reply["state"]["tracks"][0]
        self.assertEqual((record["gain"], record["solo"], record["muted"]), (0.25, True, True))
        self.assertEqual(record["delay_ms"], -8.5)

    def test_benchmark_rejects_successful_in_place_playlist_replacement(self):
        runtime = self.runtime
        entry = {"id": "song", "title": "Song", "path": "/song.wav"}
        track = InstrumentTrack("Deck", "", PluginSnapshot(1), source_type="deck",
                                deck={"tracks": [entry], "bank_id": "old", "bank_path": "old"})
        track.render_owner = SimpleNamespace(transport=SimpleNamespace(stats=dict),
                                             transport_path="", pid=1, failure=None)
        runtime.engine.tracks[0] = track
        before = runtime.benchmark()
        arguments = dict(track_index=0, catalog=json.dumps(
            {"id": "new", "bank_path": "new", "tracks": [entry]}))

        def replace_catalog(*args, **kwargs):
            track.deck.update(bank_id="new", bank_path="new")
            return {"result": 1}

        request = Mock(side_effect=ValueError("not ready"))
        track.render_owner.request = request
        with self.assertRaisesRegex(ValueError, "not ready"):
            runtime.execute("update_deck_catalog", arguments)
        self.assertEqual(runtime.benchmark()["config"], before["config"])
        request.side_effect = replace_catalog
        runtime.execute("update_deck_catalog", arguments)
        after = runtime.benchmark()
        self.assertEqual(before["tracks"], after["tracks"])
        self.assertIn("audio configuration/lifecycle changed", snapshot_issues(before, after))

    def test_oversized_aggregate_rejects_only_the_staged_worker(self):
        runtime = self.runtime
        retired = []

        def worker(pid, title, count=1):
            entries = [{"id": str(i), "title": f"{title}{i}", "path": f"/{i}.wav"}
                       for i in range(count)]
            track = InstrumentTrack(name=str(pid), path="", source_type="deck",
                                    plugin=PluginSnapshot(pid), deck={"tracks": entries})
            return SimpleNamespace(pid=pid, track=track, result=None, failure=None,
                                   transport=SimpleNamespace(stats=lambda: {"realtime": {}}),
                                   transport_path="", shutdown=lambda: retired.append(pid))

        first = worker(1, "a" * 800, 6)
        old = worker(2, "old")
        oversized = worker(3, "b" * 800, 6)
        replacement = worker(4, "replacement")
        with patch("vcpi.audio.track_client.TrackWorker",
                   side_effect=[first, old, oversized, replacement]), \
             patch("vcpi.audio.owner.STATE_LIMIT", 8192):
            runtime.execute("load_deck", {"track_index": 0})
            runtime.execute("load_deck", {"track_index": 1})
            epoch = runtime.epoch
            with self.assertRaisesRegex(ValueError, "combined audio state exceeds"):
                runtime.execute("load_deck", {"track_index": 1})
            self.assertEqual(retired, [3])
            self.assertEqual(runtime.epoch, epoch)
            self.assertIs(runtime.engine.tracks[1], old.track)
            self.assertEqual([t["worker_pid"] for t in runtime.diagnose()["tracks"]], [1, 2])
            self.assertTrue(runtime.engine.running)
            reply = pickle.loads(runtime.execute("load_deck", {"track_index": 1}))
            self.assertEqual(retired, [3, 2])
            self.assertEqual(reply["state"]["epoch"], epoch + 1)
            self.assertEqual(reply["state"]["tracks"][1]["generation"], old.track.generation + 1)
            self.assertEqual(reply["state"]["tracks"][1]["worker_pid"], 4)

    def test_benchmark_detects_applied_round_trips_not_coalesced_mixer_inputs(self):
        runtime = self.runtime
        worker = SimpleNamespace(transport=SimpleNamespace(stats=dict), transport_path="",
                                 pid=1, failure=None)
        runtime.engine.tracks[0] = InstrumentTrack(
            name="test", path="", plugin=None, source_type="vcv", render_owner=worker)
        before = runtime.benchmark()
        for sequence, muted in enumerate((True, False), 1):
            self.sender.send((sequence, "track", 0, 0, {"muted": muted}))
        runtime.await_inputs(2)
        self.assertEqual(runtime.benchmark()["config"], before["config"])

        for sequence, muted in enumerate((True, False), 3):
            self.sender.send((sequence, "track", 0, 0, {"muted": muted}))
            runtime.await_inputs(sequence)
        after = runtime.benchmark()
        self.assertEqual(before["tracks"], after["tracks"])
        self.assertIn("audio configuration/lifecycle changed", snapshot_issues(before, after))

        runtime.execute("set_master_gain", {"value": 0.5})
        runtime.execute("set_master_gain", {"value": 1.0})
        self.assertIn("audio configuration/lifecycle changed", snapshot_issues(after, runtime.benchmark()))

    def test_running_diagnostics_include_final_input_batch_and_acknowledgment(self):
        runtime = self.runtime
        worker = SimpleNamespace(transport=SimpleNamespace(stats=dict), transport_path="",
                                 pid=1, failure=None)
        runtime.engine.tracks[0] = InstrumentTrack(
            name="test", path="", plugin=None, source_type="vcv", render_owner=worker)
        for n, operation in enumerate(("diagnose", "benchmark"), start=1):
            with self.subTest(operation=operation):
                self.sender.send((2 * n - 1, "master_gain", None, None, 0.25 * n))
                mixer = {"gain": 0.125 * n, "trim_db": n, "eq_low": -n, "eq_mid": 2*n, "eq_high": -3*n}
                self.sender.send((2 * n, "track", 0, 0, mixer))
                runtime.await_inputs(2 * n)
                reply = pickle.loads(runtime.execute(operation, {}))
                self.assertEqual(reply["result"]["output"]["master_gain"], 0.25 * n)
                for field, value in mixer.items():
                    self.assertEqual(reply["result"]["tracks"][0][field], value)
                self.assertTrue(self.receiver.poll())
                self.assertEqual(self.receiver.recv()[2], reply["update_serial"])


class OwnerDispatchTests(unittest.TestCase):
    def setUp(self):
        with patch("vcpi.audio.client._audio_owner", _device_owner):
            self.engine = RemoteAudioEngine()
        self.addCleanup(self.engine.shutdown)

    def test_invalid_track_inputs_are_rejected_before_timers_and_ipc(self):
        engine = self.engine
        last = NUM_TRACKS - 1
        engine.request("restore_patch", track_index=last, path="variable", source_type="vcv")
        generation = engine.tracks[last].generation
        host = VcpiCore.__new__(VcpiCore)
        host.engine = engine
        message = SimpleNamespace(dict=lambda: {"type": "note_on", "note": 60})
        with patch("vcpi.host.threading.Timer") as timer:
            for index in (-1, NUM_TRACKS, True, 0.0, "0", None):
                with self.subTest(index=index):
                    with self.assertRaises(ValueError):
                        host.send_note(index, 60)
                    with self.assertRaises(ValueError):
                        engine.enqueue_midi(index, message, generation=generation)
                    with self.assertRaises(ValueError):
                        engine.enqueue_track_change(index, muted=True)
                    with self.assertRaises(ValueError):
                        engine.enqueue_deck_clock(index, 120, 0, 0, generation=generation)
                    with self.assertRaises(ValueError):
                        engine.enqueue_deck_command(index, "play_toggle")
                    with self.assertRaises(ValueError):
                        engine.enqueue_deck_selection(index, 1, "song", generation=generation)
                    with self.assertRaises(ValueError):
                        engine.enqueue_param_change(index, "pitch", 1)
            timer.assert_not_called()
        engine.request("load_effect", path="original")
        engine.enqueue_param_change(None, "amount", 0.75, fx_index=0)
        engine.enqueue_master_gain(0.5)
        engine.enqueue_track_change(last, muted=True)
        engine.sync_state()
        self.assertEqual(engine.master_effects[0].values["amount"], 0.75)
        self.assertEqual(engine.master_gain, 0.5)
        self.assertTrue(engine.tracks[last].muted)

    def test_abort_and_close_recover_without_replacing_owner(self):
        engine = self.engine
        engine.start("abort")
        pid = engine.owner_pid
        with self.assertRaisesRegex(RuntimeError, "abort and close succeeded"):
            engine.stop()
        self.assertFalse(engine.running)
        self.assertEqual(engine.output_channels, 0)
        engine.start()
        self.assertTrue(engine.running)
        self.assertEqual(engine.owner_pid, pid)

    def test_unproven_callback_ownership_remains_terminal(self):
        self.engine.start("lost")
        with self.assertRaises(AudioProcessError):
            self.engine.stop()
        self.assertIsNotNone(self.engine.failure)

    def test_oversized_master_insert_rejects_without_replacing_the_chain(self):
        engine = self.engine
        engine.request("load_effect", path="original")
        token = engine.master_effects[0].token
        engine.start()
        with self.assertRaisesRegex(ValueError, "combined audio state exceeds"):
            engine.request("load_effect", path="huge")
        self.assertTrue(engine.running)
        engine.request("load_effect", path="small")
        self.assertEqual([fx.name for fx in engine.master_effects], ["original", "small"])
        self.assertEqual(engine.master_effects[0].token, token)

    def test_oversized_restore_rolls_back_native_state_and_preserves_owner(self):
        engine = self.engine
        engine.request("restore_patch", track_index=0, path="variable", source_type="vcv")
        engine.request("load_effect", path="variable", track_index=0)
        engine.request("load_effect", path="variable")
        engine.request("load_effect", path="padding")
        engine.start()
        targets = [(0, None, engine.tracks[0].plugin), (0, 0, engine.tracks[0].effects[0]),
                   (None, 0, engine.master_effects[0])]
        for index, fx_index, plugin in targets:
            with self.subTest(index=index, fx_index=fx_index):
                epoch = engine._epoch
                with self.assertRaisesRegex(ValueError, "combined audio state exceeds"):
                    engine.load_plugin_state(index, b"grown", fx_index)
                self.assertEqual(engine._epoch, epoch)
                self.assertTrue(engine.running)
                self.assertEqual(engine._plugin(index, fx_index).descriptive_name, "original")

        engine.request("remove_effect", track_index=None, effect_index=1)
        chunks = engine.sync_state()
        for index, fx_index, plugin in targets:
            self.assertEqual(chunks[plugin.token], b"original")
            restored = engine.load_plugin_state(index, b"accepted", fx_index)
            self.assertEqual(restored.descriptive_name, "accepted")
            self.assertEqual(engine._plugin(index, fx_index).descriptive_name, "accepted")

    def test_checkpoint_bytes_are_not_published_or_retained_after_save_failure(self):
        engine = self.engine
        engine.request("load_effect", path="echo")
        published = []
        engine.add_state_listener(lambda _: published.append(engine.master_effects[0].native_state))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            with patch("vcpi.host.RemoteAudioEngine", return_value=engine), \
                 patch("vcpi.host.MidiPorts.start_monitor"):
                host = VcpiCore(session_path=str(path))
            self.addCleanup(host.shutdown, save=False)
            host.save_session()
            saved = json.loads(path.read_text())
            self.assertEqual(base64.b64decode(saved["master_effects"][0]["native_state"]), b"x")
            self.assertIsNone(engine.master_effects[0].native_state)
            with patch.object(host.sequencer, "snapshot", side_effect=ValueError("capture failed")):
                with self.assertRaisesRegex(ValueError, "capture failed"):
                    host.save_session()
            self.assertIsNone(engine.master_effects[0].native_state)
            self.assertEqual(published, [None, None])

    def test_rejected_native_capture_keeps_updates_and_later_snapshots_usable(self):
        engine = self.engine
        engine.request("load_effect", path="large")
        with self.assertRaisesRegex(ValueError, "native state message exceeds"):
            engine.sync_state()
        engine._rpc("set_master_gain", {"value": 0.375}, timeout=2)
        self.assertEqual(engine.master_gain, 0.375)
        engine.request("remove_effect", track_index=None, effect_index=0)
        engine.sync_state()
        self.assertEqual(engine.master_effects, [])

    def test_delayed_input_rejects_only_the_waiting_request(self):
        engine = self.engine
        gate = threading.Event()
        send = engine._input_writer.send_bytes

        def delayed(data):
            gate.wait(5)
            send(data)

        with patch.object(engine._input_writer, "send_bytes", delayed):
            try:
                engine.enqueue_master_gain(0.25)
                with self.assertRaisesRegex(RuntimeError, "ordering barrier timed out"):
                    engine._rpc("set_master_gain", {"value": 0.5}, timeout=2)
            finally:
                gate.set()
        self.assertEqual(engine.request("diagnose")["output"]["master_gain"], 0.25)
        self.assertEqual(engine.set_master_gain(0.75), 0.75)

    def test_reopen_failure_publishes_surviving_master_slot_before_error(self):
        engine = self.engine
        for path in ("first", "second"):
            engine.request("load_effect", path=path)
        survivor = engine.master_effects[1].token
        engine.start("once")
        with self.assertRaisesRegex(RuntimeError, "applied.*device unavailable"):
            engine.request("remove_effect", track_index=None, effect_index=0)
        self.assertFalse(engine.running)
        self.assertEqual([fx.token for fx in engine.master_effects], [survivor])
        engine.set_parameter(None, "amount", 0.75, fx_index=0)
        self.assertEqual(engine.master_effects[0].values["amount"], 0.75)

    def test_only_running_master_capture_invalidates_benchmark(self):
        engine = self.engine
        engine.start()
        for running, master in ((True, False), (True, True), (False, True)):
            with self.subTest(running=running, master=master):
                if not running:
                    engine.stop()
                elif master:
                    engine.request("load_effect", path="echo")
                before = engine.request("benchmark")
                engine.sync_state()
                after = engine.request("benchmark")
                self.assertEqual("audio configuration/lifecycle changed"
                                 in snapshot_issues(before, after), running and master)


@unittest.skipUnless(os.name == "posix", "injects a partial POSIX pipe frame")
class PartialFrameTests(unittest.TestCase):
    def test_partial_startup_reply_has_a_deadline(self):
        engine = RemoteAudioEngine.__new__(RemoteAudioEngine)
        with patch("vcpi.audio.client._audio_owner", _slow_start), \
             patch("vcpi.audio.client.OWNER_STARTUP_TIMEOUT", 0.2):
            with self.assertRaisesRegex(AudioProcessError, "startup.*timed out"):
                engine.__init__()
        self.assertFalse(any(t.is_alive() for t in engine._threads))

    def test_late_ordinary_reply_is_terminal_not_applied(self):
        with patch("vcpi.audio.client._audio_owner", _slow_reply):
            engine = RemoteAudioEngine()
        self.addCleanup(engine.shutdown)
        with self.assertRaisesRegex(AudioProcessError, "timed out"):
            engine._rpc("set_master_gain", {"value": 0.25}, timeout=0.1)
        with self.assertRaises(AudioProcessError):
            engine.set_master_gain(0.5)
        self.assertEqual(engine.master_gain, 1.0)
        engine.shutdown()
        self.assertFalse(any(t.is_alive() for t in engine._threads))

    def test_track_setup_failure_releases_transport_and_partial_pipes(self):
        context = mp.get_context("spawn")
        for failure in ("pipe", "output"):
            with self.subTest(failure=failure):
                opened = []

                def pipe(duplex):
                    if failure == "pipe" and len(opened) == 4:
                        raise OSError("no descriptors")
                    ends = mp.Pipe(duplex)
                    opened.extend(ends)
                    return ends

                with patch("vcpi.audio.backend.require_native") as backend, \
                     patch.object(context, "Pipe", side_effect=pipe), \
                     patch("vcpi.audio.protocol.output_destination", side_effect=OSError("no descriptors")):
                    with self.assertRaisesRegex(OSError, "no descriptors"):
                        TrackWorker(44100, 64, 0, "load_deck", {"catalog": "{}"})
                transport = backend.return_value.Transport
                self.assertFalse(Path(transport.call_args.args[0]).exists())
                transport.return_value.close.assert_called_once()
                self.assertTrue(all(connection.closed for connection in opened))

    def test_stall_timer_counts_only_outstanding_render_time(self):
        with patch("vcpi.audio.track_client._track_owner", _partial_status), \
             patch("vcpi.audio.backend.require_native"):
            worker = TrackWorker(44100, 64, 0, "load_deck", {"catalog": "{}"})
        self.addCleanup(worker.shutdown)
        stats = dict(sequence=1, submitted=0, progress=0, misses=0, realtime={})
        worker.transport.stats.return_value = stats
        with patch("vcpi.audio.track_client.time") as clock, \
             patch("vcpi.audio.track_client.RENDER_TIMEOUT", 2):
            clock.monotonic.return_value = time.monotonic() + 100
            self.assertIsNone(worker.poll_failure())
            stats.update(sequence=2, submitted=1, progress=1)
            clock.monotonic.return_value += 1
            self.assertIsNone(worker.poll_failure())
            clock.monotonic.return_value += 1.5
            self.assertIsNone(worker.poll_failure())
            clock.monotonic.return_value += 1
            self.assertEqual(worker.poll_failure(), "track rendering stalled")
        worker.transport.set_failure.assert_called_once_with(worker.failure)
        self.assertFalse(worker._process.is_alive())

    def test_broken_status_channel_silences_strip_before_reaping(self):
        with patch("vcpi.audio.track_client._track_owner", _partial_status), \
             patch("vcpi.audio.backend.require_native"):
            worker = TrackWorker(44100, 64, 0, "load_deck", {"catalog": "{}"})
        self.addCleanup(worker.shutdown)
        worker.transport.set_failure.side_effect = lambda error: self.assertTrue(worker._process.is_alive())
        worker._latest_status.append(EOFError("lost deck status"))
        self.assertIsNone(worker.poll_deck_status())
        worker.transport.set_failure.assert_called_once_with(worker.failure)
        self.assertFalse(worker._process.is_alive())

    def test_partial_deck_status_never_blocks_control_or_shutdown(self):
        with patch("vcpi.audio.track_client._track_owner", _partial_status), \
             patch("vcpi.audio.backend.require_native"):
            worker = TrackWorker(44100, 64, 0, "load_deck", {"catalog": "{}"})
        self.addCleanup(worker.shutdown)
        self.assertIsNone(worker.poll_deck_status())
        self.assertEqual(worker.request("set_deck_clock")["result"], "set_deck_clock")
        worker.shutdown()
        self.assertFalse(worker._status_thread.is_alive())
        self.assertFalse(worker._io_thread.is_alive())
        self.assertTrue(worker._status.closed)
        self.assertNotIn(worker.pid, [p.pid for p in mp.active_children()])


class EpochUpdateTests(unittest.TestCase):
    def test_future_batch_waits_for_snapshot_without_losing_order_or_acknowledging_early(self):
        engine = RemoteAudioEngine.__new__(RemoteAudioEngine)
        engine._state_condition = threading.Condition()
        engine._state_listeners = []
        engine.tracks = [None] * NUM_TRACKS
        engine._failure = None
        engine._closed = False
        engine._received_update = 0
        engine._apply_state(_state())
        jumps = []
        engine.on_deck_jump = lambda index, generation, beats: jumps.append((beats, engine.master_gain))
        arrived = threading.Event()

        def deliver():
            with engine.state_lock:
                arrived.set()
                engine._apply_updates(1, 1, [("master_gain", 0.25), ("deck_jump", 0, 1, 4)])
            engine._apply_updates(1, 2, [("master_gain", 0.75), ("deck_jump", 0, 1, 8)])
            engine._apply_updates(0, 3, [("master_gain", 0.5), ("deck_jump", 0, 0, -4),
                                         ("deck_jump", 0, 1, -8)])

        reader = threading.Thread(target=deliver)
        reader.start()
        try:
            self.assertTrue(arrived.wait(1))
            with engine.state_lock:
                self.assertEqual(engine._received_update, 0)
                self.assertEqual(engine.master_gain, 1.0)
            state = {**_state(), "epoch": 1}
            state["tracks"][0] = dict(name="Deck", path="", plugin=PluginSnapshot(1),
                                      source_type="deck", generation=1)
            engine._apply_state(state)
            reader.join(1)
            self.assertFalse(reader.is_alive())
            self.assertEqual(engine._received_update, 3)
            self.assertEqual(jumps, [(4, 0.25), (8, 0.75), (-8, 0.75)])
            self.assertEqual(engine.master_gain, 0.75)
        finally:
            with engine.state_lock:
                engine._closed = True
                engine._state_condition.notify_all()
            reader.join(1)
