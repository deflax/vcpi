"""Queued controller edits across insert-chain changes, without native audio."""

from dataclasses import replace
import math
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.control import AudioEngine
from vcpi.audio.owner import _OwnerRuntime
from vcpi.audio.protocol import HEALTH_SIZE, INPUT_BARRIER_TIMEOUT, SILENT_TRACK_PEAKS, UPDATE_LIMIT
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot, TrackSnapshot, capture_plugin
from vcpi.controllers.akai_midimix import MidiMixController, MUTE_NOTES
from vcpi.controllers.beatstep_pro import BeatStepProController
from vcpi.deps import HAS_MIDO
from vcpi.models import InstrumentTrack, ScreenPages, TrackFocus
from vcpi.link import LinkSync
from vcpi.state_transport import receive_frame
from vcpi.timeline import MusicalTimeline


class QueueConnection:
    def __init__(self, messages=None):
        self.messages = messages if messages is not None else queue.Queue()

    def poll(self, timeout=0):
        return not self.messages.empty()

    def recv_bytes(self, limit):
        return self.messages.get_nowait()

    def send_bytes(self, data):
        self.messages.put_nowait(data)


class InsertWorker:
    """In-process worker boundary using the real parameter control dispatcher."""

    def __init__(self, engine, effects):
        self.engine = engine
        self.engine.tracks[0] = InstrumentTrack(
            "Deck", "", PluginSnapshot(1), effects=effects, source_type="deck", generation=7)
        self.failure = None
        self.accept_during_edit = True
        self.refresh()

    def refresh(self):
        self.track = replace(self.engine.tracks[0], effects=[
            capture_plugin(effect, {"amount": effect.amount}, {})
            for effect in self.engine.tracks[0].effects])

    def request(self, operation, *, wait_hook, **arguments):
        if operation in {"remove_effect", "load_effect"}:
            if self.accept_during_edit:
                wait_hook()
            if operation == "remove_effect":
                del self.engine.tracks[0].effects[arguments["fx_index"]]
            else:
                self.engine.tracks[0].effects.append(arguments["effect"])
            result = None
        elif operation == "set_parameter":
            result = self.engine.set_parameter(0, **arguments)
        else:
            raise AssertionError(operation)
        self.refresh()
        updates = list(self.engine._applied_updates)
        self.engine._applied_updates.clear()
        return {"result": result, "updates": updates}


