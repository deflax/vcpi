"""MIDI Monitor observes generic ingress without changing routing or retaining idle input."""

import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from vcpi.commands.midi_setup import MIDI_SETUP_REQUEST
from vcpi.controllers.midi_input import MidiInputController
from vcpi.controllers.midi_monitor import MidiMonitor
from vcpi.deps import HAS_MIDO
from vcpi.models import NUM_TRACKS
from vcpi.server import VcpiServer, _CommandRequest


@unittest.skipUnless(HAS_MIDO, "mido required for generic MIDI ingress")
class MidiMonitorTests(unittest.TestCase):
    engine: SimpleNamespace
    monitor: MidiMonitor
    host: SimpleNamespace
    input: MidiInputController
    server: VcpiServer

    def setUp(self):
        self.engine = SimpleNamespace(channel_map={0: 0, 1: 5}, enqueue_midi=Mock(),
                                      tracks=[SimpleNamespace(name="Lead", source_type="pd", generation=7)]
                                             + [None] * (NUM_TRACKS - 1))
        self.monitor = MidiMonitor()
        self.host = SimpleNamespace(engine=self.engine, channel_map=self.engine.channel_map,
                                    midi=SimpleNamespace(monitor=self.monitor))
        self.input = MidiInputController(self.engine, "Stage Keys", monitor=self.monitor)
        self.server = VcpiServer(self.host, Path("unused.sock"))

    def send(self, *raw: int) -> None:
        self.input.on_midi((list(raw), 0.0))

    def request(self, operation: str, *, client: str = "terminal", **fields: object):
        wire = MIDI_SETUP_REQUEST + " " + json.dumps({"monitor": operation, **fields})
        output, _ = self.server._run_command(wire, client)
        assert output is not None
        return json.loads(output)

    def test_receipt_records_assignment_not_rendering_and_leaves_note_release_routing_alone(self):
        self.send(0xB0, 8, 24)  # Normal delivery with no enabled monitor.
        start = self.request("open")["cursor"]
        self.assertEqual(self.request("read", cursor=start)["events"], [])
        self.send(0x90, 60, 100)
        self.engine.channel_map[0] = 5
        self.send(0x90, 60, 0)  # An actual release still goes to its held instrument.
        self.send(0xB1, 21, 64)
        self.send(0xE2, 0, 0)
        self.send(0xD2, 54)
        events = self.request("read", cursor=start)["events"]
        self.assertEqual([(e["channel"], e["kind"], e["number"], e["value"], e["track"], e["empty"])
                          for e in events], [
            (1, "note_on", 60, 100, 1, False),
            (1, "note_off", 60, 0, 6, True),
            (2, "control_change", 21, 64, 6, True),
            (3, "pitchwheel", None, -8192, None, False),
            (3, "aftertouch", None, 54, None, False),
        ])
        self.assertTrue(all(e["port"] == "Stage Keys" for e in events))
        self.assertEqual([(call.args[0], call.args[1].type, call.kwargs["generation"])
                          for call in self.engine.enqueue_midi.call_args_list],
                         [(0, "control_change", 7), (0, "note_on", 7), (0, "note_off", 7)])

    def test_clear_pause_and_disconnect_do_not_affect_another_viewer(self):
        first = self.request("open")["cursor"]
        self.send(0xB2, 5, 1)
        second = self.request("open", client="other")["cursor"]
        self.send(0xB2, 5, 2)
        self.request("clear")
        self.assertEqual(self.request("read", cursor=first)["events"], [])
        self.assertEqual([e["value"] for e in self.request("read", client="other", cursor=second)["events"]], [2])
        self.request("close")  # The first viewer pauses; the second keeps collecting.
        self.send(0xB2, 5, 3)
        resumed = self.request("open")["cursor"]
        self.assertEqual(self.request("read", cursor=resumed)["events"], [])
        self.server._cmd_queue.put(_CommandRequest("", "terminal", Event(), [None, False], disconnected=True))
        self.server._drain_commands()
        with self.assertRaisesRegex(ValueError, "not open"):
            self.request("read", cursor=resumed)
        closed = self.request("close", client="other")["cursor"]
        self.send(0xB2, 5, 4)
        self.assertEqual(self.request("open")["cursor"], closed)
        self.assertEqual(self.request("read", cursor=0)["events"], [])

    def test_history_is_bounded_and_reports_events_lost_before_read(self):
        start = self.request("open")["cursor"]
        for value in range(140):
            self.send(0xB2, 27, value % 128)
        reply = self.request("read", cursor=start)
        self.assertEqual(reply["lost"], 12)
        self.assertEqual([e["id"] for e in reply["events"]], list(range(start + 13, start + 141)))
        self.assertEqual(self.request("read", cursor=reply["cursor"])["events"], [])
        for value in (-1, True, reply["cursor"] + 1):
            with self.subTest(cursor=value), self.assertRaisesRegex(ValueError, "cursor"):
                self.request("read", cursor=value)
        with self.assertRaises(ValueError):
            self.request("open", action="connect", port="Other")
