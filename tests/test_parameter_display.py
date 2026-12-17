"""Cached parameter groups, explicit access, target selection, and presentation."""

import io
from types import SimpleNamespace
from typing import cast
import unittest
from unittest.mock import Mock

from rich.console import Console

from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.commands.cli import HostCLI
from vcpi.presentation.client_display import _get_table, display_response
from vcpi.host import VcpiCore
from vcpi.models import InstrumentTrack, TrackFocus


class ParameterDisplayTests(unittest.TestCase):
    instrument: PluginSnapshot
    effect: PluginSnapshot
    master: PluginSnapshot
    output: io.StringIO
    cli: HostCLI

    def setUp(self):
        self.instrument = PluginSnapshot(1, parameters={
            "cutoff": ParameterSnapshot(label="Cutoff", units="Hz", range=(20.0, 20000.0)),
            "manual": ParameterSnapshot(label="Manual control"),
            "mode": ParameterSnapshot(kind="enum", valid_values=("Quiet Mode", "Loud Mode")),
            "midi_depth": ParameterSnapshot(label="MIDI CC depth"),
            "custom": ParameterSnapshot(label="MIDI CC 0|1 depth"),
            "midi_cc_0_1": ParameterSnapshot(label="MIDI CC 0|1"),
            "midi_cc_15_129": ParameterSnapshot(label="MIDI CC 15|129"),
        }, values={"cutoff": 1200.0, "manual": 0.5, "mode": "Quiet Mode",
                   "midi_depth": 0.2, "custom": 0.3,
                   "midi_cc_0_1": 0.0, "midi_cc_15_129": 0.0})
        self.effect = PluginSnapshot(2, parameters={"mix": ParameterSnapshot()},
                                     values={"mix": 0.25})
        self.master = PluginSnapshot(3, parameters={"gain": ParameterSnapshot()},
                                     values={"gain": 0.75})
        track = InstrumentTrack("Synth", "", self.instrument, effects=[self.effect],
                                source_type="vcv")
        engine = SimpleNamespace(tracks=[track, None], master_effects=[self.master, self.effect],
                                 master_gain=0.4, channel_map={9: 0})
        host = SimpleNamespace(track_focus=TrackFocus(), engine=engine,
                               outputs=SimpleNamespace(input_preference=lambda index: None,
                                                       output_preference=lambda target: None))
        self.output = io.StringIO()
        self.cli = HostCLI(cast(VcpiCore, cast(object, host)), stdout=self.output, owns_host=False)

    def execute(self, command: str) -> str:
        self.output.seek(0)
        self.output.truncate()
        self.cli.onecmd(command)
        return self.output.getvalue()

    def test_listing_preserves_controls_units_and_choices_but_hides_helpers(self):
        text = self.execute("get 1")
        for name in ("cutoff", "manual", "mode", "midi_depth", "custom"):
            self.assertIn(name, text)
        self.assertIn("1200.0 Hz", text)
        self.assertIn("range 20 .. 2e+04", text)
        self.assertIn("choices Quiet Mode, Loud Mode", text)
        self.assertNotIn("midi_cc_0_1", text)
        self.assertNotIn("midi_cc_15_129", text)
        self.assertIn("midi_cc_0_1", self.instrument.parameters)
        self.assertEqual(self.instrument.values["midi_cc_0_1"], 0.0)

    def test_distinct_instrument_track_effect_and_master_targets(self):
        for command, expected, absent in (
            ("get 1 cutoff", "cutoff = 1200.0 Hz", "mode ="),
            ("get 1 fx 1", "mix = 0.25", "cutoff ="),
            ("get 1 fx 1 mix", "mix = 0.25", "gain ="),
            ("get master 1", "  gain = 0.75", ".gain ="),
            ("get master gain", "gain = 0.75", "mix ="),
            ("get master 2", "mix = 0.25", "gain ="),
            ("get master 2 mix", "mix = 0.25", "gain ="),
        ):
            with self.subTest(command=command):
                text = self.execute(command)
                self.assertIn(expected, text)
                self.assertNotIn(absent, text)
        text = self.execute("get master")
        self.assertEqual(self.parameter_names(text), [".gain", ".out", "gain"])
        self.assertIn("  .gain = 0.4", text)
        self.assertIn("  gain = 0.75", text)

    def test_every_source_type_keeps_mixer_gain_separate_from_plugin_gain(self):
        track = self.cli.host.engine.tracks[0]
        self.instrument.parameters["gain"] = ParameterSnapshot()
        self.instrument.values["gain"] = 0.3
        track.gain = 0.75
        track.eq_low, track.eq_mid, track.eq_high = -5.0, 0.0, 2.0
        track.muted, track.solo = True, False
        for source in ("vcv", "pd", "deck"):
            with self.subTest(source=source):
                track.source_type = source
                text = self.execute("get 1")
                for row in ("gain = 0.3", ".gain = 0.75", ".low = -5.0 dB",
                            ".mid = 0.0 dB", ".high = 2.0 dB",
                            ".mute = on", ".solo = off"):
                    self.assertIn(f"  {row}", text)
                self.assertIn("  gain = 0.3", self.execute("get 1 gain"))
                self.assertIn("  .gain = 0.75", self.execute("get 1 .gain"))

    def test_track_focus_shows_the_shared_selection_even_on_empty_tracks(self):
        self.assertIn("  .focus = on", self.execute("get 1").split("Mixer:\n", 1)[1])
        self.assertEqual(self.execute("set 2 .focus on"), "  .focus = on\n")
        self.assertEqual(self.execute("focus"), "Focused track: 2\n")
        self.assertIn("  .focus = off", self.execute("get 1").split("Mixer:\n", 1)[1])
        self.assertIn("  .focus = on", self.execute("get 2 .focus"))
        for command in ("set 2 .focus off", "set 2 .focus", "set 2 .focus on extra",
                        "get 2 .focus extra", "set 17 .focus on", "get master .focus",
                        "set master .focus on", "get 1 fx 1 .focus",
                        "get focus", "set focus 1"):
            with self.subTest(command=command):
                self.assertTrue(self.execute(command).startswith("Error:"))
                self.assertEqual(self.execute("focus"), "Focused track: 2\n")
        self.assertEqual(self.execute("focus 1"), "Focused track: 1\n")
        self.assertIn("  .focus = on", self.execute("get 1 .focus"))
        self.assertIn("  .focus = off", self.execute("get 2 .focus"))

    def test_empty_track_lists_only_focus_and_assignments(self):
        for command in ("get 2", "get 2 --all"):
            with self.subTest(command=command):
                text = self.execute(command)
                self.assertIn("Mixer:", text)
                self.assertEqual(self.parameter_names(text), [".focus", ".midi_in", ".in", ".out"])

    def test_invalid_reads_never_fall_back_to_a_different_target(self):
        for command in ("get", "get 0", "get 2 --controls", "get 1 fx", "get 1 fx 0",
                        "get 1 fx 2", "get master 0", "get master -1",
                        "get master 3", "get 1 missing", "get 1 cutoff extra",
                        'get 1 "unterminated'):
            with self.subTest(command=command):
                text = self.execute(command)
                self.assertTrue(text.startswith("Error:"), text)
                self.assertNotIn("cutoff =", text)

    def test_helper_only_and_empty_plugins_have_no_visible_parameters(self):
        self.effect.parameters = {
            "midi_cc_0_1": ParameterSnapshot(label="MIDI CC 0|1")}
        self.effect.values = {"midi_cc_0_1": 0.5}
        self.assertIn("No parameters", self.execute("get 1 fx 1"))
        self.effect.parameters.clear()
        self.effect.values.clear()
        self.assertIn("No parameters", self.execute("get 1 fx 1"))

    def group_instrument(self):
        self.instrument.name = "plugdata"
        self.instrument.manufacturer_name = "plugdata"
        self.instrument.parameters.update({
            "volume": ParameterSnapshot(label="Volume", is_automatable=False),
            "bypass": ParameterSnapshot(label="Bypass", kind="bool"),
            "program": ParameterSnapshot(label="Program", kind="enum",
                                         valid_values=("Default", "Alternate")),
            "disabled_param": ParameterSnapshot(label="(DISABLED) Param 1"),
        })
        self.instrument.values.update({
            "volume": 0.0, "bypass": False, "program": "Default", "disabled_param": 0.0,
        })

    @staticmethod
    def parameter_names(text):
        return [line[2:].split(" = ", 1)[0] for line in text.splitlines()
                if line.startswith("  ") and " = " in line]

    def test_group_listings_and_exact_reads_preserve_raw_state(self):
        self.group_instrument()
        self.instrument.native_state = b"native plugin chunk"
        parameters = dict(self.instrument.parameters)
        values = dict(self.instrument.values)
        expected = {
            "controls": ["cutoff", "manual", "mode", "midi_depth", "custom", "volume"],
            "settings": ["bypass", "program"],
            "midi": ["midi_cc_0_1", "midi_cc_15_129"],
            "unused": ["disabled_param"],
        }
        bare = self.execute("get 1")
        self.assertEqual(self.parameter_names(bare)[:len(expected["controls"])], expected["controls"])
        self.assertIn(".delay = 0.0 ms", bare.split("Mixer:\n", 1)[1])
        self.assertLess(bare.index("Source controls:"), bare.index("Mixer:"))
        self.assertNotIn("Focus:", bare)
        for group, names in expected.items():
            with self.subTest(group=group):
                text = self.execute(f"get 1 --{group}")
                self.assertEqual(self.parameter_names(text), names)
                self.assertFalse(any(line.endswith(":") for line in text.splitlines()))
                for name in names:
                    self.assertEqual(self.parameter_names(self.execute(f"get 1 {name}")), [name])
        text = self.execute("get 1 --all")
        sections = {}
        for line in text.splitlines():
            if not line.startswith("  "):
                section = sections.setdefault(line, [])
            elif " = " in line:
                section.append(line[2:].split(" = ", 1)[0])
        self.assertEqual(list(sections), ["Plugin settings:", "MIDI parameters:",
                                          "Unused parameters:", "Controls:", "Mixer:"])
        self.assertIn(".delay", sections.pop("Mixer:"))
        self.assertEqual(sections, {
            "Controls:": expected["controls"], "Plugin settings:": expected["settings"],
            "MIDI parameters:": expected["midi"], "Unused parameters:": expected["unused"],
        })
        self.assertEqual(self.instrument.parameters, parameters)
        self.assertEqual(self.instrument.values, values)
        self.assertEqual(self.instrument.native_state, b"native plugin chunk")

    def test_groups_work_for_track_and_master_effect_targets(self):
        self.effect.parameters["midi"] = ParameterSnapshot(label="MIDI CC 0|1")
        self.effect.values["midi"] = 0.5
        for target in ("1 fx 1", "master 2"):
            with self.subTest(target=target):
                self.assertEqual(self.parameter_names(self.execute(f"get {target}")), ["mix"])
                self.assertEqual(self.parameter_names(
                    self.execute(f"get {target} --midi")), ["midi"])
                self.assertEqual(self.parameter_names(self.execute(f"get {target} midi")), ["midi"])
        self.assertEqual(self.parameter_names(self.execute("get master --controls")), ["gain"])

    def test_cardinal_listing_separates_midi_and_window_settings_from_cv_controls(self):
        self.effect.name = "Cardinal"
        self.effect.manufacturer_name = "DISTRHO"
        self.effect.parameters = {
            "midi_ch_1_cc_0": ParameterSnapshot(label="MIDI Ch 1 CC 0"),
            "parameter_1": ParameterSnapshot(label="Parameter 1", is_automatable=False),
            "parameter_24": ParameterSnapshot(label="Parameter 24"),
            "midi_ch_16_cc_129": ParameterSnapshot(label="MIDI Ch 16 CC 129"),
            "show_tooltips": ParameterSnapshot(label="Show tooltips", kind="bool"),
            "midi_ch_17_cc_0": ParameterSnapshot(label="MIDI Ch 17 CC 0"),
        }
        self.effect.values = {name: 0.0 for name in self.effect.parameters}
        self.assertEqual(self.parameter_names(self.execute("get 1 fx 1")),
                         ["parameter_1", "parameter_24", "midi_ch_17_cc_0"])
        self.assertEqual(self.parameter_names(self.execute("get 1 fx 1 --settings")),
                         ["show_tooltips"])
        self.assertEqual(self.parameter_names(self.execute("get 1 fx 1 --midi")),
                         ["midi_ch_1_cc_0", "midi_ch_16_cc_129"])
        self.assertEqual(self.parameter_names(self.execute("get 1 fx 1 midi_ch_1_cc_0")),
                         ["midi_ch_1_cc_0"])

    def test_listing_flags_reject_combinations_names_and_unknown_options(self):
        for target in ("1", "1 fx 1", "master", "master 1"):
            for arguments in ("--group", "--group settings", "--unknown",
                              "--settings extra", "--controls cutoff", "cutoff --controls",
                              "--all --midi", "--settings --settings"):
                with self.subTest(target=target, arguments=arguments):
                    text = self.execute(f"get {target} {arguments}")
                    self.assertTrue(text.startswith("Error:"), text)
                    self.assertEqual(self.parameter_names(text), [])

    def test_unused_slots_are_rejected_before_set_but_other_groups_remain_writable(self):
        self.group_instrument()
        setter = Mock(return_value=0.0)
        self.cli.host.engine.set_parameter = setter
        self.cli.host.engine.master_effects[0] = self.instrument
        self.cli.host.engine.tracks[0].effects[0] = self.instrument
        for target in ("1", "1 fx 1", "master 1"):
            with self.subTest(target=target):
                text = self.execute(f"set {target} disabled_param 0.5")
                self.assertTrue(text.startswith("Error:"), text)
                self.assertIn("disabled_param", text)
                setter.assert_not_called()
        for name, value, applied in (("volume", "0", 0.0), ("bypass", "true", True),
                                     ("program", "Alternate", "Alternate"),
                                     ("midi_cc_0_1", "0.5", 0.5)):
            with self.subTest(name=name):
                text = self.execute(f"set 1 {name} {value}")
                self.assertFalse(text.startswith("Error:"), text)
                setter.assert_called_once_with(0, name, applied, fx_index=None)
                setter.reset_mock()

    def test_grouped_response_remains_a_rich_table_including_empty_groups(self):
        self.group_instrument()
        lines = self.execute("get 1 --all").splitlines()
        table = _get_table(lines, 140)
        self.assertIsNotNone(table)
        rendered = io.StringIO()
        display_response(Console(file=rendered, width=140, color_system=None),
                         "get 1 --all", lines)
        text = rendered.getvalue()
        headings = ("Plugin settings:", "MIDI parameters:", "Unused parameters:", "Controls:", "Mixer:")
        self.assertEqual(sorted(headings, key=text.index), list(headings))
        for name in (".gain", ".delay", ".focus"):
            self.assertIn(name, text)
        self.assertRegex(rendered.getvalue(), r"\.midi_in\s+10\b")
        self.assertIn("Range / choices", rendered.getvalue())
        lines = self.execute("get master --all").splitlines()
        table = _get_table(lines, 140)
        self.assertIsNotNone(table)
        self.assertEqual(self.parameter_names("\n".join(lines)), [".gain", ".out", "gain"])
        rendered = io.StringIO()
        display_response(Console(file=rendered, width=140, color_system=None), "get master --all", lines)
        self.assertIn(".out", rendered.getvalue())
        self.assertEqual(rendered.getvalue().count("No parameters"), 3)
        self.assertIsNone(_get_table(["Controls:", "Error: failed"], 140))

    def test_numeric_bars_use_the_displayed_range_and_leave_choices_alone(self):
        cases = (
            ("cutoff", "880.0 Hz", "20 .. 2e+04", "#" + "-" * 19),
            ("resonance", "0.3", "0 .. 1", "#" * 6 + "-" * 14),
            ("attack", "50.0 ms", "0 .. 5000", "-" * 20),
            ("cut", "-9 dB", "-24 .. 6", "#" * 10 + "-" * 10),
            ("min", "-24 dB", "-24 .. 6", "-" * 20),
            ("max", "6 dB", "-24 .. 6", "#" * 20),
            ("below", "-1", "0 .. 1", "-" * 20),
            ("above", "2", "0 .. 1", "#" * 20),
            ("fixed", "1", "1 .. 1", None),
            ("reversed", "1", "2 .. 0", None),
            ("unknown", "???", "0 .. 1", None),
            ("invalid", "nan", "0 .. 1", None),
            ("unbounded", "0", "0 .. inf", None),
        )
        lines = [f"  {name} = {value}  (range {bounds})" for name, value, bounds, _ in cases]
        lines += ["  choice = 1  (choices 0, 1)", "  manual = 0.5"]
        rendered = io.StringIO()
        display_response(Console(file=rendered, width=80, color_system=None), "get 1", lines)
        rows = {line.split()[0]: line for line in rendered.getvalue().splitlines() if line.strip()}
        for name, value, bounds, bar in cases:
            with self.subTest(parameter=name):
                row = rows[name]
                self.assertIn(value, row)
                self.assertIn(bounds, row)
                if bar is None:
                    self.assertNotIn("[", row)
                else:
                    self.assertIn(f"[{bar}] {value}", row)
        self.assertNotIn("[", rows["choice"])
        self.assertNotIn("[", rows["manual"])

    def test_empty_parameter_value_preserves_following_parameters(self):
        self.instrument.values["mode"] = ""
        rendered = io.StringIO()
        display_response(Console(file=rendered, width=140, color_system=None),
                         "get 1", self.execute("get 1").splitlines())
        text = rendered.getvalue()
        self.assertIn("mode", text)
        self.assertIn("cutoff", text)
        self.assertIn("1200.0 Hz", text)
        self.assertIn("midi_depth", text)
        self.assertIn("Source controls:", text)
        self.assertIn("Mixer:", text)

    def test_rich_response_quotes_external_controls_before_adding_styles(self):
        rendered = io.StringIO()
        console = Console(file=rendered, width=140, force_terminal=True, color_system="standard", no_color=False)
        display_response(console, "get 1", ["  Synth\x1b = on  (choices off, on, Test\x07)"])
        display_response(console, "status", ["+----+", "| Device\x08 : Café\x9b |", "+----+"])
        display_response(console, "set", ["Error: failed\r[bold]"])
        text = rendered.getvalue()
        for literal in (r"Synth\x1b", r"Test\x07", r"Device\x08", r"Café\x9b", r"failed\r[bold]"):
            self.assertIn(literal, text)
        self.assertIn("\x1b[32mon\x1b[0m", text)

    def test_interactive_switch_colors_match_across_command_output(self):
        self.instrument.parameters.update(
            enabled=ParameterSnapshot(kind="bool"),
            switch=ParameterSnapshot(kind="enum", valid_values=("0", "1")),
            count=ParameterSnapshot(kind="int", range=(0, 9)),
            length=ParameterSnapshot(kind="enum", valid_values=("1/2", "1", "2")),
        )
        self.instrument.values.update(enabled=True, switch="0", count=1, length="1")
        cases = (
            ("get 1", self.execute("get 1").splitlines(), (("True", 32), ("off", 31), ("0", 31), ("1", 32))),
            ("set 1 switch 1", ["  switch = 1"], (("1", 32),)),
            ("set 1 switch 0", ["  switch = 0"], (("0", 31),)),
            ("set 1 switch nope", ["Error: invalid value", "Usage: set <track> <name> <value>", "Choose on or off"],
             (("on", 32), ("off", 31))),
            ("debug", ["  Debug logging: off (log level: INFO)"], (("off", 31),)),
            ("status", ["+----+", "| Flag : false |", "| Callbacks : 0 |", "+----+"], (("false", 31),)),
            ("help debug", ["Usage: debug [on|off]", "Booleans: true/false"], (("on", 32), ("false", 31))),
        )
        for command, lines, values in cases:
            with self.subTest(command=command):
                rendered = io.StringIO()
                console = Console(file=rendered, width=140, force_terminal=True, color_system="standard",
                                  no_color=False)
                display_response(console, command, lines)
                for value, color in values:
                    self.assertIn(f"\x1b[{color}m{value}\x1b[0m", rendered.getvalue())
        rendered = io.StringIO()
        console = Console(file=rendered, width=140, force_terminal=True, color_system="standard",
                          no_color=False)
        display_response(console, "get 1 count", self.execute("get 1 count").splitlines())
        display_response(console, "get 1 length", self.execute("get 1 length").splitlines())
        display_response(console, "focus", ["  Focus on track 1: /music/off.wav [bold]"])
        text = rendered.getvalue()
        self.assertNotIn("\x1b[32m", text)
        self.assertNotIn("\x1b[31m", text)
        self.assertIn("Focus on track 1: /music/off.wav [bold]", text)



if __name__ == "__main__":
    unittest.main()
