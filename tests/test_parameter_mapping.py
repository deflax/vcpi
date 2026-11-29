"""MIDImix EQ mappings and plugin metadata presentation."""

import unittest

from vcpi.controllers.akai_midimix import KNOB_CCS, MidiMixController, midimix_bindings
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.models import InstrumentTrack, NUM_TRACKS, TrackFocus
from vcpi.presentation.plugin_info import plugin_metadata_rows


class RecordingEngine:
    """Record commands at the controller's asynchronous engine boundary."""

    def __init__(self):
        self.tracks = [None] * NUM_TRACKS
        self.commands = []

    def enqueue_track_change(self, index, *, generation, **fields):
        self.commands.append((index, generation, fields))


class MidiMixEqTests(unittest.TestCase):
    def test_patch_strip_knobs_control_eq_instead_of_instrument_parameters(self):
        engine = RecordingEngine()
        controller = MidiMixController(engine, TrackFocus())
        self.addCleanup(controller.close)
        for strip, kind in enumerate(("vcv", "pd")):
            with self.subTest(kind=kind):
                plugin = PluginSnapshot(1, parameters={
                    name: ParameterSnapshot(range=(0, 1))
                    for name in ("cutoff", "resonance", "envelope")
                })
                generation = strip + 7
                engine.tracks[strip] = InstrumentTrack(
                    kind, "", plugin, source_type=kind, generation=generation,
                    enabled=False, muted=True, eq_high=2.0, eq_mid=0.0, eq_low=-3.5,
                )
                for cc in KNOB_CCS[strip]:
                    for value in (0, 63, 64, 127):
                        controller.on_midi(([0xB0, cc, value], 0.0))
                self.assertEqual(engine.commands, [
                    (strip, generation, {field: db})
                    for field in ("eq_high", "eq_mid", "eq_low")
                    for db in (-24.0, 0.0, 0.0, 6.0)
                ])
                engine.commands.clear()
                label = f"Track {strip + 1}"
                rows = {row.control: row for row in midimix_bindings(engine, "MIDI Mix", None, 0, 0)}
                knobs = [rows[f"{label} knob {knob}"] for knob in (1, 2, 3)]
                self.assertEqual([row.target for row in knobs],
                                 [f"{label} {band} EQ" for band in ("high", "mid", "low")])
                self.assertEqual([row.value for row in knobs], ["+2.0 dB", "+0.0 dB", "-3.5 dB"])
                for row in knobs:
                    self.assertEqual(row.availability, "mapped")
                    self.assertEqual(row.range, "-24 .. +6 dB")

    def test_empty_strip_knobs_do_not_queue_mixer_updates(self):
        engine = RecordingEngine()
        controller = MidiMixController(engine, TrackFocus())
        self.addCleanup(controller.close)
        for cc in KNOB_CCS[0]:
            controller.on_midi(([0xB0, cc, 127], 0.0))
        self.assertEqual(engine.commands, [])
        rows = midimix_bindings(engine, "MIDI Mix", None, 0, 0)[1:4]
        self.assertEqual([row.reason for row in rows], ["empty track"] * 3)
        self.assertEqual([row.availability for row in rows], ["unavailable"] * 3)


class PluginMetadataTests(unittest.TestCase):
    def test_plugdata_metadata_counts_volume_and_non_sound_controls(self):
        plugin = PluginSnapshot(1, name="plugdata", manufacturer_name="plugdata", parameters={
            "disabled_param": ParameterSnapshot(label="(DISABLED) Param 1", is_automatable=True),
            "bypass": ParameterSnapshot(label="Bypass", kind="bool", is_boolean=True,
                                          is_discrete=True),
            "midi_cc": ParameterSnapshot(label="MIDI CC 3|1", is_automatable=True),
            "program": ParameterSnapshot(kind="enum", valid_values=("Default",), is_discrete=True),
            "volume": ParameterSnapshot(label="Volume", range=(0, 2), is_automatable=False),
            "disabled_param_2": ParameterSnapshot(label="(DISABLED) Param 2", is_automatable=True),
        }, values={"volume": 0.0})
        self.assertEqual(list(plugin.parameter_items("controls")),
                         [("volume", plugin.parameters["volume"])])
        self.assertEqual(plugin.values["volume"], 0.0)
        metadata = dict(plugin_metadata_rows(plugin))
        for label, count in {
            "Reported parameters": 6, "Sound controls": 1, "Plugin settings": 2,
            "MIDI parameters": 1, "Unused parameters": 2,
            "Automatable parameters (reported)": 3,
            "Boolean parameters (reported)": 1, "Discrete parameters (reported)": 2,
        }.items():
            self.assertEqual(metadata[label], str(count), label)

    def test_cardinal_metadata_counts_midi_and_window_settings_separately(self):
        parameters = {
            f"midi_ch_{channel}_cc_{cc}": ParameterSnapshot(label=f"MIDI Ch {channel} CC {cc}")
            for channel in range(1, 17) for cc in range(130)
        }
        parameters["show_tooltips"] = ParameterSnapshot(label="Show tooltips", kind="bool")
        parameters["cable_opacity"] = ParameterSnapshot(label="Cable opacity", range=(0, 1))
        parameters.update({
            f"parameter_{number}_v": ParameterSnapshot(label=f"Parameter {number} v", range=(-10, 10))
            for number in range(1, 25)
        })
        plugin = PluginSnapshot(1, name="Cardinal", manufacturer_name="DISTRHO",
                                parameters=parameters, values={"parameter_1_v": 0.0})
        metadata = dict(plugin_metadata_rows(plugin))
        self.assertEqual(metadata["Reported parameters"], "2106")
        self.assertEqual(metadata["Sound controls"], "24")
        self.assertEqual(metadata["MIDI parameters"], "2080")
        self.assertEqual(metadata["Plugin settings"], "2")
        self.assertEqual(metadata["Unused parameters"], "0")


if __name__ == "__main__":
    unittest.main()
