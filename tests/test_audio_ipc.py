"""Exercise incomplete IPC frames without native plugins or audio hardware."""

import multiprocessing as mp
import os
import pickle
import struct
import threading
import time
import unittest
from unittest.mock import patch

from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.protocol import AudioProcessError
from vcpi.audio.track_client import TrackWorker
from vcpi.models import NUM_TRACKS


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
            engine._apply_updates(0, 3, [("master_gain", 0.5), ("deck_jump", 0, 0, -4)])

        reader = threading.Thread(target=deliver)
        reader.start()
        try:
            self.assertTrue(arrived.wait(1))
            with engine.state_lock:
                self.assertEqual(engine._received_update, 0)
                self.assertEqual(engine.master_gain, 1.0)
            engine._apply_state({**_state(), "epoch": 1})
            reader.join(1)
            self.assertFalse(reader.is_alive())
            self.assertEqual(engine._received_update, 3)
            self.assertEqual(jumps, [(4, 0.25), (8, 0.75)])
            self.assertEqual(engine.master_gain, 0.75)
        finally:
            with engine.state_lock:
                engine._closed = True
                engine._state_condition.notify_all()
            reader.join(1)
