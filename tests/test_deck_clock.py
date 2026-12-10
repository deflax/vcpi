"""Shared deck timing without audio hardware or a running Link network."""

import pickle
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from vcpi.audio.client import RemoteAudioEngine
from vcpi.controllers.xone_k2 import XoneK2Controller
from vcpi.host import VcpiCore
from vcpi.link import LinkSync
from vcpi.midi import MidiOutPort
from vcpi.models import ScreenPages, TrackFocus
from vcpi.timeline import MusicalTimeline


class DeckClockTests(unittest.TestCase):
    def test_local_tempo_changes_preserve_continuous_phase(self):
        with patch("vcpi.link.time.monotonic", return_value=10) as clock:
            link = LinkSync(120)
            clock.return_value = 12
            self.assertEqual(link.timeline(), (120, 4, 12))
            link.bpm = 90
            self.assertEqual(link.beat, 4)
            clock.return_value = 14
            self.assertEqual(link.timeline(), (90, 7, 14))
            link.bpm = 180
            clock.return_value = 15
            self.assertEqual(link.beat, 10)

    def test_link_peer_tempo_and_phase_continue_locally_on_disable(self):
        with patch("vcpi.link.time.monotonic", return_value=10) as clock:
            link = LinkSync()
            peer = SimpleNamespace(tempo=128, beat=19.25, enabled=True)
            link._link, link._enabled = peer, True
            self.assertEqual(link.timeline(), (128, 19.25, 10))
            peer.tempo, peer.beat = 90, 23.5
            clock.return_value = 12
            self.assertEqual(link.timeline(), (90, 23.5, 12))
            link.disable()
            self.assertFalse(peer.enabled)
            clock.return_value = 14
            self.assertEqual(link.timeline(), (90, 26.5, 14))

    def host(self):
        host = VcpiCore.__new__(VcpiCore)
        host.link = LinkSync(120)
        host.timeline = MusicalTimeline(host.link)
        host._controller_lock = threading.RLock()
        host.controller_discovery_enabled = False
        host._controller_check_at = 0.0
        host._deck_clock_stop = threading.Event()
        host._deck_clock_thread = None
        host.engine = SimpleNamespace(
            tracks=[SimpleNamespace(source_type="deck", generation=7), None,
                    SimpleNamespace(source_type="vcv", generation=8),
                    SimpleNamespace(source_type="deck", generation=9)],
            enqueue_deck_clock=Mock(return_value=True), track_peak=lambda _: 0.0, master_peak=0.0)
        host.track_focus = TrackFocus()
        host.screen_pages = ScreenPages()
        host.xonek2 = XoneK2Controller(host.engine, host.timeline, host.track_focus, host.screen_pages)
        return host

    def test_tempo_step_is_forwarded_before_the_periodic_refresh(self):
        with patch("vcpi.host.time.monotonic", return_value=10.0) as clock:
            host = self.host()
            ticks = iter([(10.01, 120.1), (10.02, 135), (10.03, 135), (10.125, 135)])

            def next_tick(_):
                tick = next(ticks, None)
                if tick is None:
                    host._deck_clock_stop.set()
                else:
                    clock.return_value, host.timeline.bpm = tick

            host._deck_clock_stop.wait = next_tick
            host._run_deck_clock()

        calls = host.engine.enqueue_deck_clock.call_args_list
        self.assertEqual([(args[0], args[1], args[3], kwargs["generation"])
                          for args, kwargs in calls],
                         [(index, bpm, when, generation)
                          for bpm, when in [(120, 10.0), (135, 10.02), (135, 10.125)]
                          for index, generation in [(0, 7), (3, 9)]])
        for (args, _), (other, _) in zip(calls[::2], calls[1::2]):
            self.assertEqual(args[1:], other[1:])
        self.assertAlmostEqual(calls[2].args[2], (120 + 120.1) / 6000)

    def test_controller_ticks_flash_clipping_strips_even_when_unfocused(self):
        host = self.host()
        peaks = [0.99, 0.0, 1.0, 0.0, 1.2]
        host.engine.tracks.append(SimpleNamespace(source_type="vcv", generation=10))
        host.engine.track_peak = peaks.__getitem__
        host.engine.master_peak = 0.0
        host.engine.tracks[0].deck = {}
        port = Mock(spec=MidiOutPort)
        port.name = "XONE:K2"
        host.xonek2._output = port
        messages = []

        with (patch("vcpi.host.time.monotonic", return_value=10.0) as clock,
              patch("vcpi.controllers.xone_k2.monotonic", clock)):
            def send(message):
                if message[1] in (26, 40, 42):
                    messages.append((clock.return_value, message[1], message[0]))

            port.send.side_effect = send
            ticks = iter([(10.0625, lambda: host.track_focus.select(2)),
                          (10.1875, lambda: None), (10.3125, lambda: None),
                          (10.375, lambda: peaks.__setitem__(2, 0.8)),
                          (10.4375, lambda: peaks.__setitem__(2, 1.0)),
                          (10.5625, lambda: None),
                          (10.625, lambda: host.track_focus.select(4)),
                          (10.6875, lambda: host.track_focus.select(0)),
                          (10.75, lambda: host.track_focus.select(2)),
                          (10.875, lambda: None)])

            def next_tick(_):
                tick = next(ticks, None)
                if tick is None:
                    host._deck_clock_stop.set()
                else:
                    clock.return_value, change = tick
                    change()

            host._deck_clock_stop.wait = next_tick
            host._run_deck_clock()

        self.assertEqual(messages, [
            (10, 40, 0x9E), (10, 42, 0x9E), (10.0625, 40, 0x8E),
            (10.1875, 42, 0x8E), (10.3125, 42, 0x9E),
            (10.4375, 42, 0x8E), (10.5625, 42, 0x9E),
            (10.6875, 40, 0x9E), (10.6875, 42, 0x8E),
            (10.75, 40, 0x8E), (10.875, 42, 0x9E),
        ])

    def test_tempo_pad_follows_clock_phase_even_when_transport_stops(self):
        port = Mock(spec=MidiOutPort)
        port.name = "XONE:K2"
        messages = []
        with (patch("vcpi.host.time.monotonic", return_value=10.0) as clock,
              patch("vcpi.host.list_midi_output_ports", return_value=[port.name])):
            host = self.host()
            host.xonek2._output = port
            host.track_focus.select(1)  # No deck is needed for clock feedback.

            def send(message):
                if message[1] == 15:
                    messages.append((clock.return_value, message[0]))

            def enable_link():
                class Peer(SimpleNamespace):
                    @property
                    def beat(self):
                        return 4.75 + clock.return_value - 11.2

                host.link._link = Peer(tempo=60, num_peers=1, playing=False)
                host.link._enabled = True

            port.send.side_effect = send
            ticks = iter([(10.1, None), (10.3, None), (10.5, host.timeline.stop),
                          (10.8, None), (11.0, None), (11.2, enable_link),
                          (11.5, None), (11.8, None), (12.0, None), (12.5, None)])

            def next_tick(_):
                tick = next(ticks, None)
                if tick is None:
                    host._deck_clock_stop.set()
                else:
                    clock.return_value, action = tick
                    if action is not None:
                        action()

            host._deck_clock_stop.wait = next_tick
            host._run_deck_clock()
            host.xonek2.close_output()

        self.assertEqual(messages, [
            (10.0, 0x9E), (10.3, 0x8E), (10.5, 0x9E), (10.8, 0x8E), (11.0, 0x9E),
            (11.2, 0x8E), (11.5, 0x9E), (12.0, 0x8E), (12.5, 0x9E), (12.5, 0x8E),
        ])

    def test_failed_feeder_is_stoppable_and_logs_once_per_failure_run(self):
        host = self.host()
        attempts = threading.Event()

        def fail(bpm, beat, sampled_at):
            attempts.set()
            raise RuntimeError("owner unavailable")

        host._feed_deck_clock = fail
        host._deck_clock_thread = threading.Thread(target=host._run_deck_clock)
        with self.assertLogs("vcpi.host", level="WARNING") as logs:
            host._deck_clock_thread.start()
            self.addCleanup(host._stop_deck_clock)
            self.assertTrue(attempts.wait(1))
            host._stop_deck_clock()
        self.assertFalse(host._deck_clock_thread.is_alive())
        self.assertEqual(len(logs.output), 1)

    def test_clock_backpressure_preserves_input_sequence_and_user_midi_capacity(self):
        engine = RemoteAudioEngine.__new__(RemoteAudioEngine)
        engine._check_owner = Mock()
        engine._input_lock = threading.Lock()
        engine._events = queue.Queue(maxsize=4)
        engine._last_input = 0
        engine._fail = Mock(side_effect=AssertionError("must not kill audio"))
        self.assertTrue(engine.enqueue_deck_clock(0, 120, 4, 10, generation=7))
        self.assertTrue(engine.enqueue_deck_clock(0, 130, 5, 11, generation=7))
        self.assertFalse(engine.enqueue_deck_clock(0, 140, 6, 12, generation=7))
        self.assertEqual(engine._last_input, 2)
        self.assertTrue(engine.enqueue_deck_command(0, "cue", generation=7))
        midi = SimpleNamespace(dict=lambda: {"type": "note_on", "note": 60, "velocity": 100})
        engine.enqueue_midi(0, midi, generation=7)
        self.assertEqual(engine._last_input, 4)
        messages = [pickle.loads(engine._events.get_nowait()) for _ in range(4)]
        self.assertEqual([message[0] for message in messages], [1, 2, 3, 4])
        engine._fail.assert_not_called()
