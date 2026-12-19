"""Interactive parsing, rejection before mutation, and state transitions."""

import io
import json
from pathlib import Path
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from vcpi.audio.outputs import OutputRouting
from vcpi.audio.routes import AudioRoute
from vcpi.audio_state import PluginSnapshot
from vcpi.commands.cli import HostCLI
from vcpi.commands.context import parse_named_source, source_args
from vcpi.link import LinkSync
from vcpi.models import NUM_TRACKS, InstrumentTrack, ScreenPages, TrackFocus
from vcpi.presentation.banner import _build_startup_info
from vcpi.sessions import persistence
from vcpi.sessions.restore import RestoreResult
from vcpi.timeline import MusicalTimeline


class MixerState:
    def __init__(self):
        bass = InstrumentTrack("Bass", "", PluginSnapshot(1), source_type="vcv", gain=0.5)
        self.tracks = [bass] + [None] * (NUM_TRACKS - 1)
        self.master_effects = []
        self.master_gain = 0.75

    def set_track_state(self, index, **fields):
        track = self.tracks[index]
        for name, value in fields.items():
            setattr(track, name, value)
        return track

    def set_master_gain(self, value):
        self.master_gain = value
        return self.master_gain


class CLICommandTests(unittest.TestCase):
    def setUp(self):
        self.engine = MixerState()
        self.notes = []
        self.host = SimpleNamespace(
            engine=self.engine, link=LinkSync(),
            outputs=OutputRouting(self.engine, TrackFocus()),
            midi=SimpleNamespace(inputs=[], midimix=SimpleNamespace(refresh_leds=Mock())),
            send_note=lambda *event: self.notes.append(event))
        self.host.timeline = MusicalTimeline(self.host.link)
        self.output = io.StringIO()
        self.cli = HostCLI(self.host, stdout=self.output, owns_host=False)

    def execute(self, command):
        self.output.seek(0)
        self.output.truncate()
        result = self.cli.onecmd(command)
        return result, self.output.getvalue()

    def test_startup_banner_reports_the_daemon_revision_for_an_image_snapshot(self):
        revision = "0123456789abcdef0123456789abcdef01234567"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for expected, marker, expected_short in (
                ("unknown", None, None),
                ("unknown", "not-a-revision", None),
                (f"{revision} (image snapshot; may include local changes)", revision, "0123456"),
            ):
                if marker is not None:
                    (root / ".vcpi-revision").write_text(f"{marker}\n", encoding="ascii")
                text, short_revision = _build_startup_info(root)
                self.assertIn("buhl - Native VST3 host with Ableton Link tempo sync", text.splitlines())
                self.assertIn(f"Revision: {expected}", text.splitlines())
                self.assertEqual(short_revision, expected_short)

    def assert_rejected(self, command):
        _, text = self.execute(command)
        self.assertIn("Error:", text)
        self.assertIn("Usage:", text)

    def test_screen_reads_and_changes_the_shared_page(self):
        pages = self.host.screen_pages = ScreenPages()
        pages.step(1)
        self.assertEqual(self.execute("screen")[1].strip(), "Screen page: decks")
        for page in ("mixer", "playlist", "track", "session", "signal", "overview", "decks"):
            with self.subTest(page=page):
                self.assertEqual(self.execute(f"screen {page}")[1].strip(), f"Screen page: {page}")
                self.assertEqual(pages.page, page)

    def test_screen_slideshow_cycles_and_named_selection_pins(self):
        now = [100.0]
        self.host.screen_pages = ScreenPages(clock=lambda: now[0])
        self.execute("screen decks")
        self.assertEqual(self.execute("screen auto")[1].strip(), "Screen page: decks (auto)")
        now[0] += 9.5
        self.assertEqual(self.execute("screen auto")[1].strip(), "Screen page: decks (auto)")
        now[0] += 0.5
        for page in ("mixer", "playlist", "track", "session", "overview", "decks"):
            self.assertEqual(self.execute("screen")[1].strip(), f"Screen page: {page} (auto)")
            now[0] += 10
        self.assertEqual(self.execute("screen overview")[1].strip(), "Screen page: overview")
        now[0] += 30
        self.assertEqual(self.execute("screen")[1].strip(), "Screen page: overview")

    def test_slideshow_starting_from_signal_check_skips_to_overview(self):
        self.host.screen_pages = ScreenPages(clock=lambda: 100.0)
        self.assertEqual(self.execute("screen signal")[1].strip(), "Screen page: signal")
        self.assertEqual(self.execute("screen auto")[1].strip(), "Screen page: overview (auto)")

    def test_screen_page_pad_pins_relative_to_current_slide(self):
        now = [100.0]
        pages = self.host.screen_pages = ScreenPages(clock=lambda: now[0])
        self.execute("screen auto")
        now[0] += 21
        self.assertEqual(pages.step(-1), "decks")
        now[0] += 10
        self.assertEqual(self.execute("screen")[1].strip(), "Screen page: decks")

    def test_follow_switches_on_activity_and_manual_controls_pin(self):
        now = [100.0]
        pages = self.host.screen_pages = ScreenPages(clock=lambda: now[0])
        self.execute("screen auto")
        now[0] += 11
        self.assertEqual(self.execute("screen follow")[1].strip(), "Screen page: decks (follow)")
        now[0] += 30
        self.assertEqual(pages.page, "decks")
        for page in ("mixer", "overview", "decks"):
            pages.activity(page)
            self.assertEqual(self.execute("screen")[1].strip(), f"Screen page: {page} (follow)")
        pages.step(1)
        pages.activity("overview")
        self.assertEqual(self.execute("screen")[1].strip(), "Screen page: mixer")
        self.execute("screen follow")
        self.execute("screen overview")
        pages.activity("decks")
        self.assertEqual(self.execute("screen")[1].strip(), "Screen page: overview")

    def test_slideshow_ignores_control_activity(self):
        pages = self.host.screen_pages = ScreenPages(clock=lambda: 100.0)
        self.execute("screen auto")
        pages.activity("mixer")
        self.assertEqual(self.execute("screen")[1].strip(), "Screen page: overview (auto)")

    def test_screen_rejects_bad_arguments_without_changing_page(self):
        pages = self.host.screen_pages = ScreenPages()
        pages.select("mixer")
        for args in ("unknown", "overview decks", '""', '"decks'):
            with self.subTest(args=args):
                self.assert_rejected(f"screen {args}")
                self.assertEqual(pages.page, "mixer")

    def test_track_and_master_gain_with_no_effects_loaded(self):
        for target, initial in (("1", 0.5), ("master", 0.75)):
            with self.subTest(target=target):
                _, text = self.execute(f"get {target} .gain")
                self.assertIn(f"  .gain = {initial}", text)
                self.assertRegex(text, r"range 0(?:\.0+)? \.\. 1\b")
                for value in (0, 1, 0.25):
                    _, text = self.execute(f"set {target} .gain {value}")
                    self.assertIn(f"  .gain = {value}", text)
                    actual = self.engine.tracks[0].gain if target == "1" else self.engine.master_gain
                    self.assertEqual(actual, value)
                for value in ("-0.1", "1.1", "nan", "inf", "loud"):
                    self.assert_rejected(f"set {target} .gain {value}")
                _, text = self.execute(f"get {target} .gain")
                self.assertIn("  .gain = 0.25", text)
        _, text = self.execute("get master")
        self.assertIn("  .gain = 0.25  (range 0 .. 1)", text.splitlines())
        self.assertIn("  .out = off", text.splitlines())
        for args in ("1", "threshold", "--controls"):
            with self.subTest(args=args):
                self.assert_rejected(f"get master {args}")

    def test_output_preferences_are_readable_without_a_source_or_live_device(self):
        self.host.outputs.direct_preferences = {
            0: AudioRoute("Studio", "ALSA", (2, 1)),
            15: AudioRoute("User's USB", "ALSA", (11, 12)),
        }
        self.host.outputs.master_preference = "Not yet connected"
        for target, expected in (("1", ["ALSA::Studio", "2", "1"]),
                                 ("16", ["ALSA::User's USB", "11", "12"]),
                                 ("master", ["Not yet connected", "1", "2"]),
                                 ("cue", ["off"])):
            with self.subTest(target=target):
                _, text = self.execute(f"get {target} .out")
                self.assertEqual(shlex.split(text), [".out", "=", *expected])
        for args in ("off extra", "Studio 1", "Studio L R"):
            self.assert_rejected(f"set 16 .out {args}")
            self.assertIn("11 12", self.execute("get 16 .out")[1])
        self.assertIn(".out = off", self.execute("set 16 .out off")[1])
        self.assertIn(".out = off", self.execute("get 16 .out")[1])
        self.assertIn("ALSA::Studio 2 1", self.execute("get 1 .out")[1])

    def test_output_delay_edits_saved_routes_without_a_device_or_loaded_source(self):
        outputs = self.host.outputs
        self.assert_rejected("set 1 .out_delay 5")
        self.assertIn(".out_delay = off", self.execute("get 1 .out_delay")[1])
        outputs.direct_preferences[15] = AudioRoute("USB", "ALSA")
        outputs.master_preference = AudioRoute("Studio", "ALSA")
        outputs.cue.restore_settings(level=0.1, mix=0.7, armed=True, route=AudioRoute("Phones", "ALSA"))
        for target, delay in (("16", 4.25), ("master", 1000.0), ("cue", 8.5)):
            with self.subTest(target=target):
                expected = f".out_delay = {delay} ms"
                self.assertIn(expected, self.execute(f"set {target} .out_delay {delay}")[1])
                self.assertIn(expected, self.execute(f"get {target} .out_delay")[1])
                for bad in ("-1", "1000.1", "inf", "nan", "slow", "1 2"):
                    self.assert_rejected(f"set {target} .out_delay {bad}")
                self.assertIn(expected, self.execute(f"get {target} .out_delay")[1])
        self.assertTrue(outputs.cue.snapshot().preferred_armed)
        self.assertIn(".out_delay = 8.5 ms", self.execute("get cue")[1])
        self.assertIn(".out_delay = 1000.0 ms", self.execute("get master")[1])
        self.execute("set 16 .out off")
        self.assertIn(".out_delay = off", self.execute("get 16 .out_delay")[1])

    def test_invalid_input_commands_preserve_disconnected_track_assignment(self):
        self.host.outputs.input_preferences = {15: AudioRoute("User's USB", "ALSA", (8, 7))}
        for command in ("get master .in", "get cue .in", "set master .in off", "set cue .in off",
                        "set 0 .in off", "set 17 .in off", "get 16 .in off", "set 16 .in",
                        "set 16 .in off extra", "set 16 .in USB 1", "set 16 .in USB L R",
                        "set 16 .in USB 1 2 extra"):
            with self.subTest(command=command):
                self.assert_rejected(command)
                self.assertEqual(shlex.split(self.execute("get 16 .in")[1]),
                                 [".in", "=", "ALSA::User's USB", "8", "7"])

    def test_cue_listing_keeps_preferred_output_and_controls_when_disconnected(self):
        self.host.outputs.cue.restore_settings(level=0.25, mix=0.75, armed=True,
                                               route=AudioRoute("Phones", "ALSA", (4, 3)))
        _, listing = self.execute("get cue")
        for name, value in ((".out", "ALSA::Phones 4 3"), (".enabled", "off"),
                            (".level", "0.25"), (".mix", "0.75")):
            with self.subTest(name=name):
                _, line = self.execute(f"get cue {name}")
                self.assertIn(f"{name} = {value}", line)
                self.assertIn(line, listing)
        for command in ("set cue .enabled on", "set cue .level 0.1", "set cue .mix 0",
                        "get cue .gain", "set 1 .enabled on", "set master .mix 0.2"):
            self.assert_rejected(command)
        self.assertEqual(listing, self.execute("get cue --all")[1])

    def test_master_gain_reports_applied_value_not_request(self):
        apply = self.engine.set_master_gain
        with patch.object(self.engine, "set_master_gain", lambda value: apply(round(value, 1))):
            _, text = self.execute("set master .gain 0.46")
        self.assertEqual(text.splitlines(), ["  .gain = 0.5"])

    def test_eq_writes_only_the_selected_band_in_db(self):
        track = self.engine.tracks[0]
        for band, value in (("low", -24), ("mid", -3.5), ("high", 6)):
            with self.subTest(band=band):
                _, text = self.execute(f"set 1 .{band} {value}")
                self.assertRegex(text, rf"  \.{band} = \+?{value}(?:\.0+)? dB")
                for invalid in ("-24.1", "6.1", "-inf", "nan", "flat"):
                    self.assert_rejected(f"set 1 .{band} {invalid}")
                _, text = self.execute(f"get 1 .{band}")
                self.assertRegex(text, rf"  \.{band} = \+?{value}(?:\.0+)? dB")
                self.assertRegex(text, r"range -24(?:\.0+)? \.\. \+?6\b")
        self.assertEqual((track.eq_low, track.eq_mid, track.eq_high), (-24, -3.5, 6))

    def test_switches_require_explicit_state_and_refresh_leds_on_write(self):
        for param, field in ((".mute", "muted"), (".solo", "solo")):
            with self.subTest(param=param):
                for value in ("on", "on", "off", "off"):
                    _, text = self.execute(f"set 1 {param} {value}")
                    self.assertIn(f"  {param} = {value}", text)
                    self.assertEqual(getattr(self.engine.tracks[0], field), value == "on")
                    self.host.midi.midimix.refresh_leds.assert_called_with([0])
                    self.host.midi.midimix.refresh_leds.reset_mock()
                    _, text = self.execute(f"get 1 {param}")
                    self.assertIn(f"  {param} = {value}", text)
                    self.assertIn("on", text)
                    self.assertIn("off", text)
                    self.host.midi.midimix.refresh_leds.assert_not_called()
                for suffix in ("", " toggle", " yes"):
                    self.assert_rejected(f"set 1 {param}{suffix}")
                    self.assertFalse(getattr(self.engine.tracks[0], field))
                    self.host.midi.midimix.refresh_leds.assert_not_called()

    def test_last_track_mixer_commands_do_not_change_first_track(self):
        last = InstrumentTrack("Last", "", PluginSnapshot(2), source_type="vcv")
        self.engine.tracks[15] = last
        self.execute("set 16 .gain 0.25")
        self.execute("set 16 .mute on")
        self.execute("set 16 .solo on")
        for target in ("2", "17"):
            for param, value in ((".gain", "0.5"), (".mute", "off"), (".solo", "off")):
                with self.subTest(target=target, param=param):
                    self.assert_rejected(f"set {target} {param} {value}")
                    self.assert_rejected(f"get {target} {param}")
        first = self.engine.tracks[0]
        self.assertEqual((first.gain, first.muted, first.solo), (0.5, False, False))
        self.assertEqual((last.gain, last.muted, last.solo), (0.25, True, True))

    def test_note_options_defaults_units_and_rejection(self):
        self.execute("note 1 60")
        self.execute("note 16 127 --duration-ms 125.5 --velocity 0")
        self.assertEqual(self.notes, [(0, 60, 100, 0.3), (15, 127, 0, 0.1255)])
        self.notes.clear()
        for args in ("1 60 100 300", "1 -1", "1 128", "0 60", "17 60", "1 60.5",
                     "1 60 --velocity -1", "1 60 --velocity 128", "1 60 --velocity 1.5",
                     "1 60 --duration-ms 0", "1 60 --duration-ms -1",
                     "1 60 --duration-ms nan", "1 60 --duration-ms inf",
                     "1 60 --duration-ms -inf", "1 60 --duration-ms 1e999",
                     "1 60 --velocity", "1 60 --duration 20",
                     "1 60 --velocity 1 --velocity 2", "1 60 --duration-ms 1 extra"):
            with self.subTest(args=args):
                _, text = self.execute("note " + args)
                self.assertIn("Error:", text)
                self.assertEqual(self.notes, [])

    def test_tempo_rejects_nonfinite_and_nonpositive_without_changing_state(self):
        _, text = self.execute("clock 240.5")
        self.assertIn("240.50 BPM", text)
        self.assertEqual(self.host.timeline.bpm, 240.5)
        for value in ("0", "-1", "nan", "inf", "-inf", "1e999", "not-a-number"):
            for command in ("clock ", "ableton link "):
                with self.subTest(command=command, value=value):
                    _, text = self.execute(command + value)
                    self.assertIn("Error:", text)
                    self.assertEqual(self.host.timeline.bpm, 240.5)
        self.execute("clock 100000")
        self.assertEqual(self.host.timeline.bpm, 100000)

    def test_clock_reports_timing_and_controls_the_stopped_position(self):
        now = 0.0
        self.host.timeline = MusicalTimeline(self.host.link, clock=lambda: now)
        self.execute("clock 90")
        _, text = self.execute("clock source beatstep")
        self.assertIn("selected=beatstep active=internal", text)
        self.assertIn("waiting for clock", text)
        self.assertIn("90.00 BPM", text)
        self.execute("clock source internal")

        now = 2.0
        _, text = self.execute("clock stop")
        self.assertIn("Transport: stopped beat=3.000", text)
        now = 4.0
        _, text = self.execute("clock")
        self.assertIn("Transport: stopped beat=3.000", text)
        self.assertIn("bar phase=3.000/4 position=confirmed", text)
        _, text = self.execute("clock continue")
        self.assertIn("Transport: running beat=3.000", text)

        now = 6.0
        self.execute("clock stop")
        _, text = self.execute("clock align")
        self.assertIn("Transport: stopped beat=0.000", text)
        self.execute("clock continue")
        now = 8.0
        self.execute("clock stop")
        _, text = self.execute("clock start")
        self.assertIn("Transport: running beat=0.000", text)

    def test_fixed_arity_commands_reject_trailing_words_before_host_access(self):
        commands = (
            "status extra", "quit extra", "exit extra",
            "shutdown extra", "audio master stop", "audio input extra", "audio output extra",
            "audio cue", "audio cue on", "set cue .out Output", "set cue .out Output With Spaces 1 2",
            "set cue .enabled on extra", "set cue .out off extra", "set cue .level",
            "set cue .level 0.2 extra", "set cue .mix", "set cue .mix 0.5 extra",
            'set master .out "USB Audio" 1 2 extra', "set 16 .out Output 1",
            "get 1 .out off", "get cue .enabled extra", "midi input extra", "midi output extra",
            "midi generic Keyboard extra", "midi generic stop Keyboard extra",
            "midi beatstep BeatStep extra", "midi beatstep stop extra",
            "midi midimix input Controller extra", "midi midimix input stop extra",
            "midi midimix leds Controller extra", "midi midimix leds stop extra",
            "midi xonek2 input Controller extra", "midi xonek2 leds stop extra",
            "seq link 1 1 extra", "seq cut 1 extra", "seq clear 1 extra",
            "track 1 clear extra", "track 1 fx clear 1 extra", "track master fx clear 1 extra",
            "ableton cut extra", "ableton link 120 extra", "clock 120 extra",
            "clock tempo 120", "clock source", "clock source internal extra",
            "clock start extra", "clock stop extra", "clock continue extra", "clock align extra",
            "set 1 .gain .5 extra", "set master .gain .5 extra", "set 1 .mute on extra",
            "set 1 .solo off extra", "get 1 .gain extra", "focus 1 extra",
            "debug on extra", "save Live Set", "load Live Set", "ps all", "ps --cpu --mem",
            "ps --all --all", "ps --unknown")
        for command in commands:
            with self.subTest(command=command):
                result, text = self.execute(command)
                self.assertIsNone(result)
                self.assertIn("Usage:", text)
                self.assertFalse(self.cli._shutdown_requested)

    def test_vst_source_commands_are_rejected_without_host_calls(self):
        host = Mock()
        self.cli.host = host
        for target in ("1", "16", "master"):
            for source in ("vst", "vst Basic", 'vst "Surge XT" --name Bass',
                           "VST /plugins/Instrument.vst3"):
                with self.subTest(target=target, source=source):
                    result, text = self.execute(f"track {target} {source}")
                    self.assertIsNone(result)
                    self.assertIn("Error:", text)
                    self.assertEqual(host.mock_calls, [])

    def test_removed_vst_help_topic_is_unavailable(self):
        _, text = self.execute("help track vst")
        self.assertIn("No help for", text)
        self.assertNotIn("Usage:", text)

    def test_removed_commands_are_unavailable(self):
        for command in ("deps", "about", "midimix", "beatstep", "tempo", "transport"):
            with self.subTest(command=command):
                _, text = self.execute(command)
                self.assertIn("Unknown syntax", text)
                _, text = self.execute(f"help {command}")
                self.assertIn("No help for", text)

    def test_empty_deck_path_never_loads_the_working_directory(self):
        self.host.prepare_deck_load = Mock()
        for suffix in ("", " --no-sync-filter", " --bpm-hint 120 --name Bass"):
            with self.subTest(suffix=suffix):
                _, text = self.execute('track 1 deck ""' + suffix)
                self.assertIn("Error:", text)
                self.host.prepare_deck_load.assert_not_called()

    def test_track_and_master_effects_resolve_multiword_plugin_names(self):
        self.host.load_effect = Mock()
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "Room Reverb.vst3"
            bundle.mkdir()
            with patch("vcpi.commands.assets.vst_search_dirs", return_value=[Path(directory)]):
                for target, index in (("1", 0), ("16", 15), ("master", None)):
                    for source in ("Room Reverb", '"Room Reverb"', shlex.quote(str(bundle))):
                        for suffix, name in (("", None), (' --name "Live Room"', "Live Room")):
                            with self.subTest(target=target, source=source, name=name):
                                _, text = self.execute(f"track {target} fx {source}{suffix}")
                                self.assertNotIn("Error:", text)
                                self.host.load_effect.assert_called_once_with(str(bundle), index, name)
                                self.host.load_effect.reset_mock()

    def test_malformed_quotes_are_errors_not_exceptions(self):
        for command in ("track", "get", "set", "focus", "audio", "midi", "midi midimix input",
                        "note", "seq", "ableton", "clock", "save", "load", "ps", "help"):
            _, text = self.execute(command + ' "unterminated')
            self.assertIn("Error:", text)

    def test_source_labels_are_explicit_single_shell_arguments(self):
        for source, count in (("'/music/song.flac'", 1), ("'VCV patch'", 1)):
            tokens, label = source_args(shlex.split(source + ' --name "Live Voice"'), count)
            self.assertEqual(tokens, shlex.split(source))
            self.assertEqual(label, "Live Voice")
            for suffix in (' "Legacy Label"', " --name", " --name a b", " --other x",
                           " --name a --name b"):
                with self.assertRaises(ValueError):
                    source_args(shlex.split(source + suffix), count)
        for text in ("Surge XT", '"Surge XT"'):
            self.assertEqual(parse_named_source(text + ' --name "Live Voice"'),
                             ("Surge XT", "Live Voice"))

    def test_named_sessions_use_user_config_and_leave_legacy_saves_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            work = home / "checkout"
            legacy = work / "sessions" / "Live Set.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text('{"label": "legacy"}')
            named = home / ".config/vcpi/sessions/Live Set.json"
            automatic = home / "custom-autosave.json"
            self.host.loaded_session_path = None
            self.host.save_session = lambda path=automatic: persistence.save(self.host, path)
            self.host.restore_session = Mock(return_value=RestoreResult())
            self.engine.sync_state = Mock()
            with patch.dict("os.environ", HOME=directory), \
                    patch("vcpi.commands.assets.Path.cwd", return_value=work), \
                    patch.object(persistence, "_snapshot", return_value={"label": "initial"}) as snapshot:
                self.execute('save "Live Set"')
                self.assertEqual(json.loads(named.read_text()), {"label": "initial"})
                self.assertFalse(automatic.exists())
                self.assertIn("Usage:", self.execute('save "Live Set" extra')[1])
                self.execute('load "Live Set.json"')
                self.host.restore_session.assert_called_once_with(str(named))
                self.assertEqual(json.loads(automatic.read_text()), {"label": "initial"})
                snapshot.return_value = {"label": "edited"}
                self.assertIn("Usage:", self.execute('save ""')[1])
                self.assertEqual(json.loads(named.read_text()), {"label": "initial"})
                self.execute("save")
                self.assertEqual(json.loads(named.read_text()), {"label": "edited"})
                self.assertEqual(json.loads(automatic.read_text()), {"label": "initial"})
                self.assertEqual(json.loads(legacy.read_text()), {"label": "legacy"})

    def test_save_and_load_preserve_explicit_session_path_case(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Live Set.JSON"
            self.host.save_session = lambda destination=path: Path(destination).write_text("{}")
            self.host.restore_session = Mock(return_value=RestoreResult())
            argument = shlex.quote(str(path))
            self.assertIn(f"Saved to {path}", self.execute(f"save {argument}")[1])
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertIn(f"Loaded from {path}", self.execute(f"load {argument}")[1])
            self.host.restore_session.assert_called_once_with(str(path))



if __name__ == "__main__":
    unittest.main()
