"""MIDI selectors must identify one port, not an enumeration slot or pattern."""

import json
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from _test_context import enter_context
from vcpi.commands.context import CommandContext
from vcpi.commands.devices import midi
from vcpi.commands.midi_setup import midi_setup_request
from vcpi.deps import HAS_MIDO
from vcpi.host import VcpiCore
from vcpi.link import LinkSync
from vcpi.midi import MidiOutPort
from vcpi.timeline import MusicalTimeline
from vcpi.midi_ports import MidiPorts
from vcpi.models import NUM_TRACKS, ScreenPages, TrackFocus


class MidiIdentityTests(unittest.TestCase):
    def setUp(self):
        self.names = []
        self.opened = []
        names, opened = self.names, self.opened
        self.handles = handles = {}

        class MidiIn:
            def get_port_count(self):
                return len(names)

            def get_port_name(self, index):
                return names[index]

            def ignore_types(self, **options):
                self.options = options

            def open_port(self, index):
                opened.append(names[index])
                handles[names[index]] = self
                self.sent = []

            def send_message(self, message):
                self.sent.append(message)

            def get_message(self):
                return None

            def close_port(self):
                pass

            def delete(self):
                self.deleted = True

        enter_context(self, patch('vcpi.midi.HAS_RTMIDI', True))
        enter_context(self, patch('vcpi.midi.rtmidi', SimpleNamespace(MidiIn=MidiIn, MidiOut=MidiIn)))
        self.engine = SimpleNamespace(tracks=[None] * NUM_TRACKS, master_peak=0.0)
        self.host = SimpleNamespace(engine=self.engine, track_focus=TrackFocus())
        self.host.midi = MidiPorts(self.engine, MusicalTimeline(LinkSync()), self.host.track_focus, ScreenPages(), None)
        self.addCleanup(self.host.midi.close)

    def command(self, args):
        lines = []
        midi(CommandContext(self.host, lines.append), args)
        return '\n'.join(lines)

    def send(self, name, raw):
        # Fresh poll, message, end of any clock batch, then acknowledge the
        # next poll only after dispatch (or a deliberate drop) has finished.
        replies = iter((None, (raw, 0.0), None))
        done = Event()

        def read():
            try:
                return next(replies)
            except StopIteration:
                done.set()

        with patch.object(self.handles[name], "get_message", read):
            self.assertTrue(done.wait(1))

    def test_suspend_dispatch_drains_running_callback_before_restore(self):
        self.names[:] = ["Mix"]
        ports = self.host.midi
        entered, release, replacing = Event(), Event(), Event()
        order = []

        def gain(value):
            entered.set()
            release.wait(2)
            order.append(value)

        def replace():
            replacing.set()
            with ports.suspend_dispatch():
                order.append("restore")

        self.engine.enqueue_master_gain = gain
        ports.open_mixer("input", "Mix")
        worker = Thread(target=replace, daemon=True)
        events = iter([([0xB0, 62, 127], 0.0)])
        with patch.object(self.handles["Mix"], "get_message", lambda: next(events, None)):
            try:
                self.assertTrue(entered.wait(1))
                worker.start()
                self.assertTrue(replacing.wait(1))
            finally:
                release.set()
                if worker.ident is not None:
                    worker.join(2)
        self.assertEqual(order, [1.0, "restore"])

    def test_resume_discards_input_still_in_the_hardware_queue(self):
        self.names[:] = ["Mix"]
        ports = self.host.midi
        gains = []
        self.engine.enqueue_master_gain = gains.append
        ports.open_mixer("input", "Mix")
        polling, release, empty = Event(), Event(), Event()
        queue = []

        def read():
            if not polling.is_set():
                polling.set()
                release.wait(1)
            elif queue:
                return queue.pop()
            else:
                empty.set()

        with patch.object(self.handles["Mix"], "get_message", read):
            with ports.suspend_dispatch():
                self.assertTrue(polling.wait(1))
                queue.append(([0xB0, 62, 127], 0))
                release.set()
            self.assertTrue(empty.wait(1))
        self.send("Mix", [0xB0, 62, 0])
        self.assertEqual(gains, [0.0])

    def test_restore_retires_a_flooded_reader_without_dispatching_stale_input(self):
        self.names[:] = ["Mix"]
        ports = self.host.midi
        gains = []
        self.engine.enqueue_master_gain = gains.append
        ports.open_mixer("input", "Mix")
        handle = self.handles["Mix"]
        release = Event()
        queued = ([0xB0, 62, 127], 0)

        def flood():
            return None if release.is_set() else queued

        def replace():
            with ports.suspend_dispatch():
                handle.get_message = flood

        worker = Thread(target=replace, daemon=True)
        with self.assertLogs("vcpi.midi", "WARNING"):
            worker.start()
            try:
                worker.join(1)
                self.assertFalse(worker.is_alive())
                self.assertIsNone(ports.midimix.input_port_name)
            finally:
                release.set()
                worker.join(1)
        ports.check_midimix_ports()
        self.assertTrue(handle.deleted)
        self.assertEqual(ports.preferred_midimix_ports["input"], "Mix")
        ports.open_mixer("input", "Mix")
        self.send("Mix", [0xB0, 62, 0])
        self.assertEqual(gains, [0.0])

    @unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
    def test_suspend_dispatch_releases_holds_drops_events_and_resumes_after_error(self):
        self.names[:] = ["Keys", "Mix", "BSP", "K2"]
        ports = self.host.midi
        messages, gains = [], []
        self.engine.tracks = [SimpleNamespace(source_type="pd", generation=3)]
        self.engine.channel_map = {0: 0}
        self.engine.enqueue_midi = lambda i, msg, generation: messages.append((msg.type, msg.note))
        self.engine.enqueue_master_gain = gains.append
        ports.open_input("Keys")
        ports.open_mixer("input", "Mix")
        ports.open_beatstep("BSP")
        ports.open_xonek2("input", "K2")
        with (patch.object(ports.beatstep._screen_pages, "step") as step,
              patch.object(ports.xonek2._timeline, "adjust_bpm") as tempo):
            self.send("Keys", [0x90, 60, 127])
            self.send("BSP", [0x9F, 49, 127])
            self.send("K2", [0x9E, 31, 127])  # encoder shift
            with self.assertRaisesRegex(RuntimeError, "apply failed"):
                with ports.suspend_dispatch():
                    self.assertEqual(messages, [("note_on", 60), ("note_off", 60)])
                    self.send("Keys", [0x90, 61, 127])
                    self.send("Mix", [0xB0, 62, 127])
                    self.send("BSP", [0x9F, 48, 127])
                    self.send("K2", [0x9E, 31, 127])
                    ports.retire_for_restore({"midi_mix_in": None}, {"beatstep_input"})
                    raise RuntimeError("apply failed")
            self.assertTrue(self.handles["Mix"].deleted)
            self.assertFalse(gains)
            self.send("Keys", [0x90, 62, 127])
            self.assertEqual(messages, [("note_on", 60), ("note_off", 60), ("note_on", 62)])
            self.send("BSP", [0x9F, 49, 127])
            self.assertEqual([call.args for call in step.call_args_list], [(1,), (1,)])
            self.send("K2", [0xBE, 21, 1])
            tempo.assert_not_called()
            self.send("K2", [0x9E, 31, 127])
            self.send("K2", [0xBE, 21, 1])
            tempo.assert_called_once_with(0.1)

    def test_failed_output_close_retires_handle_and_allows_reopen(self):
        self.names[:] = ["LEDs"]
        output = MidiOutPort()
        self.addCleanup(output.close)
        output.open_output_port("LEDs")
        handle = self.handles["LEDs"]
        with patch.object(handle, "close_port", side_effect=OSError("unplugged")) as close:
            with self.assertRaisesRegex(OSError, "unplugged"):
                output.close()
            self.assertTrue(handle.deleted)
            self.assertFalse(output.is_open)
            self.assertIsNone(output.name)
            with self.assertRaisesRegex(RuntimeError, "not open"):
                output.send([0x90, 1, 0])
            output.open_output_port("LEDs")
            close.assert_called_once_with()
        self.assertIsNot(self.handles["LEDs"], handle)

    def test_midimix_input_close_failure_still_closes_led_output(self):
        self.names[:] = ["Mix", "LEDs"]
        self.engine.tracks = [None] * 16
        mix = self.host.midi.midimix
        mix.open_input("Mix")
        with patch("vcpi.midi.rtmidi.MidiOut.send_message", create=True):
            mix.open_output("LEDs")
        with patch.object(self.handles["Mix"], "close_port", side_effect=OSError("unplugged")):
            with self.assertRaisesRegex(OSError, "unplugged"):
                self.host.midi.close()
        self.assertTrue(self.handles["Mix"].deleted)
        self.assertTrue(self.handles["LEDs"].deleted)
        self.assertIsNone(mix.output_port_name)

    def test_midimix_monitor_retires_each_direction_and_keeps_preferences(self):
        self.names[:] = ["Mix", "LEDs"]
        self.engine.tracks = [None] * 16
        ports = self.host.midi
        ports.open_mixer("input", "Mix")
        with patch("vcpi.midi.rtmidi.MidiOut.send_message", create=True):
            ports.open_mixer("output", "LEDs")
        self.names.clear()
        with (patch("vcpi.midi_ports.list_midi_input_ports", side_effect=OSError("busy")),
              patch.object(ports._stop, "wait", side_effect=[False, True])):
            ports._monitor_ports()
        self.assertTrue(self.handles["LEDs"].deleted)
        self.assertIsNone(ports.midimix.output_port_name)
        self.assertEqual(ports.midimix.input_port_name, "Mix")
        with patch.object(ports._stop, "wait", side_effect=[False, True]):
            ports._monitor_ports()
        self.assertTrue(self.handles["Mix"].deleted)
        self.assertIsNone(ports.midimix.input_port_name)
        self.assertEqual(ports.preferred_midimix_ports, {"input": "Mix", "output": "LEDs"})
        self.names.append("Mix")
        ports.open_mixer("input", "Mix", restoring=True)
        self.assertEqual(ports.midimix.input_port_name, "Mix")

    def test_numeric_and_reserved_names_select_real_endpoints_and_stop_after_unplug(self):
        self.names[:] = ['Other', '0', 'stop']
        self.command('generic 0')
        self.command('generic "stop"')
        self.assertEqual(self.opened, ['0', 'stop'])
        self.assertEqual(self.host.midi.input_names, ['0', 'stop'])
        self.names.clear()
        self.command('generic stop 0')
        self.assertEqual(self.host.midi.input_names, ['stop'])
        self.command('generic stop stop')
        self.assertFalse(self.host.midi.inputs)

    @unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
    def test_patch_replacement_only_releases_retired_generation_on_success(self):
        self.names[:] = ["Keys"]
        keys = self.host.midi.open_input("Keys")
        host = VcpiCore.__new__(VcpiCore)
        host.engine, host.midi = self.engine, self.host.midi
        self.engine.channel_map = {0: 0}
        self.engine.tracks = [SimpleNamespace(source_type="pd", generation=7)]
        messages = []
        self.engine.enqueue_midi = lambda i, msg, generation: messages.append((msg.type, msg.note, generation))
        keys.on_midi(([0x90, 60, 127], 0.0))

        def publish(operation, **arguments):
            if arguments["patch_name"] == "missing":
                raise FileNotFoundError("missing")
            self.engine.tracks[0] = SimpleNamespace(source_type="pd", generation=8)
            # The replacement can receive input before the host request returns.
            keys.on_midi(([0x90, 61, 127], 0.0))
            return {"patch_result": None, "plugdata_path": "/plugdata", "patch_path": "/patch.pd"}

        self.engine.request = publish
        with self.assertRaises(FileNotFoundError):
            host.load_pd_patch(0, "missing")
        self.assertEqual(messages, [("note_on", 60, 7)])
        host.load_pd_patch(0, "new")
        self.assertEqual(messages, [("note_on", 60, 7), ("note_on", 61, 8), ("note_off", 60, 7)])
        keys.on_midi(([0x80, 61, 0], 0.0))
        self.assertEqual(messages[-1], ("note_off", 61, 8))

    @unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
    def test_generic_unplug_releases_holds_and_keeps_selection_for_reopen(self):
        messages, nudges = [], []
        self.engine.tracks = [SimpleNamespace(source_type="pd", generation=7),
                              SimpleNamespace(source_type="deck", generation=8)]
        self.engine.channel_map = {0: 0, 1: 1}
        self.engine.enqueue_midi = lambda i, msg, generation: messages.append((i, msg.bytes(), generation))
        self.engine.enqueue_param_change = lambda i, key, value, generation: nudges.append((i, key, value, generation))
        self.names[:] = ["Keys", "Pads"]
        ports = self.host.midi
        keys = ports.open_input("Keys")
        pads = ports.open_input("Pads")
        for raw in ([0x90, 60, 127], [0xB0, 64, 127], [0x91, 64, 127]):
            keys.on_midi((raw, 0.0))
        pads.on_midi(([0x90, 61, 127], 0.0))

        self.names.remove("Keys")
        with patch("vcpi.midi_ports.list_midi_input_ports", side_effect=OSError("backend busy")):
            ports.check_generic_inputs()
        self.assertEqual(ports.input_names, ["Keys", "Pads"])
        self.assertEqual(nudges, [(1, "nudge", 1.0, 8)])
        self.assertEqual(messages, [(0, [0x90, 60, 127], 7), (0, [0xB0, 64, 127], 7),
                                    (0, [0x90, 61, 127], 7)])

        ports.check_generic_inputs()
        self.assertIsNone(keys.port_name)
        self.assertEqual(ports.input_names, ["Pads"])
        self.assertEqual(ports.preferred_inputs, ["Keys", "Pads"])
        self.assertEqual(messages[3:], [(0, [0x80, 60, 64], 7), (0, [0xB0, 64, 0], 7)])
        self.assertEqual(nudges[1:], [(1, "nudge", 0.0, 8)])

        self.names.append("Keys")
        self.assertIn("Opened: Keys", self.command("generic Keys"))
        self.assertEqual(ports.input_names, ["Pads", "Keys"])
        self.assertEqual(ports.preferred_inputs, ["Keys", "Pads"])

    @unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
    def test_reader_failure_releases_holds_even_if_port_is_still_listed(self):
        self.names[:] = ["Keys"]
        ports = self.host.midi
        messages = []
        self.engine.tracks = [SimpleNamespace(source_type="pd", generation=7)]
        self.engine.channel_map = {0: 0}
        self.engine.enqueue_midi = lambda i, msg, generation: messages.append(msg.bytes())
        keys = ports.open_input("Keys")
        keys.on_midi(([0x90, 60, 127], 0.0))
        keys.on_midi(([0xB0, 64, 127], 0.0))
        handle = self.handles["Keys"]
        with (self.assertLogs("vcpi.midi", "ERROR"),
              patch.object(handle, "get_message", side_effect=OSError("read failed"))):
            self.assertTrue(keys._port._stop.wait(1))
            ports.check_generic_inputs()
        self.assertTrue(handle.deleted)
        self.assertEqual(messages[2:], [[0x80, 60, 64], [0xB0, 64, 0]])
        self.assertFalse(ports.input_names)
        self.assertEqual(ports.preferred_inputs, ["Keys"])
        self.assertIsNot(ports.open_input("Keys"), keys)
        self.assertEqual(ports.input_names, ["Keys"])

    def test_controller_reader_failure_retires_handle_without_enumeration(self):
        self.names[:] = ["Mix", "K2"]
        ports = self.host.midi
        ports.open_mixer("input", "Mix")
        ports.open_xonek2("input", "K2")
        for name, reader, check, preferences in (
            ("Mix", ports.midimix._in_port, ports.check_midimix_ports, ports.preferred_midimix_ports),
            ("K2", ports.xonek2._input, ports.check_xonek2_ports, ports.preferred_xonek2_ports),
        ):
            handle = self.handles[name]
            with (self.subTest(name=name), self.assertLogs("vcpi.midi", "ERROR"),
                  patch.object(handle, "get_message", side_effect=OSError("read failed")),
                  patch("vcpi.midi_ports.list_midi_input_ports", side_effect=OSError("busy"))):
                self.assertTrue(reader._stop.wait(1))
                check()
                self.assertTrue(handle.deleted)
                self.assertEqual(preferences["input"], name)

    def test_clock_batch_failure_reopens_beatstep_on_discovery(self):
        self.names[:] = ["BeatStep Pro"]
        ports = self.host.midi
        ports.enable_discovery()
        old = self.handles["BeatStep Pro"]
        with (self.assertLogs("vcpi.midi", "ERROR"),
              patch.object(old, "get_message", side_effect=[([0xF8], 0.0), OSError("drain failed")])):
            self.assertTrue(ports.beatstep._port._stop.wait(1))
            ports.discover_beatstep()
        self.assertTrue(old.deleted)
        self.assertIsNot(self.handles["BeatStep Pro"], old)
        self.assertEqual(ports.beatstep.input_port_name, "BeatStep Pro")

    @unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
    def test_native_close_failure_still_releases_all_disconnected_inputs(self):
        messages = []
        self.engine.tracks = [SimpleNamespace(source_type="pd", generation=7)]
        self.engine.channel_map = {0: 0}
        self.engine.enqueue_midi = lambda i, msg, generation: messages.append(msg.bytes())
        self.names[:] = ["Keys", "Pads"]
        ports = self.host.midi
        for name, note in zip(self.names, (60, 61)):
            ports.open_input(name).on_midi(([0x90, note, 127], 0.0))
        self.names.clear()
        with patch.object(self.handles["Keys"], "close_port", side_effect=OSError("unplugged")):
            with self.assertRaisesRegex(OSError, "unplugged"):
                ports.check_generic_inputs()
        self.assertCountEqual(messages[2:], [[0x80, 60, 64], [0x80, 61, 64]])
        self.assertFalse(ports.inputs)
        self.assertTrue(all(handle.deleted for handle in self.handles.values()))
        self.assertEqual(ports.preferred_inputs, ["Keys", "Pads"])
        ports.close_input("Keys")
        self.assertEqual(ports.preferred_inputs, ["Pads"])

    def test_controller_reassignment_requires_success_and_a_unique_pending_target(self):
        ports = self.host.midi
        self.names[:] = ["Keys 21:0", "Keys 21:1"]
        for name in self.names:
            ports.open_input(name)
        with self.assertRaisesRegex(ValueError, "generic"):
            ports.open_mixer("input", "Keys 21:0")
        self.names[:] = ["Keys 31:0", "Keys 21:1"]
        ports.check_generic_inputs()
        with patch("vcpi.midi.rtmidi.MidiIn.open_port", side_effect=OSError("busy")):
            with self.assertRaisesRegex(OSError, "busy"):
                ports.open_mixer("input", "Keys 31:0")
        self.assertEqual(ports.preferred_inputs, ["Keys 21:0", "Keys 21:1"])
        self.names.append("Keys 32:0")
        ports.open_xonek2("input", "Keys 31:0")
        self.assertEqual(ports.preferred_inputs, ["Keys 21:0", "Keys 21:1"])
        ports.close_xonek2("input")
        self.names.pop()
        ports.open_mixer("input", "Keys 31:0")
        self.assertEqual(ports.preferred_inputs, ["Keys 21:1"])
        self.assertEqual(ports.input_names, ["Keys 21:1"])

    def controller(self, key, **request):
        return midi_setup_request(self.host, json.dumps({"controller": key, **request}), "setup")

    def test_controller_setup_switches_input_and_led_independently_by_exact_name(self):
        self.names[:] = ["Old", "stop", "Lights", "New Lights"]
        off = {"port": None, "preferred": None}
        for key in ("midimix", "xonek2"):
            with self.subTest(key=key):
                old = self.controller(key, direction="input", port="Old", expected=off)
                view = self.controller(key, direction="input", port="stop", expected=old["input"])
                self.assertTrue(self.handles["Old"].deleted)
                self.assertEqual(view["input"], {"port": "stop", "preferred": "stop"})
                leds = self.controller(key, direction="output", port="Lights", expected=off)
                self.assertTrue(self.handles["Lights"].sent)
                view = self.controller(key, direction="output", port="New Lights", expected=leds["led"])
                self.assertTrue(self.handles["Lights"].deleted)
                self.assertTrue(self.handles["New Lights"].sent)
                self.assertEqual(view["led"], {"port": "New Lights", "preferred": "New Lights"})
                self.assertEqual(view["input"]["port"], "stop")
                view = self.controller(key, direction="input", port=None, expected=view["input"])
                self.assertTrue(self.handles["stop"].deleted)
                self.assertEqual(view["input"], off)
                self.assertEqual(view["led"]["port"], "New Lights")
                view = self.controller(key, direction="output", port=None, expected=view["led"])
                self.assertTrue(self.handles["New Lights"].deleted)
                self.assertEqual(view["led"], off)

    def test_controller_setup_rechecks_ownership_after_scan_and_keeps_saved_roles(self):
        self.names[:] = ["Mix", "Keys", "Pads 31:0", "Knobs 31:0", "Beat", "LED 31:0"]
        ports = self.host.midi
        ports.open_mixer("input", "Mix")
        first = self.controller("midimix", scan=True)
        self.assertTrue(all(row["selectable"] for row in first["ports"]["input"]))
        ports.open_input("Keys")
        ports.select_inputs(["Keys", "Pads 20:0"])
        ports.preferred_xonek2_ports.update(input="Knobs 20:0", output="LED 20:0")
        ports.open_beatstep("Beat")
        for direction, targets in (("input", ["Keys", "Pads 31:0", "Knobs 31:0", "Beat"]),
                                   ("output", ["LED 31:0"])):
            expected = first["input" if direction == "input" else "led"]
            for target in targets:
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, "belongs to"):
                    self.controller("midimix", direction=direction, port=target, expected=expected)
            options = self.controller("midimix", scan=True)["ports"][direction]
            self.assertCountEqual([row["name"] for row in options if not row["selectable"]], targets)
        self.assertEqual(ports.preferred_inputs, ["Keys", "Pads 20:0"])
        self.assertEqual(ports.preferred_xonek2_ports, {"input": "Knobs 20:0", "output": "LED 20:0"})
        self.assertEqual(ports.midimix.input_port_name, "Mix")
        ports.open_xonek2("output", "LED 31:0")
        with self.assertRaisesRegex(ValueError, "Xone:K2"):
            self.controller("midimix", direction="output", port="LED 31:0", expected=first["led"])
        self.assertEqual(self.opened, ["Mix", "Keys", "Beat", "LED 31:0"])

    def test_controller_setup_rejects_stale_disappeared_or_ambiguous_edits(self):
        self.names[:] = ["Live", "Other 20:0"]
        ports = self.host.midi
        ports.open_xonek2("input", "Live")
        first = self.controller("xonek2", scan=True)
        self.names[1:] = ["Other 31:0", "Same", "Same"]
        for port in ("Other 20:0", "Same"):
            with self.subTest(port=port), self.assertRaises(ValueError):
                self.controller("xonek2", direction="input", port=port, expected=first["input"])
        self.assertEqual(ports.xonek2.input_port_name, "Live")
        self.assertEqual(self.opened, ["Live"])
        self.names.remove("Live")
        ports.check_xonek2_ports()
        conflict = self.controller("xonek2", direction="input", port=None, expected=first["input"])
        self.assertIn("conflict", conflict)
        self.assertEqual(conflict["input"], {"port": None, "preferred": "Live"})
        self.assertFalse(next(p for p in conflict["ports"]["input"] if p["name"] == "Same")["selectable"])
        ports.preferred_xonek2_ports["output"] = "Pending"
        conflict = self.controller("xonek2", direction="output", port="Other 31:0", expected=first["led"])
        self.assertIn("conflict", conflict)
        self.assertEqual(conflict["led"], {"port": None, "preferred": "Pending"})
        with patch("vcpi.midi.rtmidi.MidiOut.open_port", side_effect=OSError("busy")):
            with self.assertRaisesRegex(OSError, "busy"):
                self.controller("xonek2", direction="output", port="Other 31:0", expected=conflict["led"])
        self.assertEqual(ports.preferred_xonek2_ports["output"], "Pending")

    def test_controller_poll_never_scans_and_discovery_failure_does_not_prevent_off(self):
        self.names[:] = ["Mix"]
        self.host.midi.open_mixer("input", "Mix")
        with (patch("vcpi.midi_ports.list_midi_input_ports", side_effect=OSError("busy")) as inputs,
              patch("vcpi.midi_ports.list_midi_output_ports", return_value=["LED"]) as outputs):
            cached = self.controller("midimix")
            inputs.assert_not_called()
            outputs.assert_not_called()
            view = self.controller("midimix", direction="input", port=None, expected=cached["input"])
        self.assertEqual(view["input"], {"port": None, "preferred": None})
        self.assertEqual(view["discovery_errors"], {"input": "busy", "output": None})
        self.assertEqual(view["ports"]["output"][0]["name"], "LED")

    def test_controller_setup_beatstep_is_input_only_and_off_disables_discovery(self):
        self.names[:] = ["BeatStep Pro", "Other"]
        ports = self.host.midi
        ports.enable_discovery()
        with patch("vcpi.midi_ports.list_midi_output_ports") as outputs:
            view = self.controller("beatstep", scan=True)
            self.assertEqual(set(view["ports"]), {"input"})
            self.assertEqual(set(view["discovery_errors"]), {"input"})
            with self.assertRaisesRegex(ValueError, "input only"):
                self.controller("beatstep", direction="output", port="Other", expected=view["input"])
            view = self.controller("beatstep", direction="input", port="Other", expected=view["input"])
            self.assertEqual(view["input"], {"port": "Other", "preferred": "Other"})
            view = self.controller("beatstep", direction="input", port=None, expected=view["input"])
            outputs.assert_not_called()
        ports.discover_beatstep()
        self.assertEqual(view["input"], {"port": None, "preferred": ""})
        self.assertIsNone(ports.beatstep.input_port_name)

    def test_malformed_controller_requests_cannot_disconnect_or_claim_a_port(self):
        self.names[:] = ["Mix", "Other"]
        self.host.midi.open_mixer("input", "Mix")
        edit = dict(direction="input", port="Other", expected=self.controller("midimix")["input"])
        for changes in ({"direction": "led"}, {"port": ""}, {"port": 1}, {"scan": True},
                        {"expected": None}, {"expected": {"port": "Mix"}},
                        {"expected": {"port": "Mix", "preferred": True}}, {"controller": "unknown"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.controller("midimix", **{**edit, **changes})
        self.assertEqual(self.host.midi.midimix.input_port_name, "Mix")
        self.assertEqual(self.opened, ["Mix"])

    def test_midi_setup_connects_unique_ports_and_does_not_take_controller_ports(self):
        ports = self.host.midi
        ports.preferred_midimix_ports["input"] = "Mix 21:0"
        self.names[:] = ["Keys", "Mix 31:0", "Same", "Same"]
        rows = {port["name"]: port for port in ports.generic_input_options()[0]}
        self.assertTrue(rows["Keys"]["can_connect"])
        self.assertEqual(rows["Mix 31:0"]["status"], "Reserved: MIDI Mix")
        self.assertEqual(rows["Same"]["status"], "Ambiguous")
        for name, message in (("Mix 31:0", "Reserved: MIDI Mix"), ("Same", "Ambiguous")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, message):
                ports.connect_generic_input(name)
        ports.connect_generic_input("Keys")
        self.assertEqual(self.opened, ["Keys"])
        self.assertEqual(ports.preferred_midimix_ports["input"], "Mix 21:0")
        self.assertEqual(ports.input_names, ["Keys"])

    @unittest.skipUnless(HAS_MIDO, "mido required for raw MIDI dispatch")
    def test_generic_ports_opened_during_monitoring_report_the_actual_input_name(self):
        self.names[:] = ["Stage Keys", "Pads"]
        self.engine.channel_map = {}
        self.engine.tracks = []
        ports = self.host.midi
        cursor = ports.monitor.open("terminal")
        for name in self.names:
            ports.connect_generic_input(name)
            self.send(name, [0x90, 60, 127])
        events = ports.monitor.read("terminal", cursor)["events"]
        self.assertEqual([(event["port"], event["track"]) for event in events],
                         [("Stage Keys", None), ("Pads", None)])

    def test_midi_setup_keeps_offline_inputs_visible_and_can_forget_them(self):
        ports = self.host.midi
        self.names[:] = ["Keys"]
        ports.open_input("Keys")
        self.names.clear()
        ports.check_generic_inputs()
        rows, _ = ports.generic_input_options()
        self.assertEqual([(row["name"], row["status"]) for row in rows], [("Keys", "Offline")])
        with patch("vcpi.midi_ports.list_midi_input_ports", side_effect=OSError("busy")):
            rows, error = ports.generic_input_options()
            self.assertTrue(rows[0]["saved"])
            self.assertEqual(error, "busy")
        ports.close_input("Keys")
        self.assertEqual(ports.generic_input_options()[0], [])

    def test_reassigning_controller_inputs_preserves_exact_pending_beatstep_selector(self):
        ports = self.host.midi
        ports.defer_beatstep("Controls 20:0")
        self.names[:] = ["Controls 31:0"]
        ports.open_input("Controls 31:0")
        self.assertEqual(ports.preferred_beatstep_input, "Controls 20:0")
        self.assertTrue(ports.beatstep_input_exact)
        self.names.append("Controls 20:0")
        ports.open_xonek2("input", "Controls 20:0")
        self.assertFalse(ports.preferred_beatstep_input)
        self.assertFalse(ports.beatstep_input_exact)
        ports.enable_discovery()
        self.assertIsNone(ports.beatstep.input_port_name)

    def test_xone_and_midi_mix_cannot_claim_each_others_inputs(self):
        self.names[:] = ["Controls 28:0", "Mix"]
        ports = self.host.midi
        ports.open_xonek2("input", "Controls 28:0")
        ports.open_mixer("input", "Mix")
        with self.assertRaisesRegex(ValueError, "Xone:K2"):
            ports.open_mixer("input", "Controls 28:0")
        with self.assertRaisesRegex(ValueError, "Xone:K2"):
            ports.open_mixer("input", "Controls 21:0", restoring=True)
        with self.assertRaisesRegex(ValueError, "Xone:K2"):
            ports.open_xonek2("input", "Mix")
        self.assertEqual(self.opened, self.names)
        self.assertEqual(ports.midimix.input_port_name, "Mix")
        self.assertEqual(ports.preferred_midimix_ports["input"], "Mix")
        self.assertEqual(ports.xonek2.input_port_name, "Controls 28:0")

    def test_midimix_excludes_generic_and_beatstep_in_both_directions(self):
        self.names[:] = ["Keys", "BeatStep Pro", "Mix 28:0"]
        ports = self.host.midi
        ports.open_input("Keys")
        ports.open_beatstep("BeatStep Pro")
        ports.open_mixer("input", "Mix 28:0")
        for name in ("Keys", "BeatStep Pro"):
            with self.assertRaisesRegex(ValueError, "MIDI Mix"):
                ports.open_mixer("input", name)
        for opener in (ports.open_input, ports.open_beatstep):
            with self.assertRaisesRegex(ValueError, "MIDI Mix"):
                opener("Mix 21:0", restoring=True)
        self.assertEqual(ports.midimix.input_port_name, "Mix 28:0")
        self.assertEqual(ports.beatstep.input_port_name, "BeatStep Pro")
        self.assertEqual(ports.input_names, ["Keys"])
        ports.close_beatstep()
        ports.defer_beatstep("Mix 28:0")
        ports.enable_discovery()
        self.assertIsNone(ports.beatstep.input_port_name)
        self.assertEqual(self.opened, self.names)

    def test_restore_reserves_renumbered_roles_before_automatic_discovery(self):
        self.names[:] = ["Old Controls", "BeatStep Pro 28:0", "BeatStep Pro 28:1"]
        ports = self.host.midi
        ports.open_beatstep("Old Controls")
        old = self.handles["Old Controls"]
        ports.enable_discovery()
        pending = ports.retire_for_restore({
            "beatstep_in": None, "midi_inputs": ["BeatStep Pro 21:0"],
        }, ())
        self.assertTrue(old.deleted)
        # A monitor pass can run before the first generic open.
        ports.discover_beatstep()
        self.assertEqual(ports.beatstep.input_port_name, "BeatStep Pro 28:1")
        for port in pending:
            ports.open_input(port, restoring=True)
        self.assertEqual(ports.input_names, ["BeatStep Pro 28:0"])

    def test_restore_retires_unavailable_replacements_but_keeps_overrides(self):
        self.names[:] = ["Keys", "Mix", "Pads", "Controls"]
        ports = self.host.midi
        ports.open_input("Keys")
        ports.open_mixer("input", "Mix")
        ports.open_beatstep("Pads")
        ports.open_xonek2("input", "Controls")
        pending = ports.retire_for_restore({
            "midi_inputs": [], "midi_mix_in": "Other Mix",
            "beatstep_in": "", "xonek2_in": "Other Controls",
        }, {"midi_input", "midimix_input", "beatstep_input"})
        self.assertEqual(pending, [])
        self.assertEqual(ports.input_names, ["Keys"])
        self.assertEqual(ports.midimix.input_port_name, "Mix")
        self.assertEqual(ports.beatstep.input_port_name, "Pads")
        self.assertIsNone(ports.xonek2.input_port_name)
        self.assertTrue(self.handles["Controls"].deleted)
        self.assertEqual(ports.preferred_xonek2_ports["input"], "Other Controls")

    def test_rejects_duplicate_partial_and_glob_names_without_opening_a_port(self):
        self.names[:] = ['Studio Keys', 'Studio Keys', 'Drums']
        self.assertIn('ambiguous', self.command('input').lower())
        for selector in ('"Studio Keys"', 'Studio', 'drums', '"D*"', '2'):
            with self.subTest(selector=selector):
                self.assertIn('Error:', self.command('generic ' + selector))
        self.assertFalse(self.opened)

    def test_only_restore_can_follow_a_unique_alsa_client_change(self):
        self.names[:] = ['Keys 31:0', 'Keys 31:1']
        self.assertIn('Error:', self.command('generic "Keys 20:1"'))
        self.host.midi.open_input('Keys 20:1', restoring=True)
        self.assertEqual(self.opened, ['Keys 31:1'])
        self.host.midi.close_input('Keys 31:1')
        # Even an exact old address can have been reassigned to the other box.
        self.names.append('Keys 20:1')
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            self.host.midi.open_input('Keys 20:1', restoring=True)
        self.assertEqual(self.opened, ['Keys 31:1'])

    def test_restore_cannot_merge_distinct_saved_inputs_into_one_alias(self):
        self.names[:] = ["Keys 31:0"]
        ports = self.host.midi
        pending = ports.retire_for_restore({"midi_inputs": ["Keys 20:0", "Keys 21:0"]}, ())
        ports.open_input(pending[0], restoring=True)
        with self.assertRaisesRegex(ValueError, "already selected"):
            ports.open_input(pending[1], restoring=True)
        self.assertEqual(ports.input_names, ["Keys 31:0"])
        self.assertEqual(ports.preferred_inputs, ["Keys 31:0", "Keys 21:0"])

        # A renumbered selector must not consume a later exact selection.
        ports.close_input("Keys 31:0")
        ports.select_inputs(["Keys 21:0", "Keys 31:0"])
        with self.assertRaisesRegex(ValueError, "already selected"):
            ports.open_input("Keys 21:0", restoring=True)
        ports.open_input("Keys 31:0", restoring=True)
        self.assertEqual(ports.preferred_inputs, ["Keys 21:0", "Keys 31:0"])
