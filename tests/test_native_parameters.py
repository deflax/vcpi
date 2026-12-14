"""Real VST3 controller conversions and opaque native-state restoration."""

from concurrent.futures import ThreadPoolExecutor, wait
import ctypes
import math
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from xml.etree import ElementTree

import numpy as np

from build_native import native_build_directory
from vcpi.audio.backend import require_native
from vcpi.audio_state import capture_plugin
from vcpi.audio.plugin_host import NativePlugin
from vcpi.audio.track_client import TrackWorker
from vcpi.deck_bank import make_catalog


def juce_state(component, controller=None):
    root = ElementTree.Element("VST3PluginState")
    ElementTree.SubElement(root, "IComponent").text = component
    if controller is not None:
        ElementTree.SubElement(root, "IEditController").text = controller
    xml = ElementTree.tostring(root, encoding="utf-8")
    return b"VC2!" + len(xml).to_bytes(4, "little") + xml + b"\0"


class NativeVST3RejectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.native = require_native()
        build = native_build_directory(Path(__file__).resolve().parents[1])
        sdk = build / "_deps/juce-src/modules/juce_audio_processors_headless/format_types/VST3_SDK"
        if not sdk.is_dir() or not shutil.which("c++"):
            raise unittest.SkipTest("requires the native build's JUCE SDK and a C++ compiler")
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.bundle = cls.root / "RejectionEffect.vst3"
        contents = cls.bundle / "Contents"
        if sys.platform == "darwin":
            binary = contents / "MacOS/RejectionEffect"
            options = ["-bundle", "-framework", "CoreFoundation"]
        else:
            binary = contents / f"{platform.machine()}-linux/RejectionEffect.so"
            options = ["-shared"]
        binary.parent.mkdir(parents=True)
        if sys.platform == "darwin":
            (contents / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleExecutable": binary.name, "CFBundleIdentifier": "vcpi.test.RejectionEffect",
                "CFBundlePackageType": "BNDL",
            }))
        subprocess.run(["c++", "-std=c++17", "-fPIC", "-fvisibility=hidden", *options,
                        "-I", sdk, Path(__file__).with_name("native_rejection_effect.cpp"),
                        sdk / "pluginterfaces/base/funknown.cpp", "-o", binary], check=True, timeout=30)
        cls.library = ctypes.CDLL(str(binary))

    def effect(self, frames):
        return self.native.Plugin(str(self.bundle), 48000, frames, "effect")

    def test_patch_capture_never_bypasses_the_source_into_inserts_or_outputs(self):
        frames = 70  # This fixture's insert adds 0.25 to the source's output.
        worker = TrackWorker(48000, frames, 0, "restore_patch", {
            "path": str(self.bundle), "source_type": "pd"})
        self.addCleanup(worker.shutdown)
        self.assertEqual(worker.track.plugin.input_channels, 2)
        path = str(self.root / "capture.mmap")
        writer = self.native.CueBuffer(path, frames, True)
        device = self.native.MultiOutput([], 48000, frames, [(writer, (1, 2))])
        worker.request("attach_input", path=path)
        engine = self.native.Engine(48000, frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, worker.transport)
        engine.set_cue(0, 1, 0)
        captured = np.full((frames, 2), (0.125, -0.5), dtype=np.float32)
        for _ in range(2):
            device.capture_block(captured)

        def render(expected):
            device.capture_block(captured)
            audio = engine.render_block((1, 2), (3, 4), direct_channels={0: (5, 6)})
            for first in (0, 2, 4):
                np.testing.assert_array_equal(audio[:, first:first + 2], expected)

        # Each control barriers the preceding request. The mixer receives
        # that completed block on the next render, not the current one.
        render(0)
        worker.request("set_parameter", name="boost", value=True)
        render(0)  # Successful process call with unwritten outputs.
        worker.request("load_effect", path=str(self.bundle))
        render(captured)  # Explicit source pass-through.
        worker.request("set_parameter", name="boost", value=False)
        render(captured + 0.25)
        worker.request("set_parameter", name="boost", value=True)
        render(0.25)  # No stale or dry input at the insert.
        worker.request("attach_input", path=None)
        render(captured + 0.25)
        worker.request("set_parameter", name="boost", value=True)
        render(0.25)  # Detached even though the device is still capturing.

    def test_deck_with_an_insert_is_not_a_capture_source(self):
        frames = 70
        path = self.root / "paused.wav"
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(96000))
        catalog = make_catalog("track", [{"id": "test", "path": str(path)}],
                               sync=False, sync_filter=False, play=False)
        worker = TrackWorker(48000, frames, 0, "load_deck", {"catalog": catalog})
        self.addCleanup(worker.shutdown)
        self.assertEqual(worker.track.plugin.input_channels, 0)
        worker.request("load_effect", path=str(self.bundle))
        ring_path = str(self.root / "deck-capture.mmap")
        ring = self.native.CueBuffer(ring_path, frames, True)
        device = self.native.MultiOutput([], 48000, frames, [(ring, (1, 2))])
        for _ in range(3):
            device.capture_block(np.full((frames, 2), 0.5, dtype=np.float32))
        worker.request("attach_input", path=ring_path)
        engine = self.native.Engine(48000, frames)
        self.addCleanup(engine.shutdown)
        engine.attach(0, worker.transport)
        engine.render_block()
        worker.request("attach_input", path=None)
        np.testing.assert_array_equal(engine.render_block(), 0.25)

    def test_setup_activation_and_warmup_rejections_leave_no_active_component(self):
        for frames, stage in ((61, "setupProcessing"), (62, "setActive"), (63, "setProcessing"),
                              (64, "process failed"), (67, "input bus activation"),
                              (68, "setBusArrangements"), (69, "MIDI bus activation")):
            with self.subTest(stage=stage):
                with self.assertRaisesRegex(RuntimeError, stage):
                    self.effect(frames)
                self.assertEqual(self.library.activeComponents(), 0)

    def test_optional_set_processing_and_unsupported_probe_rate_are_allowed(self):
        engine = self.native.Engine(48000, 66)
        self.addCleanup(engine.shutdown)
        engine.set_master_effects([self.effect(66)])
        self.assertEqual(self.library.activeComponents(), 1)
        np.testing.assert_array_equal(engine.render_block(), 0.25)

    def test_master_parameter_edit_bypasses_only_the_busy_insert(self):
        engine = self.native.Engine(48000, 70)
        self.addCleanup(engine.shutdown)
        middle = self.effect(70)
        engine.set_master_effects([self.effect(70), middle, self.effect(70)])
        np.testing.assert_array_equal(engine.render_block(), 0.75)

        # Enter from the VST3 controller, while the setter owns the middle
        # insert. Only the control thread waits for the concurrent render.
        completed = []
        with ThreadPoolExecutor(max_workers=1) as renderer:
            @ctypes.CFUNCTYPE(None)
            def during_edit():
                done, _ = wait([renderer.submit(engine.render_block)], timeout=5)
                completed.extend(done)

            self.library.setEditHook.restype = None
            self.library.setEditHook(during_edit)
            try:
                middle.set_parameter("boost", True)
            finally:
                self.library.setEditHook(None)

        self.assertEqual(len(completed), 1, "render did not finish during the edit")
        np.testing.assert_array_equal(completed[0].result(), 0.5)
        self.assertEqual(engine.stats()["render_errors"], 0)
        np.testing.assert_array_equal(engine.render_block(), 1.0)

    def test_master_process_failure_discards_partial_output_and_recovers(self):
        engine = self.native.Engine(48000, 65)
        self.addCleanup(engine.shutdown)
        engine.set_master_effects([self.effect(65)])
        np.testing.assert_array_equal(engine.render_block(), 0)
        self.assertEqual(engine.stats()["render_errors"], 1)
        np.testing.assert_array_equal(engine.render_block(), 0.25)

    def test_track_process_failure_is_terminal_and_does_not_submit_audio(self):
        path = self.root / "source.wav"
        with wave.open(str(path), "wb") as stream:
            stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            stream.writeframes(bytes(96000))
        catalog = make_catalog("track", [{"id": "test", "path": str(path)}],
                               sync=False, sync_filter=False, play=True)
        deck = self.native.Plugin(catalog, 48000, 65, "deck")
        transport = self.native.Transport(str(self.root / "track.mmap"), 65, True)
        runner = self.native.TrackRunner(transport, deck, 48000, 65)
        self.addCleanup(runner.shutdown)
        runner.set_effects([self.effect(65)])
        engine = self.native.Engine(48000, 65)
        self.addCleanup(engine.shutdown)
        engine.attach(0, transport)
        engine.render_block()
        with self.assertRaisesRegex(RuntimeError, "VST3 process failed"):
            runner.barrier()
        self.assertEqual(transport.stats()["submitted"], 0)


