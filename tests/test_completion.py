"""Shared completion choices, insertion spans, dynamic snapshots, and safety."""

import copy
import io
from pathlib import Path
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.commands import assets
from vcpi.commands.cli import HostCLI
from vcpi.commands.completion import complete_line
from vcpi.commands.context import parse_named_source
from vcpi.commands.parameters import parameter_target
from vcpi.models import NUM_TRACKS
from vcpi.sequencer import NUM_SEQ_BANKS


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.instrument = PluginSnapshot(1, parameters={
            "cutoff": ParameterSnapshot(kind="float"),
            "bypass": ParameterSnapshot(kind="bool"),
            "mode": ParameterSnapshot(kind="enum", valid_values=(
                "Quiet Mode", "Loud Mode", "Player's Choice", 'Say "hello"')),
            "display mode": ParameterSnapshot(kind="bool"),
            "midi_cc_0_1": ParameterSnapshot(label="MIDI CC 0|1"),
        }, values={"cutoff": 1000.0, "bypass": False, "mode": "Quiet Mode"})
        self.effect = PluginSnapshot(2, parameters={"mix": ParameterSnapshot()})
        self.master = PluginSnapshot(3, parameters={"enabled": ParameterSnapshot(kind="bool")})
        self.track = SimpleNamespace(plugin=self.instrument, effects=[self.effect], source_type="pd")
        self.forbidden = Mock(side_effect=AssertionError("completion requested live state or mutation"))
        self.engine = SimpleNamespace(
            tracks=[self.track] + [None] * (NUM_TRACKS - 1),
            master_effects=[self.master, self.effect],
            channel_map={},
            running=True, audio_output_index=0, audio_output_name="Master",
            audio_devices=[
                {"name": "USB In", "max_input_channels": 4, "max_output_channels": 0,
                 "selector": "USB In", "hostapi_name": "ALSA"},
                {"name": "Mono", "max_input_channels": 1, "max_output_channels": 0,
                 "selector": "Mono", "hostapi_name": "ALSA"},
                {"name": "Output With Spaces", "max_input_channels": 0, "max_output_channels": 2,
                 "selector": "Output With Spaces", "hostapi_name": "ALSA"},
            ], request=self.forbidden, set_parameter=self.forbidden,
            start=self.forbidden, stop=self.forbidden,
        )
        self.host = SimpleNamespace(
            engine=self.engine, midi=SimpleNamespace(input_names=["Open A", "Open B"],
                                                  open_input=self.forbidden, close_input=self.forbidden),
            outputs=SimpleNamespace(devices=lambda direction: [
                entry for entry in self.engine.audio_devices if entry[f"max_{direction}_channels"]
            ], set_input=self.forbidden, set_output=self.forbidden),
            load_vcv_patch=self.forbidden, load_pd_patch=self.forbidden, load_effect=self.forbidden,
        )
        self.cli = HostCLI(self.host, stdout=io.StringIO(), owns_host=False)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        for name in ("vst", "patches", ".config/vcpi/sessions"):
            (root / name).mkdir(parents=True)
        for name in ("Surge XT", "Basic", "Player's Synth"):
            (root / "vst" / f"{name}.vst3").mkdir()
        for name in ("Bass", "Bad Patch"):
            (root / "patches" / f"{name}.vcv").touch()
        for name in ("Warm Pad", "Player's Lead"):
            (root / "patches" / f"{name}.pd").touch()
        (root / "patches" / "nested").mkdir()
        (root / "patches" / "nested" / "Bass.pd").touch()
        for name in ("Live Set", "Studio"):
            (root / ".config/vcpi/sessions" / f"{name}.json").write_text("{}")
        self.root = root
        environment = patch.dict("os.environ", HOME=str(root))
        environment.start()
        self.addCleanup(environment.stop)
        for method, value in (
                ("vst_search_dirs", [root / "vst"]),
                ("patches_root", root / "patches")):
            patcher = patch.object(assets, method, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def matches(self, before):
        result = complete_line(self.cli, before)
        self.assertEqual(set(result), {"start_position", "matches"})
        self.assertIsInstance(result["start_position"], int)
        self.assertLessEqual(result["start_position"], 0)
        self.assertGreaterEqual(result["start_position"], -len(before))
        for value in result["matches"]:
            self.assertFalse(value.endswith(" "))
            self.assertFalse(any(ord(char) < 32 or ord(char) == 127 for char in value))
        return result["matches"]

    def inserted(self, before, match):
        result = complete_line(self.cli, before)
        self.assertIn(match, result["matches"])
        return before[:len(before) + result["start_position"]] + match

    def test_root_help_and_whitespace_boundaries(self):
        self.assertIn("status", self.matches(""))
        self.assertEqual(self.matches("sta"), ["status"])
        self.assertEqual(self.inserted("  sta", "status"), "  status")
        self.assertIn("track", self.matches("help "))
        self.assertEqual(self.matches("help aud"), ["audio"])
        self.assertNotIn("info", self.matches(""))
        self.assertNotIn("info", self.matches("help "))
        self.assertEqual(self.matches("info "), [])
        self.assertIn("master", self.matches("  get\t"))
        self.assertEqual(self.matches("foc"), ["focus"])
        self.assertEqual(self.matches("help foc"), ["focus"])
        self.assertEqual(self.matches("scr"), ["screen"])
        self.assertEqual(self.matches("help scr"), ["screen"])
        for before in ("deps", "about", "gain", "solo", "mute", "midimix", "beatstep", "tempo", "transport"):
            self.assertNotIn(before, self.matches(""))
            self.assertNotIn(before, self.matches("help "))
        for before in ("unknown ", "status ",
                       "set master .out off ", "audio input ", "audio output ", "screen mixer ",
                       "debug on ", "mute 1 on ", "solo 1 off ", "note 1 ",
                       "gain master ", "clock 12", "clock 128 ", "clock stop ",
                       "ableton cut ", "ableton link "):
            with self.subTest(before=before):
                self.assertEqual(self.matches(before), [])

    def test_track_targets_list_names_before_tracks_in_numeric_order(self):
        tracks = [str(i) for i in range(1, NUM_TRACKS + 1)]
        for before, names in (("show ", ["all", "audio", "master", "midi"]),
                              ("track ", ["master"]), ("focus ", []), ("note ", []),
                              ("get ", ["cue", "master"]), ("set ", ["cue", "master"]),
                              ("seq cut ", []), ("seq link 16 ", [])):
            with self.subTest(before=before):
                self.assertEqual(self.matches(before), [*names, *tracks])
                self.assertEqual(self.matches(before + "1"),
                                 [track for track in tracks if track.startswith("1")])

    def test_sequencer_banks_are_ordered_numerically(self):
        banks = [str(i) for i in range(1, NUM_SEQ_BANKS + 1)]
        self.assertEqual(self.matches("seq "), ["clear", "cut", "link", *banks])
        for before in ("seq link ", "seq clear "):
            self.assertEqual(self.matches(before), banks, before)

    def test_finite_command_branches(self):
        for before, expected in (
                ("audio ", {"input", "output"}),
                ("help audio ", {"input", "output"}),
                ("set cue .out ", {"'Output With Spaces'", "off"}),
                ("set cue .enabled ", {"on", "off"}),
                ("midi ", {"input", "output", "generic", "beatstep", "midimix", "xonek2"}),
                ("midi midimix ", {"input", "leds"}),
                ("midi xonek2 ", {"input", "leds"}),
                ("midi input ", set()),
                ("midi output ", set()),
                ("clock ", {"source", "start", "stop", "continue", "align"}),
                ("clock source ", {"auto", "internal", "link", "beatstep"}),
                ("help clock ", {"source", "start", "stop", "continue", "align"}),
                ("ableton ", {"link", "cut"}),
                ("debug ", {"on", "off"}),
                ("screen ", {"overview", "decks", "mixer", "playlist", "track", "session", "signal", "auto", "follow"}),
                ("screen de", {"decks"}),
                ("screen au", {"auto"}),
                ("screen fo", {"follow"}),
                ("track master ", {"fx"}),
                ("track 16 ", {"deck", "loop", "vcv", "pd", "fx", "clear"}),
                ("rec ", {"status"})):
            self.assertEqual(set(self.matches(before)), expected)
        for before in ("midi link ", "midi cut ", "midi output generic ", "seq link 0 ",
                       "seq link 17 ", "track 17 ", "track master clear ",
                       "track 1 clear ", "get 0 ", "set 17 ", "show 1 nonsense "):
            self.assertEqual(self.matches(before), [], before)

    def test_last_track_parameters_and_effects_complete_from_cached_state(self):
        self.engine.tracks[15] = self.track
        for before in ("get 16 ", "set 16 "):
            self.assertIn("cutoff", self.matches(before))
        for before in ("show 16 fx ", "get 16 fx ", "set 16 fx ", "track 16 fx clear "):
            self.assertEqual(self.matches(before), ["1"])

    def test_device_names_insert_as_single_arguments_and_follow_snapshot(self):
        inserted = self.inserted('set master .out "Output', "'Output With Spaces'")
        self.assertEqual(shlex.split(inserted), ["set", "master", ".out", "Output With Spaces"])
        self.assertEqual(set(self.matches('set 16 .out "Output With Spaces" ')), {"1", "2"})
        self.engine.audio_devices[:] = [
            {"name": "New output", "max_output_channels": 4,
             "selector": "New output", "hostapi_name": "ALSA"}]
        self.assertEqual(self.matches("set master .out Output"), [])
        self.assertEqual(shlex.split(self.inserted("set master .out New", "'New output'")),
                         ["set", "master", ".out", "New output"])
        self.assertIn("'New output'", self.matches("set cue .out "))
        self.assertEqual(set(self.matches('set cue .out "New output" 3 ')), {"1", "2", "4"})
        self.assertEqual(set(self.matches('set 1 .out "ALSA::New output" ')), {"1", "2", "3", "4"})
        self.assertEqual(self.matches('set cue .out "New output" 3 4 '), [])

    def test_multichannel_audio_routes_sort_both_channel_choices_numerically(self):
        self.engine.audio_devices[0]["max_input_channels"] = 12
        self.engine.audio_devices[2]["max_output_channels"] = 12
        channels = [str(i) for i in range(1, 13)]
        for before in ('set 1 .in "USB In" ', 'set cue .out "Output With Spaces" '):
            with self.subTest(before=before):
                self.assertEqual(self.matches(before), channels)
                self.assertEqual(self.matches(before + "9 "), [ch for ch in channels if ch != "9"])

    def test_input_completion_uses_only_selectable_stereo_capture_channels(self):
        self.assertEqual(set(self.matches("set 16 .in ")), {"'USB In'", "off"})
        self.assertEqual(shlex.split(self.inserted('set 1 .in "USB', "'USB In'")),
                         ["set", "1", ".in", "USB In"])
        self.assertEqual(set(self.matches('set 1 .in "USB In" ')), {"1", "2", "3", "4"})
        self.assertEqual(set(self.matches('set 1 .in "ALSA::USB In" 4 ')), {"1", "2", "3"})
        for before in ('set 1 .in "USB In" 5 ', 'set 1 .in "USB In" 3 4 ', "set 1 .in Mono ",
                       "set 1 .in off ", "get 1 .in ", "set cue .in ", "set master .in "):
            self.assertEqual(self.matches(before), [], before)

    def test_port_names_and_open_generic_inputs_complete_by_role(self):
        with patch("vcpi.midi.list_midi_input_ports", return_value=["Input A", "Input B"]) as inputs, \
                patch("vcpi.midi.list_midi_output_ports", return_value=["Output Device"]):
            for before in ("midi generic In", "midi midimix input 'In",
                           "midi beatstep In", "midi xonek2 input In"):
                inserted = self.inserted(before, "'Input A'")
                self.assertEqual(shlex.split(inserted)[-1], "Input A")
            for role in ("midimix", "xonek2"):
                before = f'midi {role} leds "Out'
                self.assertEqual(shlex.split(self.inserted(before, "'Output Device'"))[-1], "Output Device")
                self.assertNotIn("'Input A'", self.matches(f"midi {role} leds "))
                self.assertNotIn("'Output Device'", self.matches(f"midi {role} input "))
            self.assertEqual(self.matches("midi generic stop "), ["'Open A'", "'Open B'"])
            inputs.return_value = ["Replacement"]
            self.assertEqual(self.matches("midi generic In"), [])
            self.host.midi.input_names.pop()
            self.assertEqual(self.matches("midi generic stop "), ["'Open A'"])

    def test_unavailable_hardware_keeps_non_hardware_midi_choices(self):
        with patch("vcpi.midi.list_midi_input_ports", side_effect=RuntimeError("no sequencer")), \
                patch("vcpi.midi.list_midi_output_ports", side_effect=RuntimeError("no sequencer")):
            for branch in ("generic", "beatstep", "midimix input", "midimix leds", "xonek2 input", "xonek2 leds"):
                self.assertEqual(self.matches(f"midi {branch} "), ["stop"])
            self.assertEqual(self.matches("midi generic 0"), [])
            self.assertEqual(self.matches("midi generic stop "), ["'Open A'", "'Open B'"])

    def test_effect_indexes_follow_loaded_chains_only(self):
        for before in ("show master fx ", "get master 2", "track master fx clear "):
            expected = ["2"] if before.endswith("2") else ["1", "2"]
            self.assertEqual(self.matches(before), expected)
        for before in ("show 1 fx ", "get 1 fx ", "set 1 fx ", "track 1 fx clear "):
            self.assertEqual(self.matches(before), ["1"])
        self.assertEqual(self.matches("show master fx 2"), ["2"])
        for before in ("show 1 ", "show master "):
            self.assertEqual(self.matches(before), ["fx"])
        self.assertEqual(set(self.matches("show midi ")), {"midimix", "beatstep", "xonek2"})
        for before in ("show 2 ", "show 9 ", "show 16 ", "show all ", "show audio ",
                       "show 1 fx 1 ", "show master fx 2 ", "show controls ",
                       "show midi midimix ", "show midi beatstep ", "show midi xonek2 "):
            self.assertEqual(self.matches(before), [], before)
        for before in ("show browse ", "show explore ", "show 0 ", "show 17 ", "show master 1 ",
                       "show 1 fx 0", "show master fx 3", "show 1 fx -1",
                       "show 1 fx 1 --details ", "show --details 1 ", "show midi --details "):
            self.assertEqual(self.matches(before), [], before)
        self.assertNotIn("browse", self.matches("show "))
        self.track.effects.clear()
        self.engine.master_effects.pop()
        self.assertEqual(self.matches("show 1 "), [])
        self.assertEqual(self.matches("show 1 fx "), [])
        self.assertEqual(self.matches("track 1 fx clear "), [])
        self.assertEqual(self.matches("show master fx "), ["1"])
        self.assertEqual(self.matches("set master "), [".gain", ".out", ".out_delay", "1"])
        for before in ("show 1 fx 1 ", "set 1 fx 1 ", "get master 2 "):
            self.assertEqual(self.matches(before), [])
        self.engine.master_effects.clear()
        self.assertEqual(self.matches("show master "), [])
        self.assertEqual(self.matches("show master fx "), [])

    def test_double_digit_fx_slots_follow_named_options_in_numeric_order(self):
        self.track.effects *= 12
        self.engine.master_effects *= 6
        slots = [str(i) for i in range(1, 13)]
        for before in ("show master fx ", "show 1 fx ", "get 1 fx ", "set 1 fx ",
                       "track 1 fx clear ", "track master fx clear "):
            self.assertEqual(self.matches(before), slots, before)
        controls = [".gain", ".out", ".out_delay"]
        self.assertEqual(self.matches("set master "), [*controls, *slots])
        self.assertEqual(self.matches("get master "),
                         ["--all", "--controls", "--midi", "--settings", "--unused",
                          *controls, "enabled", *slots])

    def test_show_playlist_completion_is_deck_only(self):
        self.assertEqual(self.matches("show 1 pl"), [])
        self.track.source_type = "deck"
        self.assertEqual(set(self.matches("show 1 ")), {"fx", "playlist"})
        self.assertEqual(self.inserted("show 1 pl", "playlist"), "show 1 playlist")
        self.assertEqual(self.matches("show 1 playlist "), [])

    def test_built_in_completion_keeps_mixer_focus_and_plugins_distinct(self):
        mixer = {".gain", ".low", ".mid", ".high", ".mute", ".solo", ".delay"}
        for command in ("get", "set"):
            track_settings = {".focus", ".midi_in", ".in", ".out", ".out_delay"}
            self.assertEqual(set(self.matches(f"{command} cue .")),
                             {".out", ".out_delay", ".enabled", ".level", ".mix"})
            self.assertEqual(set(self.matches(f"{command} 1 .")), mixer | track_settings)
            self.assertEqual(set(self.matches(f"{command} 2 .")), track_settings)
            self.assertEqual(self.matches(f"{command} 1 fx 1 ."), [])
            self.assertEqual(self.matches(f"{command} master 1 ."), [])
        self.assertEqual(self.matches("get 2 --"), ["--all"])
        self.assertEqual(self.matches("set master "), [".gain", ".out", ".out_delay", "1", "2"])
        self.engine.master_effects.clear()
        self.assertEqual(self.matches("get master "), ["--all", ".gain", ".out", ".out_delay"])
        self.assertEqual(self.matches("set master "), [".gain", ".out", ".out_delay"])
        self.assertEqual(self.matches("set 1 .mute "), ["off", "on"])
        self.assertEqual(self.matches("set 1 .solo of"), ["off"])
        self.assertEqual(self.matches("set 2 .focus "), ["on"])
        self.assertEqual(self.matches("set 2 .focus of"), [])
        for before in ("get focus ", "set focus ", "set focus 2 ", "focus 2 ", "get 1 .mute ",
                       "get 1 .out ", "get cue .enabled ", "set cue .mix ", "set 1 .enabled ",
                       "set 1 .gain ", "set 2 .mute ", "set master .mute ", "set master .focus ", "get 2 .focus "):
            self.assertEqual(self.matches(before), [], before)

    def test_midi_channel_completion_keeps_own_channels_and_skips_conflicts(self):
        self.engine.channel_map.update({0: 0, 9: 1})
        available = [str(i) for i in range(1, 17) if i != 10]
        self.assertEqual(self.matches("set 1 .midi_in "), ["off", *available])
        self.assertEqual(self.matches("set 1 .midi_in 1,"),
                         [f"1,{channel}" for channel in available if channel != "1"])
        self.assertEqual(self.matches("set 1 .midi_in 1,1"),
                         ["1,11", "1,12", "1,13", "1,14", "1,15", "1,16"])
        self.assertEqual(self.matches("set 2 .midi_in 2,10"), ["2,10"])
        self.assertEqual(self.matches("set 2 .midi_in 1,10"), [])

    def test_parameters_and_finite_values_use_cached_metadata(self):
        self.assertIn("fx", self.matches("get 1 "))
        self.assertIn("mode", self.matches("set 1 "))
        self.assertNotIn("midi_cc_0_1", self.matches("get 1 "))
        self.assertEqual(self.matches("get 1 fx 1 "),
                         ["--all", "--controls", "--midi", "--settings", "--unused", "mix"])
        self.assertIn("enabled", self.matches("get master "))
        self.assertEqual(self.matches("get master 2 "),
                         ["--all", "--controls", "--midi", "--settings", "--unused", "mix"])
        self.assertEqual(self.matches("set 1 bypass "), ["false", "true"])
        self.assertEqual(self.matches("set master 1 enabled t"), ["true"])
        for before in ("set 1 cutoff ", "set 1 absent ", "set 1 midi_cc_0_1 ",
                       "get 1 mode ", "set 1 bypass true ", "set master enabled "):
            self.assertEqual(self.matches(before), [])
        self.instrument.parameters["mode"].valid_values = ("New Choice",)
        self.assertEqual(self.matches("set 1 mode "), ["'New Choice'"])
        del self.instrument.parameters["mode"]
        self.assertNotIn("mode", self.matches("set 1 "))

    def test_parameter_groups_keep_completion_focused_and_settings_discoverable(self):
        self.instrument.name = "plugdata"
        self.instrument.manufacturer_name = "plugdata"
        self.instrument.parameters["bypass"].label = "Bypass"
        self.instrument.parameters.update({
            "program": ParameterSnapshot(label="Program", kind="enum",
                                         valid_values=("Default", "Alternate")),
            "unused": ParameterSnapshot(label="(DISABLED) Param 1", kind="bool"),
            "zero_control": ParameterSnapshot(label="Volume", is_automatable=False),
        })
        self.instrument.values["zero_control"] = 0.0
        self.assertIn("zero_control", self.matches("get 1 "))
        self.assertIn("zero_control", self.matches("set 1 "))
        for name in ("bypass", "program", "midi_cc_0_1", "unused"):
            self.assertNotIn(name, self.matches("get 1 "))
        for name in ("bypass", "program"):
            self.assertIn(name, self.matches("set 1 "))
        for name in ("midi_cc_0_1", "unused"):
            self.assertNotIn(name, self.matches("set 1 "))
        self.assertEqual(self.matches("set 1 unused "), [])
        self.assertEqual(self.matches("set 1 bypass "), ["false", "true"])
        self.assertEqual(self.matches("set 1 program "), ["Alternate", "Default"])
        self.assertIn("--settings", self.matches("get 1 "))
        self.assertEqual(self.matches("get 1 --s"), ["--settings"])
        self.cli.onecmd("get 1 --settings")
        self.assertIn("  bypass = ", self.cli.stdout.getvalue())
        self.assertIn("  program = ", self.cli.stdout.getvalue())
        self.assertNotIn("  unused = ", self.cli.stdout.getvalue())

    def test_listing_flag_completion_works_for_every_target_and_stops_after_flag(self):
        flags = ["--all", "--controls", "--midi", "--settings", "--unused"]
        for target in ("1", "1 fx 1", "master", "master 1"):
            with self.subTest(target=target):
                self.assertEqual(self.matches(f"get {target} --"), flags)
                for flag in flags:
                    self.assertEqual(self.matches(f"get {target} {flag} "), [])
                self.assertEqual(self.matches(f"get {target} --group "), [])
                self.assertEqual(self.matches(f"get {target} cutoff --"), [])
        self.assertEqual(self.matches("set 1 --"), [])

    def test_explicit_midi_names_retain_finite_value_completion(self):
        self.instrument.parameters["midi_cc_0_1"].kind = "bool"
        self.assertNotIn("midi_cc_0_1", self.matches("set 1 "))
        self.assertEqual(self.matches("set 1 midi_cc_0_1 "), ["false", "true"])

    def test_reserved_parameter_names_only_appear_at_unambiguous_positions(self):
        for name in ("0", "99", "+2", "--1"):
            self.master.parameters[name] = ParameterSnapshot(kind="bool")
            self.assertNotIn(name, self.matches("get master "))
            inserted = self.inserted("get master 1 ", name)
            _, _, plugin, remaining = parameter_target(self.host, shlex.split(inserted)[1:])
            self.assertIs(plugin, self.master)
            self.assertEqual(remaining, [name])
            self.assertIn(name, self.matches("set master 1 "))
        self.instrument.parameters["fx"] = ParameterSnapshot(kind="bool")
        self.assertIn("fx", self.matches("get 1 "))
        self.assertEqual(self.matches("get 1 fx "), ["1"])
        self.track.effects.clear()
        self.assertNotIn("fx", self.matches("get 1 "))
        self.assertNotIn("fx", self.matches("set 1 "))
        self.effect.parameters["fx"] = ParameterSnapshot(kind="bool")
        self.track.effects.append(self.effect)
        inserted = self.inserted("get 1 fx 1 ", "fx")
        _, _, plugin, remaining = parameter_target(self.host, shlex.split(inserted)[1:])
        self.assertIs(plugin, self.effect)
        self.assertEqual(remaining, ["fx"])

    def test_quoted_names_and_enum_insertions_parse_as_one_argument(self):
        for before, value in (("set 1 mode Qu", "Quiet Mode"),
                              ('set 1 mode "Qu', "Quiet Mode"),
                              ("set 1 mode 'Qu", "Quiet Mode"),
                              ("set 1 mode Player", "Player's Choice"),
                              ('set 1 mode "Say ', 'Say "hello"')):
            match = shlex.quote(value)
            inserted = self.inserted(before, match)
            self.assertEqual(shlex.split(inserted), ["set", "1", "mode", value])
        match = shlex.quote("display mode")
        inserted = self.inserted('set 1 "display', match)
        self.assertEqual(shlex.split(inserted), ["set", "1", "display mode"])
        self.assertEqual(self.matches(inserted + " "), ["false", "true"])
        self.assertEqual(self.matches("set 1 mode \\"), [])
        self.assertEqual(self.matches('set 1 "unterminated name'), [])

    def test_multiword_plugin_replaces_whole_fragment_and_supports_name_option(self):
        for before in ("track 1 fx Surge X", 'track 1 fx "Surge X',
                       "track master fx Surge X", 'track master fx "Surge X'):
            inserted = self.inserted(before, "'Surge XT'")
            plugin_arg = inserted.split(maxsplit=3)[3]
            self.assertEqual(parse_named_source(plugin_arg), ("Surge XT", None))
        for target in ("1", "master"):
            self.assertEqual(self.matches(f"track {target} fx Basic "), ["--name"])
            self.assertEqual(self.matches(f"track {target} fx Basic --n"), ["--name"])
            self.assertEqual(self.matches(f"track {target} fx Basic --name "), [])
        self.assertEqual(self.matches("track 1 fx clear "), ["1"])
        (self.root / "vst" / "Fresh.vst3").mkdir()
        self.assertEqual(self.matches("track 1 fx Fre"), ["Fresh"])

    def test_pd_patch_completion_preserves_multiword_and_nested_paths(self):
        for before, name in (
                ("track 1 pd Warm P", "Warm Pad"),
                ('track 1 pd "Warm P', "Warm Pad"),
                ("track 1 pd Player", "Player's Lead"),
                ("track 1 pd nested/B", "nested/Bass")):
            inserted = self.inserted(before, shlex.quote(name))
            patch_name, label = parse_named_source(inserted.split(maxsplit=3)[3])
            self.assertEqual(patch_name, name)
            self.assertIsNone(label)
            self.assertTrue((self.root / "patches" / f"{patch_name}.pd").is_file())
        self.assertEqual(self.matches("track 1 pd 'Warm Pad' "), ["--name"])
        self.assertEqual(self.matches("track 1 pd 'Warm Pad' --n"), ["--name"])
        self.assertEqual(self.matches("track 1 pd 'Warm Pad' --name "), [])
        self.assertEqual(self.matches("track master pd "), [])

    def test_readline_bridge_replaces_multiword_plugin_fragment(self):
        before = "track 1 fx Surge X"
        with patch("readline.get_line_buffer", return_value=before), \
                patch("readline.get_endidx", return_value=len(before)), \
                patch("readline.get_begidx", return_value=0):
            self.assertEqual(self.cli.complete(before, 0), "track 1 fx 'Surge XT' ")
            self.assertIsNone(self.cli.complete(before, 1))

    def test_quoted_sessions_and_assets_insert_as_single_arguments(self):
        for command in ("save", "load"):
            inserted = self.inserted(command + ' "Live S', "'Live Set'")
            self.assertEqual(shlex.split(inserted), [command, "Live Set"])
            self.assertEqual(assets.resolve_session_path(shlex.split(inserted)[1]),
                             self.root / ".config/vcpi/sessions/Live Set.json")
        for before, name in (("track 1 vcv Bad", "Bad Patch"),):
            inserted = self.inserted(before, shlex.quote(name))
            self.assertEqual(shlex.split(inserted)[-1], name)
        self.assertEqual(self.matches("track 1 vcv Bass "), ["--name"])

    def test_deck_analysis_hint_completion_tracks_remaining_options(self):
        path = 'track 1 deck "/music/Live Set"'
        self.assertEqual(self.matches(path + " "), ["--bpm-hint", "--name", "--no-sync-filter"])
        self.assertEqual(self.matches(path + " --b"), ["--bpm-hint"])
        for option in ("--bpm-hint", "--name"):
            self.assertEqual(self.matches(path + f" {option} "), [])
        self.assertEqual(self.matches(path + " --bpm-hint 174 "), ["--name", "--no-sync-filter"])
        self.assertEqual(self.matches(path + ' --name "DnB Set" '), ["--bpm-hint", "--no-sync-filter"])
        self.assertEqual(self.matches(path + ' --name "DnB Set" --bpm-hint 174 '), ["--no-sync-filter"])
        self.assertEqual(self.matches(path + " --bpm-hint 174 --bpm-hint 83 "), [])
        self.assertEqual(self.matches(path + " --no-sync-filter "), ["--bpm-hint", "--name"])
        self.assertEqual(self.matches(path + " --no-sync-filter --bpm-hint 174 "), ["--name"])
        self.assertEqual(self.matches(path + " --no-sync-filter --no-sync-filter "), [])
        self.assertEqual(self.matches(path + ' --name DnB --no-sync-filter --bpm-hint 174 '), [])
        bare_path = "track 1 deck /music/Live Set"
        self.assertEqual(self.matches(bare_path + " "), self.matches(path + " "))
        self.assertEqual(self.matches(bare_path + " --bpm-hint 174 --n"),
                         ["--name", "--no-sync-filter"])

    def test_deck_sort_completes_only_bpm_in_command_and_help(self):
        for prefix in ("track 1 deck", "help track deck"):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.matches(prefix + " so"), ["sort"])
                self.assertEqual(self.matches(prefix + " sort "), ["bpm"])
                self.assertEqual(self.inserted(prefix + " sort b", "bpm"), prefix + " sort bpm")
                self.assertEqual(self.matches(prefix + " sort bpm "), [])

    def test_deck_phrase_completes_both_directions(self):
        self.assertEqual(self.matches("track 1 deck phr"), ["phrase"])
        self.assertEqual(self.matches("track 1 deck phrase "), ["next", "previous"])
        self.assertEqual(self.matches("track 1 deck phrase pr"), ["previous"])
        self.assertEqual(self.matches("track 1 deck phrase next "), [])

    def test_deck_index_completion_skips_unready_entries_unless_filter_disabled(self):
        self.track.source_type = "deck"
        self.track.plugin.parameters["index"] = ParameterSnapshot(kind="int", range=(1, 12))
        self.track.deck = {
            "tracks": [{"id": str(i)} for i in range(1, 13)],
            "song_bpms": {"1": 120.0, "2": None, "3": 0, "4": 166.0, "10": 145.0},
        }
        self.assertEqual(self.matches("set 1 index "), ["1", "4", "10"])
        self.track.deck["sync_filter"] = False
        self.assertEqual(self.matches("set 1 index "), [str(i) for i in range(1, 13)])
        self.track.deck["sync_filter"] = True
        self.track.deck["song_bpms"] = {}
        self.assertEqual(self.matches("set 1 index "), [])

    def test_nested_help_and_option_insertions_match_grammar(self):
        for before, match, expected in (
                ("help set .i", ".in", "help set .in"),
                ("help set .ou", ".out", "help set .out"),
                ("help set .out_d", ".out_delay", "help set .out_delay"),
                ("help set cu", "cue", "help set cue"),
                ("help track de", "deck", "help track deck"),
                ("help midi generic st", "stop", "help midi generic stop"),
                ("help midi xonek2 le", "leds", "help midi xonek2 leds"),
                ("help midi midimix in", "input", "help midi midimix input"),
                ("help set .mid", ".midi_in", "help set .midi_in"),
                ("set 1 .mute o", "on", "set 1 .mute on"),
                ("set 1 .solo of", "off", "set 1 .solo off"),
                ("note 1 60 --v", "--velocity", "note 1 60 --velocity"),
                ("ps --a", "--all", "ps --all")):
            self.assertEqual(self.inserted(before, match), expected)
        self.assertEqual(self.matches("help audio master "), [])
        self.assertEqual(set(self.matches("help track ")), {"deck", "loop", "vcv", "pd", "fx", "clear"})
        self.assertEqual(self.matches("help track vs"), [])
        self.assertEqual(self.matches("help track vst "), [])
        self.assertEqual(self.matches("note 1 60 --velocity "), [])
        self.assertEqual(self.matches("note 1 60 --velocity 80 "), ["--duration-ms"])
        self.assertNotIn("--mem", self.matches("ps --cpu "))
        self.assertEqual(self.matches("ps all "), [])

    def test_completed_session_names_resolve_to_the_discovered_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("Mix.json", "Mix.JSON.json", "Mix.json.json", "Stage.JSON"):
                (root / name).touch()
            with patch.object(assets, "sessions_root", return_value=root):
                choices = self.matches("save Mix")
                self.assertEqual(
                    [assets.resolve_session_path(shlex.split(choice)[0]).name for choice in choices],
                    ["Mix.json", "Mix.JSON.json", "Mix.json.json"],
                )
                self.assertEqual(self.matches("load Stage"), ["Stage.JSON"])

    def test_invalid_structural_prefixes_do_not_discover_assets(self):
        with patch.object(assets, "vst_names") as vst, \
                patch.object(assets, "vcv_patch_names") as patches, \
                patch.object(assets, "pd_patch_names") as pd_patches, \
                patch.object(assets, "session_names") as sessions:
            for before in ("unknown ", "track 99 vst ", "track master vst ",
                           "track 1 vst ", "track 1 vst Surge ", "track 1 vst Basic --",
                           "track 1 unknown ", "track 1 clear ",
                           "track 1 wav Drums Kick Label ", "loadx "):
                self.assertEqual(self.matches(before), [], before)
            self.assertEqual(self.matches("track 1 fx clear "), ["1"])
            for discover in (vst, patches, pd_patches, sessions):
                discover.assert_not_called()

    def test_control_characters_from_assets_and_metadata_are_never_inserted(self):
        unsafe = ["bad\nstatus", "bad\rstatus", "bad\x00value", "bad\x01value", "bad\x1b[31m", "bad\x7f"]
        with patch.object(assets, "vst_names", return_value=["Good", *unsafe]), \
                patch.object(assets, "session_names", return_value=["Good Set", *unsafe]):
            self.assertEqual(self.matches("track 1 fx "), ["Good", "clear"])
            self.assertEqual(self.matches("load "), ["'Good Set'"])
        self.instrument.parameters["mode"].valid_values = ("Good Choice", *unsafe)
        self.assertEqual(self.matches("set 1 mode "), ["'Good Choice'"])
        for name in unsafe:
            self.instrument.parameters[name] = ParameterSnapshot()
        self.assertFalse(any("bad" in value for value in self.matches("get 1 ")))

    def test_completion_never_mutates_or_requests_live_audio_state(self):
        parameters = copy.deepcopy(self.instrument.parameters)
        values = copy.deepcopy(self.instrument.values)
        effects = list(self.track.effects)
        with patch("vcpi.midi.list_midi_input_ports", return_value=[]), \
                patch("vcpi.midi.list_midi_output_ports", return_value=[]):
            for before in ("", "audio start ", "audio diagnose ", "midi input ",
                           "set 1 .in ", "set 1 .out ", "set master .out ", "set cue .out ", "get cue ",
                           "midi input generic close ", "midi output midimix ", "track 1 fx ",
                           "track 1 fx clear ", "get 1 ", "set 1 mode ",
                           "set master 1 enabled ", "seq link ", "debug ",
                           "show ", "show 1 ", "show 1 fx ", "show master fx ",
                           "show master fx 1 "):
                self.matches(before)
        self.forbidden.assert_not_called()
        self.assertEqual(self.instrument.parameters, parameters)
        self.assertEqual(self.instrument.values, values)
        self.assertEqual(self.track.effects, effects)


if __name__ == "__main__":
    unittest.main()
