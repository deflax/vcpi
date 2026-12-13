"""Plugin discovery no longer searches repository-local vst3 subdirectories."""

import os
from contextlib import nullcontext
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vcpi.commands import assets
from vcpi.audio.plugin_host import PluginHost
from vcpi.audio_state import capture_plugin
from vcpi.presentation.signal_flow import plugin_name
from vcpi.sessions.restore import _restore_effect
from vcpi.sessions.snapshot import _saved_effect


class PluginDiscoveryTests(unittest.TestCase):
    def test_local_bundles_require_an_explicit_path_or_search_override(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-discovery-") as directory:
            root = Path(directory)
            checkout = root / "checkout"
            working = root / "working"
            home = root / "home"
            installed = home / ".vst3" / "Installed.vst3"
            configured = root / "custom" / "Configured.vst3"
            local = working / "vst3" / "Local.vst3"
            for bundle in (checkout / "vst3" / "Repo.vst3", checkout / "Root.vst3",
                           working / "Working.vst3", local, installed, configured):
                bundle.mkdir(parents=True)
            previous = Path.cwd()
            try:
                os.chdir(working)
                with patch.dict(os.environ, {"HOME": str(home), "VST3_PATH": "",
                                             "VST_PATH": ""}), \
                        patch.object(assets, "repo_root", return_value=checkout):
                    discovered = assets.iter_vst_plugin_paths()
                    self.assertIn(installed, discovered)
                    self.assertNotIn(checkout / "vst3" / "Repo.vst3", discovered)
                    self.assertNotIn(local, discovered)
                    self.assertEqual(assets.resolve_vst_token("Installed"), str(installed))
                    self.assertEqual(assets.resolve_vst_token("Local"), "Local")
                    self.assertEqual(assets.resolve_vst_token(str(local)), str(local))
                    for variable in ("VST3_PATH", "VST_PATH"):
                        with patch.dict(os.environ, {variable: str(configured.parent)}):
                            self.assertEqual(assets.resolve_vst_token("Configured"), str(configured))
                    with patch.dict(os.environ, {"VST3_PATH": str(local.parent)}):
                        self.assertEqual(assets.resolve_vst_token("Local"), str(local))
            finally:
                os.chdir(previous)

    def test_exact_vst_name_disambiguates_case_collisions(self):
        upper = Path("/plugins/Plate.vst3")
        lower = Path("/plugins/plate.vst3")
        with patch.object(assets, "iter_vst_plugin_paths", return_value=[upper, lower]):
            self.assertEqual(assets.resolve_vst_token("Plate"), str(upper))
            self.assertEqual(assets.resolve_vst_token("plate.vst3"), str(lower))
            with self.assertRaisesRegex(ValueError, "ambiguous VST name"):
                assets.resolve_vst_token("PLATE")

    def test_loaded_effect_path_stays_resolvable_after_working_directory_changes(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-relative-effect-") as directory:
            root = Path(directory).resolve()
            working = root / "show"
            working.mkdir()
            bundle = working / "Delay.vst3"
            bundle.mkdir()
            owner = PluginHost.__new__(PluginHost)
            owner.sample_rate, owner.buffer_size = 44100, 512
            owner.engine = SimpleNamespace(master_effects=[], edit_effects=nullcontext)
            owner.engine.set_effects = lambda effects, _: owner.engine.master_effects.extend(effects)
            native = SimpleNamespace(parameters=dict, metadata=dict)
            previous = Path.cwd()
            try:
                os.chdir(working)
                with patch("vcpi.audio.plugin_host.require_native",
                           return_value=SimpleNamespace(Plugin=lambda *_: native)):
                    owner.load_effect("./Delay.vst3")
                os.chdir(root)
                effect = capture_plugin(owner.engine.master_effects[0], {}, {})
                self.assertEqual(Path(effect.path_to_plugin_file), bundle)
                self.assertTrue(Path(effect.path_to_plugin_file).is_dir())
            finally:
                os.chdir(previous)

    def test_relative_cardinal_backend_restores_from_another_working_directory(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-cardinal-") as directory:
            root = Path(directory).resolve()
            working = root / "show"
            bundle = working / "Cardinal.vst3"
            bundle.mkdir(parents=True)
            project = working / "bass.vcv"
            project.touch()
            owner = PluginHost.__new__(PluginHost)
            owner.sample_rate, owner.buffer_size = 44100, 512
            owner.engine = SimpleNamespace(tracks=[None])
            previous = Path.cwd()
            try:
                for override, env in (("./Cardinal.vst3", ""), (None, "./Cardinal.vst3")):
                    with self.subTest(override=override), \
                            patch("vcpi.audio.plugin_host.NativePlugin") as native:
                        os.chdir(working)
                        with patch.dict(os.environ, {"CARDINAL_VST3_PATH": env}):
                            track, _, used = owner.load_vcv(0, str(project), override)
                        os.chdir(root)
                        restored = owner.restore_patch(0, track.path, "vcv")
                        self.assertEqual(used, str(bundle))
                        self.assertEqual(restored.path, str(bundle))
                        native.assert_called_with(str(bundle), 44100, 512, "instrument")
            finally:
                os.chdir(previous)

    def test_custom_effect_label_round_trips_without_replacing_native_identity(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-effect-label-") as directory:
            bundle = Path(directory) / "Delay.vst3"
            bundle.mkdir()
            owner = PluginHost.__new__(PluginHost)
            owner.sample_rate, owner.buffer_size = 44100, 512
            owner.engine = SimpleNamespace(master_effects=[], edit_effects=nullcontext)
            owner.engine.set_effects = lambda effects, _: owner.engine.master_effects.extend(effects)
            owner.engine.load_plugin_state = lambda *_args, **_kwargs: None
            native = SimpleNamespace(parameters=dict, metadata=lambda: {"name": "Native Delay"},
                                     get_state=lambda: b"chunk")
            with patch("vcpi.audio.plugin_host.require_native",
                       return_value=SimpleNamespace(Plugin=lambda *_: native)):
                owner.load_effect(str(bundle), name="Dub Feedback")
                effect = capture_plugin(owner.engine.master_effects.pop(), {}, {}, capture_native_state=True)
                self.assertEqual(plugin_name(effect), "Dub Feedback")
                _restore_effect(owner, None, _saved_effect(effect))
                restored = capture_plugin(owner.engine.master_effects[0], {}, {})
                self.assertEqual(plugin_name(restored), "Dub Feedback")
                self.assertEqual(restored.name, "Native Delay")

    def test_plugdata_ignores_working_directory_but_honors_override(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-plugdata-discovery-") as directory:
            root = Path(directory)
            local = root / "vst3" / "plugdata.vst3"
            installed = root / "installed" / "plugdata.vst3"
            local.mkdir(parents=True)
            installed.mkdir(parents=True)
            owner = PluginHost.__new__(PluginHost)
            previous = Path.cwd()
            try:
                os.chdir(root)
                with patch.dict(os.environ, {"PLUGDATA_VST3_PATH": ""}), \
                        patch("vcpi.audio.plugin_host.PLUGDATA_VST3_CANDIDATES", (str(installed),)):
                    self.assertEqual(owner._resolve_plugdata_path(None), installed)
                    installed.rmdir()
                    with self.assertRaises(FileNotFoundError):
                        owner._resolve_plugdata_path(None)
                    self.assertEqual(owner._resolve_plugdata_path(str(local)), local)
                    with patch.dict(os.environ, {"PLUGDATA_VST3_PATH": str(local)}):
                        self.assertEqual(owner._resolve_plugdata_path(None), local)
            finally:
                os.chdir(previous)