@unittest.skipUnless(HAS_MIDO, "mido required for controller MIDI parsing")
class EffectControlLifecycleTests(unittest.TestCase):
    def setUp(self):
        # Only native construction/device discovery and wall time are isolated;
        # controller mapping, wire encoding, owner dispatch and parameter writes
        # all execute their production implementations.
        with patch("vcpi.audio.control.require_native", return_value=SimpleNamespace()):
            self.output = AudioEngine(track_mode=True)
            worker_engine = AudioEngine(track_mode=True)
        self.first = self.effect(0.25)
        self.second = self.effect(0.5)
        self.worker = InsertWorker(worker_engine, [self.first, self.second])
        self.output.tracks[0] = replace(self.worker.track, render_owner=self.worker)
        self.client = RemoteAudioEngine.__new__(RemoteAudioEngine)
        self.client._closed = self.client._closing = False
        self.client._failure = None
        self.client._process = SimpleNamespace(exitcode=None)
        self.client._input_lock = threading.Lock()
        self.client._events = queue.Queue(maxsize=64)
        self.client._last_input = 0
        self.client._state_condition = threading.Condition()
        self.client._state_listeners = []
        self.client.tracks = [None] * 8
        self.refresh_client()
        self.controller = BeatStepProController(
            self.client, MusicalTimeline(LinkSync()), TrackFocus(), ScreenPages())
        self.addCleanup(self.controller.close)
        clock = patch("vcpi.audio.owner.time.monotonic", return_value=10.0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        with patch("vcpi.audio.backend.discover_devices", return_value=[]):
            self.runtime = _OwnerRuntime(
                SimpleNamespace(engine=self.output), None,
                QueueConnection(self.client._events), QueueConnection(),
                SimpleNamespace(value=False))
        self.runtime.generations[0] = 7
        self.client._epoch = self.runtime.epoch
        self.runtime._last_track_health = 10.0

    @staticmethod
    def effect(amount):
        return SimpleNamespace(amount=amount, parameters={
            "amount": ParameterSnapshot(range=(0.0, 1.0))})

    def rotary(self, ordinal, value):
        self.controller.on_midi(([
            0xBF, self.controller.profile.rotary_ccs[ordinal], value], 0.0))

    def apply_inputs(self):
        while self.runtime.inputs.poll():
            self.runtime.receive_input()
        self.runtime.apply_track_parameters()

    def refresh_client(self):
        track = self.output.tracks[0]
        self.client.tracks[0] = TrackSnapshot(
            track.name, track.path, track.plugin, effects=track.effects,
            source_type=track.source_type, generation=track.generation)

    def deliver_updates(self):
        while self.runtime.updates.poll():
            _, epoch, serial, updates = receive_frame(self.runtime.updates, UPDATE_LIMIT, native_state=True)
            self.client._apply_updates(epoch, serial, updates)

    def test_rejected_detent_survives_a_newer_snapshot_of_the_same_track(self):
        self.controller.profile = replace(self.controller.profile, rotary_modes=("offset",) * 16)
        self.rotary(8, 65)
        with patch.object(self.worker, "request", side_effect=ValueError("rejected")):
            with self.assertLogs("vcpi.audio.owner", level="WARNING"):
                self.apply_inputs()
        self.refresh_client()
        self.client._epoch += 1
        self.deliver_updates()
        self.rotary(8, 65)
        self.apply_inputs()
        self.assertAlmostEqual(self.first.amount, 0.25 + 1 / 127)

    def test_midimix_earlier_echo_never_overrides_newer_toggle(self):
        mixer = MidiMixController(self.client, TrackFocus())
        self.addCleanup(mixer.close)
        self.client.add_state_listener(mixer.refresh_leds)

        def press():
            mixer.on_midi(([0x90, MUTE_NOTES[0], 127], 0.0))

        def apply_mixer():
            self.runtime.await_inputs(self.client._last_input)

        press()  # On; delay its echo until after the second press.
        apply_mixer()
        press()  # Off, equal to the stale cache.
        mixer.refresh_leds([0])
        self.deliver_updates()
        self.assertTrue(self.client.tracks[0].muted)
        press()  # On again, not a second Off based on the late echo.
        apply_mixer()
        self.deliver_updates()
        self.assertTrue(self.output.tracks[0].muted)
        self.output.set_track_state(0, muted=False)  # External edit after coalescing.
        self.runtime.send_updates()
        self.deliver_updates()
        press()
        apply_mixer()
        self.assertTrue(self.output.tracks[0].muted)

    def test_cue_burst_keeps_watchdog_callback_counter_fresh(self):
        self.output.health_buffer = [0.0] * HEALTH_SIZE
        observed = []
        callbacks = 0

        def set_cue(*_):
            nonlocal callbacks
            observed.append(int(self.output.health_buffer[4]))
            callbacks += 1

        def stats():
            return {"running": True, "callback_count": callbacks, "realtime": {}}

        for i in range(64):
            self.client.enqueue_cue(0, i % 2, 0)
        with patch.object(self.output, "_native", SimpleNamespace(set_cue=set_cue, stats=stats)):
            self.apply_inputs()
        self.assertEqual(observed, list(range(64)))

    def test_request_barrier_leaves_newer_controls_for_the_next_dispatch(self):
        self.rotary(8, 127)
        self.runtime.receive_input()
        self.rotary(9, 127)
        after = self.client._last_input
        request = self.worker.request

        def request_with_midi(operation, *, wait_hook, **arguments):
            if arguments["fx_index"] == 0 and arguments["value"] == 1.0:
                self.rotary(8, 0)
                wait_hook()
            return request(operation, wait_hook=wait_hook, **arguments)

        with patch.object(self.worker, "request", side_effect=request_with_midi):
            self.runtime.await_inputs(after)
            self.assertEqual((self.first.amount, self.second.amount), (1.0, 1.0))
            self.runtime.apply_track_parameters()
        self.assertEqual((self.first.amount, self.second.amount), (0.0, 1.0))

    def test_reaping_stalled_workers_keeps_callback_watchdog_current(self):
        self.output.health_buffer = self.client._health = [0.0] * HEALTH_SIZE
        callbacks = []

        def reap():
            callbacks.append(self.client.callback_count)
            self.clock.return_value += 0.5

        device = SimpleNamespace(
            stats=lambda: {"running": True, "callback_count": len(callbacks), "realtime": {}},
            track_peaks=lambda: SILENT_TRACK_PEAKS, master_peak=lambda: 0.0,
            route_peaks=lambda: (SILENT_TRACK_PEAKS, SILENT_TRACK_PEAKS))
        for index in range(6):
            worker = SimpleNamespace(pid=index, misses=0, realtime={},
                                     failure="stalled", poll_failure=reap)
            self.output.tracks[index] = replace(
                self.output.tracks[0], source_type="vcv", render_owner=worker)
        self.clock.return_value += 1
        with patch.object(self.output, "_native", device):
            self.runtime.publish_track_health()
        self.assertEqual(callbacks, list(range(6)))

    def test_waiting_request_interrupts_a_batch_and_bounds_its_queued_prefix(self):
        # A command arrives while the first worker is unresponsive. Its prefix
        # includes a second stalled worker and a still-healthy insert.
        self.runtime.control = QueueConnection()
        attempts = []

        def stall(index, **kwargs):
            attempts.append(index)
            self.clock.return_value += INPUT_BARRIER_TIMEOUT + 1
            if index == 1:
                self.runtime.control.send_bytes(b"request")
            raise RuntimeError("track control timed out")

        for index in (1, 2):
            worker = SimpleNamespace(failure=None, request=lambda op, i=index, **kw: stall(i, **kw))
            self.output.tracks[index] = replace(self.output.tracks[0], render_owner=worker)
            self.runtime.generations[index] = 7
            self.client.enqueue_param_change(index, "amount", 0, generation=7, fx_index=0)
        self.rotary(8, 127)
        self.apply_inputs()
        self.assertEqual(attempts, [1])
        self.runtime.control.recv_bytes(1024)
        with self.assertRaisesRegex(RuntimeError, "ordering barrier timed out"):
            self.runtime.await_inputs(self.client._last_input)
        self.assertEqual(attempts, [1, 2])
        self.assertEqual(self.first.amount, 0.25)
        self.runtime.await_inputs(self.client._last_input)
        self.assertEqual(self.first.amount, 1.0)

    def test_playlist_swap_rejects_source_edits_but_keeps_mixer_and_insert_edits(self):
        source = SimpleNamespace(pitch=3.0, parameters={"pitch": ParameterSnapshot(range=(-16, 16))})
        self.worker.engine.tracks[0].plugin = source
        self.client.tracks[0].deck["bank_id"] = "old"
        self.output.tracks[0].deck["bank_id"] = "old"
        queued = self.client.enqueue_param_change(0, "pitch", 7, generation=7)
        self.runtime.receive_input()  # Admitted by the worker wait hook.
        self.rotary(8, 127)
        self.client.enqueue_track_change(0, gain=0.375, generation=7)
        self.output.tracks[0].deck["bank_id"] = "new"
        late = self.client.enqueue_param_change(0, "pitch", -2)  # Old snapshot still visible.
        self.client.tracks[0].deck["bank_id"] = "new"
        self.runtime.await_inputs(self.client._last_input)
        self.deliver_updates()
        self.assertIs(queued.applied, False)
        self.assertIs(late.applied, False)
        self.assertEqual(source.pitch, 3.0)
        self.assertEqual(self.first.amount, 1.0)
        self.assertEqual(self.output.tracks[0].gain, 0.375)

        fresh = self.client.enqueue_param_change(0, "pitch", 5)
        self.apply_inputs()
        self.deliver_updates()
        self.assertIs(fresh.applied, True)
        self.assertEqual(source.pitch, 5)

    def test_removal_drops_shifted_and_out_of_range_inputs_received_while_waiting(self):
        self.rotary(8, 127)
        self.rotary(9, 0)
        self.runtime.track_request(0, "remove_effect", fx_index=0)
        self.assertEqual(len(self.runtime.pending_parameters), 2)
        self.runtime.apply_track_parameters()
        self.assertEqual(self.second.amount, 0.5)
        self.assertIsNone(self.worker.failure)
        self.assertEqual(self.output.tracks[0].effects[0].token, id(self.second))
        self.assertEqual(self.runtime.generations[0], 7)

        # The surviving insert remains controllable at its new index.
        self.refresh_client()
        self.rotary(8, 127)
        self.apply_inputs()
        self.assertEqual(self.second.amount, 1.0)
        self.assertIsNone(self.worker.failure)

    def test_replacement_rejects_old_snapshot_even_when_input_arrives_after_edit(self):
        self.worker.accept_during_edit = False
        self.rotary(9, 127)
        self.runtime.track_request(0, "remove_effect", fx_index=1)
        replacement = self.effect(0.125)
        self.runtime.track_request(0, "load_effect", effect=replacement)
        self.apply_inputs()
        self.assertEqual(replacement.amount, 0.125)
        self.assertIsNone(self.worker.failure)

        self.refresh_client()
        self.rotary(9, 127)
        self.apply_inputs()
        self.assertEqual(replacement.amount, 1.0)
        self.assertIsNone(self.worker.failure)

    def test_already_received_input_is_checked_again_after_removal(self):
        self.rotary(8, 127)
        self.runtime.receive_input()
        self.runtime.track_request(0, "remove_effect", fx_index=0)
        self.runtime.apply_track_parameters()
        self.assertEqual(self.second.amount, 0.5)
        self.assertIsNone(self.worker.failure)

    def test_unsupported_numeric_ranges_stay_inactive_without_worker_edits(self):
        self.controller._port = SimpleNamespace(name="Connected", close=lambda: None)
        parameter = self.client.tracks[0].effects[0].parameters["amount"]
        for bounds in ((-math.inf, 6), (0, math.inf), (math.nan, 1),
                       (None, 1), (), (2, 1), (-1e308, 1e308)):
            for mode in ("absolute", "twos_complement"):
                with self.subTest(bounds=bounds, mode=mode):
                    parameter.range = bounds
                    modes = list(self.controller.profile.rotary_modes)
                    modes[8] = mode
                    self.controller.profile = replace(
                        self.controller.profile, rotary_modes=tuple(modes))
                    for value in (0, 64, 127):
                        self.rotary(8, value)
                    self.apply_inputs()
                    self.assertEqual(self.first.amount, 0.25)
                    self.assertEqual(self.client._last_input, 0)
                    self.assertIsNone(self.worker.failure)
                    binding = next(row for row in self.controller.control_bindings()
                                   if row.control == "Rotary 9")
                    self.assertEqual(binding.availability, "unsupported")

        # Unsupported controls retain their ordinal; the next insert still works.
        self.rotary(9, 127)
        self.apply_inputs()
        self.assertEqual(self.second.amount, 1.0)

    def test_nonfinite_observed_value_does_not_generate_relative_nan(self):
        snapshot = self.client.tracks[0].effects[0]
        modes = list(self.controller.profile.rotary_modes)
        modes[8] = "twos_complement"
        self.controller.profile = replace(self.controller.profile, rotary_modes=tuple(modes))
        for observed in (math.nan, math.inf, -math.inf):
            with self.subTest(observed=observed):
                snapshot.values["amount"] = observed
                self.rotary(8, 1)
                self.apply_inputs()
                self.assertEqual(self.first.amount, 0.25)
                self.assertEqual(self.client._last_input, 0)
                self.assertIsNone(self.worker.failure)