class NativeParameterRestorationTests(unittest.TestCase):
    def surge_bundle(self):
        return self.native_bundle("Surge XT.vst3", "SURGE_VST3_PATH")

    def native_bundle(self, name, environment_variable):
        if sys.platform == "darwin":
            directories = ("~/Library/Audio/Plug-Ins/VST3", "/Library/Audio/Plug-Ins/VST3")
            binary_suffix = Path("Contents/MacOS")
        elif sys.platform.startswith("linux"):
            directories = ("~/.vst3", "/usr/lib/vst3", "/usr/local/lib/vst3")
            architecture = {"arm64": "aarch64", "amd64": "x86_64"}.get(
                platform.machine(), platform.machine())
            binary_suffix = Path("Contents") / f"{architecture}-linux"
        else:
            self.skipTest("native audio supports Linux and macOS")
        configured = os.environ.get(environment_variable)
        candidates = ([Path(configured).expanduser()] if configured else
                      [Path(directory).expanduser() / name
                       for directory in directories])
        for bundle in candidates:
            if (bundle / binary_suffix).is_dir():
                return bundle.resolve()
        self.skipTest(
            f"install a native {name} in a user/system VST3 directory "
            f"or set {environment_variable}")

    def test_saved_state_requires_complete_juce_records(self):
        plugin = NativePlugin(str(self.surge_bundle()), 44100, 512, "instrument")
        volume = next(name for name, parameter in plugin.parameters.items()
                      if "global volume" in parameter.label.lower()
                      and parameter.kind == "float" and parameter.is_automatable)
        setattr(plugin, volume, -6.0)
        component = ElementTree.fromstring(plugin.get_state()[8:-1]).findtext("IComponent")
        setattr(plugin, volume, -12.0)
        edited = getattr(plugin, volume)

        # JUCE's alphabet starts at '.', with low bits first and no '=' padding.
        # Include wrong lengths, an invalid digit, and nonzero unused tail bits.
        for bad in ("2...", "1....", "1x...", "1./.", "1..D", "2...P", "0.A"):
            with self.subTest(component=bad), self.assertRaisesRegex(ValueError, "component"):
                plugin.load_saved_state(juce_state(bad))
            with self.subTest(controller=bad), self.assertRaisesRegex(ValueError, "controller"):
                plugin.load_saved_state(juce_state(component, bad))
        with self.assertRaisesRegex(ValueError, "component"):
            plugin.load_saved_state(juce_state("0."))
        self.assertEqual(getattr(plugin, volume), edited)

        # A component can be sufficient; a controller can also save zero bytes.
        for controller in (None, "0."):
            with self.subTest(controller=controller):
                setattr(plugin, volume, edited)
                plugin.load_saved_state(juce_state(component, controller))
                # The controller's readback can lag component restore. Check
                # the durable state with which the plug-in will actually restart.
                restored = ElementTree.fromstring(plugin.get_state()[8:-1]).findtext("IComponent")
                self.assertEqual(restored, component)

    def test_typed_values_survive_changes_and_complete_restoration(self):
        bundle = self.surge_bundle()
        plugin = NativePlugin(str(bundle), 44100, 512, "instrument")
        before = capture_plugin(plugin, {}, {})
        descriptors = before.parameters
        boolean = next(name for name, parameter in descriptors.items()
                       if parameter.kind == "bool")
        enumeration = next(name for name, parameter in descriptors.items()
                           if parameter.kind == "enum" and len(parameter.valid_values) > 1)
        numeric = next(name for name, parameter in descriptors.items()
                       if parameter.kind == "float" and parameter.is_automatable
                       and all(math.isfinite(value) for value in parameter.range)
                       and parameter.range[1] > parameter.range[0])
        negative_infinity = next(name for name, parameter in descriptors.items()
                                 if parameter.kind == "float"
                                 and parameter.range[0] == -math.inf
                                 and math.isfinite(parameter.range[1]))

        setattr(plugin, boolean, not before.values[boolean])
        self.assertEqual(getattr(plugin, boolean), not before.values[boolean])
        choice = next(value for value in descriptors[enumeration].valid_values
                      if value != before.values[enumeration])
        setattr(plugin, enumeration, choice)
        self.assertEqual(getattr(plugin, enumeration), choice)
        low, high = descriptors[numeric].range
        target = low + (high - low) * 0.3
        if abs(target - before.values[numeric]) < 1e-6:
            target = low + (high - low) * 0.7
        setattr(plugin, numeric, target)
        self.assertAlmostEqual(getattr(plugin, numeric), target,
                               delta=max(0.01, (high - low) * 0.001))
        setattr(plugin, negative_infinity, -math.inf)
        self.assertEqual(getattr(plugin, negative_infinity), -math.inf)

        # Includes continuous text displays such as semitones, milliseconds,
        # and note names: a sampled range midpoint must not change their value.
        for name, value in before.values.items():
            setattr(plugin, name, value)
        after = capture_plugin(plugin, {}, {})
        self.assertEqual(after.values, before.values)

    def test_newer_edit_survives_queued_renderer_cc_and_state_capture(self):
        plugin = NativePlugin(str(self.surge_bundle()), 44100, 512, "instrument")
        controls = {parameter.label: name for name, parameter in plugin.parameters.items()}
        if "MIDI CC 0|1" not in controls:
            self.skipTest("this build does not expose JUCE's VST3 MIDI mapping")
        edited, untouched = controls["MIDI CC 0|1"], controls["MIDI CC 0|2"]
        backend = require_native()
        with tempfile.TemporaryDirectory(prefix="vcpi-controller-") as directory:
            transport = backend.Transport(str(Path(directory) / "cc.mmap"), 512, True)
            runner = backend.TrackRunner(transport, plugin.native, 44100, 512)
            try:
                # Only a render off the message thread queues controller updates.
                transport.send_midi(bytes((0xB0, 1, 127)))
                transport.send_midi(bytes((0xB0, 2, 127)))
                with ThreadPoolExecutor(max_workers=1) as renderer:
                    renderer.submit(runner.render_once).result()
                setattr(plugin, edited, 0.25)
                # Reapplying the component refreshes JUCE's cached parameters
                # from the controller, exposing stale writes during get_state.
                plugin.load_saved_state(plugin.get_state())
                self.assertAlmostEqual(plugin.parameter_descriptor(edited).raw_value, 0.25)
                self.assertAlmostEqual(plugin.parameter_descriptor(untouched).raw_value, 1.0)
            finally:
                runner.shutdown()

    def test_native_state_restores_synth_parameters_and_audible_notes(self):
        bundle = self.surge_bundle()
        plugin = NativePlugin(str(bundle), 44100, 512, "instrument")
        descriptors = plugin.parameters
        volume = next(name for name, parameter in descriptors.items()
                      if "global volume" in parameter.label.lower()
                      and parameter.kind == "float" and parameter.is_automatable)
        cutoff = next(name for name, parameter in descriptors.items()
                      if "cutoff" in name and parameter.kind == "float"
                      and parameter.is_automatable
                      and all(math.isfinite(value) for value in parameter.range)
                      and parameter.range[1] > parameter.range[0])
        directory = tempfile.TemporaryDirectory(prefix="vcpi-surge-state-")
        self.addCleanup(directory.cleanup)
        backend = require_native()
        transport = backend.Transport(str(Path(directory.name) / "state.mmap"), 512, True)
        runner = backend.TrackRunner(transport, plugin.native, 44100, 512)
        self.addCleanup(runner.shutdown)

        def render_peak(blocks=32):
            peak = 0.0
            for _ in range(blocks):
                audio = runner.render_once()
                self.assertEqual(audio.shape, (512, 2))
                self.assertTrue(np.isfinite(audio).all())
                peak = max(peak, float(np.abs(audio).max()))
            return peak

        setattr(plugin, volume, -6.0)
        before = {name: getattr(plugin, name) for name in (volume, cutoff)}
        state = plugin.get_state()

        low, high = descriptors[cutoff].range
        target = low + (high - low) * 0.3
        if abs(target - before[cutoff]) < (high - low) * 0.01:
            target = low + (high - low) * 0.7
        setattr(plugin, cutoff, target)
        self.assertNotEqual(getattr(plugin, cutoff), before[cutoff])
        # A controller's advertised floor is not necessarily negative infinity.
        # Compare actual signal levels instead of pinning an incidental range.
        setattr(plugin, volume, descriptors[volume].range[0])
        render_peak()
        transport.send_midi(bytes((0x90, 60, 100)))
        quiet_peak = render_peak()
        transport.send_midi(bytes((0x80, 60, 0)))
        transport.send_midi(bytes((0xB0, 120, 0)))
        render_peak()

        # Restore the exact captured chunk through the existing raw counterpart;
        # no parameter setters or queued controls participate in restoration.
        plugin.load_state(state)
        for name, expected in before.items():
            self.assertEqual(getattr(plugin, name), expected)
        transport.send_midi(bytes((0x90, 60, 100)))
        restored_peak = render_peak()
        self.assertGreater(restored_peak, 1e-5)
        self.assertGreater(restored_peak, quiet_peak * 10)
        transport.send_midi(bytes((0x80, 60, 0)))
        transport.send_midi(bytes((0xB0, 120, 0)))
        render_peak()

        # Session restoration uses the validated counterpart on a fresh instance.
        restored = NativePlugin(str(bundle), 44100, 512, "instrument")
        restored.load_saved_state(state)
        for name, expected in before.items():
            self.assertEqual(getattr(restored, name), expected)
        restored_transport = backend.Transport(
            str(Path(directory.name) / "restored.mmap"), 512, True)
        restored_runner = backend.TrackRunner(
            restored_transport, restored.native, 44100, 512)
        self.addCleanup(restored_runner.shutdown)
        restored_transport.send_midi(bytes((0x90, 60, 100)))
        peak = 0.0
        for _ in range(32):
            audio = restored_runner.render_once()
            self.assertTrue(np.isfinite(audio).all())
            peak = max(peak, float(np.abs(audio).max()))
        self.assertGreater(peak, 1e-5)

        # JUCE silently ignores non-XML raw chunks; saved-state loading must not.
        with self.assertRaises(ValueError):
            restored.load_saved_state(b"not a JUCE VST3 state chunk")
        with self.assertRaises(ValueError):
            restored.load_saved_state(b"")
        for name, expected in before.items():
            self.assertEqual(getattr(restored, name), expected)

    def test_native_plugin_rejects_unsupported_source_kinds(self):
        backend = require_native()
        for kind in ("wav", "sampler", "unknown"):
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):
                    backend.Plugin("/not/a/plugin", 44100, 512, kind)

    def test_rejected_component_state_leaves_dsp_live(self):
        bundle = self.native_bundle("plugdata.vst3", "PLUGDATA_VST3_PATH")
        plugin = NativePlugin(str(bundle), 44100, 512, "instrument")
        patch = Path(__file__).resolve().parents[1] / "patches" / "sine.pd"
        plugin.load_preset(str(patch))
        directory = tempfile.TemporaryDirectory(prefix="vcpi-rejected-state-")
        self.addCleanup(directory.cleanup)
        backend = require_native()
        transport = backend.Transport(str(Path(directory.name) / "voice.mmap"), 512, True)
        runner = backend.TrackRunner(transport, plugin.native, 44100, 512)
        self.addCleanup(runner.shutdown)
        runner.barrier()
        # The raw API accepts an explicitly empty JUCE record, but this
        # component rejects it. A failed restore must still reactivate DSP.
        with self.assertRaisesRegex(RuntimeError, "rejected component state"):
            plugin.load_state(juce_state("0."))
        transport.send_midi(bytes((0x90, 60, 100)))
        self.assertGreater(max(float(np.abs(runner.render_once()).max()) for _ in range(8)), 1e-5)

    def test_long_sysex_reaches_the_instrument_in_full(self):
        bundle = self.native_bundle("plugdata.vst3", "PLUGDATA_VST3_PATH")
        plugin = NativePlugin(str(bundle), 44100, 512, "instrument")
        directory = tempfile.TemporaryDirectory(prefix="vcpi-sysex-")
        self.addCleanup(directory.cleanup)
        patch = Path(directory.name) / "sysex.pd"
        # Only the last data byte of the complete message opens the audio gate.
        patch.write_text("""#N canvas 0 0 450 300 12;
#X obj 20 20 sysexin;
#X obj 20 60 sel 77;
#X msg 20 100 0.1;
#X obj 180 100 osc~ 440;
#X obj 180 140 *~ 0;
#X obj 180 180 dac~;
#X connect 0 0 1 0;
#X connect 1 0 2 0;
#X connect 2 0 4 1;
#X connect 3 0 4 0;
#X connect 4 0 5 0;
#X connect 4 0 5 1;
""", encoding="utf-8")
        plugin.load_preset(str(patch))
        backend = require_native()
        transport = backend.Transport(str(Path(directory.name) / "sysex.mmap"), 512, True)
        runner = backend.TrackRunner(transport, plugin.native, 44100, 512)
        self.addCleanup(runner.shutdown)
        runner.barrier()
        self.assertLess(float(np.abs(runner.render_once()).max()), 1e-7)
        transport.send_midi(b"\xf0\x7d" + bytes(1020) + b"\x4d\xf7")
        peak = max(float(np.abs(runner.render_once()).max()) for _ in range(8))
        self.assertGreater(peak, 1e-5)


if __name__ == "__main__":
    unittest.main()
