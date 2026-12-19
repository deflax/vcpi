"""Routing, metadata, and controller destinations from cached state only."""

import copy
import io
import json
import re
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, PropertyMock, patch

from rich.console import Console

from vcpi.audio.cue import CueStatus
from vcpi.audio.outputs import OutputRouting
from vcpi.audio.routes import AudioRoute
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.commands.cli import HostCLI
from vcpi.commands.midi_setup import MIDI_SETUP_REQUEST
from vcpi.models import NUM_TRACKS, InstrumentTrack, ScreenPages, TrackFocus
from vcpi.sequencer import SequenceBank
from vcpi.presentation.signal_flow import build_flow_snapshot, render_flow_snapshot
from vcpi.presentation import flow_display
from vcpi.presentation.show_request import parse_show
from vcpi.server import VcpiServer
from vcpi.link import LinkSync
from vcpi.timeline import MusicalTimeline
from vcpi.controllers.beatstep_pro import BeatStepProController
from vcpi.controllers.xone_k2 import XoneK2Controller


class FlowTests(unittest.TestCase):
    def setUp(self):
        instrument = PluginSnapshot(
            1, name="Synth", descriptive_name="Polyphonic lead synthesizer",
            manufacturer_name="Synth Vendor", category="Instrument",
            version="1.2.3", identifier="synth-unique-id",
            reported_latency_samples=37, info_type="VST3",
            path_to_plugin_file="/plugins/lead.vst3", parameters={
                "cutoff": ParameterSnapshot(range=(20, 20000), is_automatable=True),
                "enabled": ParameterSnapshot(kind="bool", is_automatable=True,
                                             is_boolean=True, is_discrete=True),
                "mode": ParameterSnapshot(kind="enum", valid_values=("Soft", "Hard"),
                                          is_automatable=True, is_discrete=True),
                "unmapped": ParameterSnapshot(range=(0, 1)),
            }, values={"cutoff": 880.0, "enabled": True, "mode": "Hard"})
        effect = PluginSnapshot(
            2, name="Delay", descriptive_name="Stereo tape delay",
            manufacturer_name="Delay Vendor", category="Delay",
            version="2.3.4", identifier="delay-unique-id",
            reported_latency_samples=53, info_type="VST3",
            path_to_plugin_file="/plugins/delay.vst3", parameters={
                "effect_mix": ParameterSnapshot(range=(0, 1), is_automatable=True),
            })
        master = PluginSnapshot(
            3, name="Limiter", descriptive_name="Master peak limiter",
            manufacturer_name="Limiter Vendor", category="Dynamics",
            version="3.4.5", identifier="limiter-unique-id",
            reported_latency_samples=71, info_type="VST3",
            path_to_plugin_file="/plugins/limiter.vst3", parameters={
                "bypass": ParameterSnapshot(kind="bool", is_boolean=True, is_discrete=True),
            })
        self.track = InstrumentTrack("Lead", "lead.vst3", instrument, effects=[effect], source_type="vcv")
        self.engine = SimpleNamespace(
            tracks=[self.track] + [None] * (NUM_TRACKS - 1), master_effects=[master], master_gain=1.0,
            channel_map={0: 0, 15: 15}, _failure=None, _closed=False, _health=[1, 0],
            audio_output_name="Output", audio_output_index=0, backend_label="", sample_rate=48000,
            buffer_size=256, output_channels=2,
        )
        self.host = SimpleNamespace(
            engine=self.engine, channel_map=self.engine.channel_map,
            midi=SimpleNamespace(inputs=[SimpleNamespace(port_name="Keyboard")],
                                 midimix=SimpleNamespace(input_port_name="Mixer", output_port_name=None, bank_offset=0)),
            sequencer=SimpleNamespace(banks=[SequenceBank([60], linked_track=15)] + [None]*15,
                                      _running=True),
            link=LinkSync(),
            outputs=SimpleNamespace(master_route=AudioRoute("Output", "ALSA"), cue=SimpleNamespace(snapshot=CueStatus),
                                    route_is_active=lambda route, *, running: running),
        )
        self.host.timeline = MusicalTimeline(self.host.link)
        self.host.track_focus = TrackFocus()
        self.host.screen_pages = ScreenPages()
        self.host.midi.beatstep = BeatStepProController(
            self.engine, self.host.timeline, self.host.track_focus, self.host.screen_pages)
        self.host.midi.xonek2 = XoneK2Controller(self.engine, self.host.timeline, self.host.track_focus, self.host.screen_pages)

    def section(self, section_id):
        return next(section for section in build_flow_snapshot(self.host)["sections"]
                    if section["id"] == section_id)

    def rows(self, section_id):
        return [row for section in build_flow_snapshot(self.host)["sections"]
                if section["id"] == section_id or section.get("parent") == section_id
                for row in section["rows"]]

    def track_state(self):
        return next(row[1] for row in self.rows("track1") if row[0] == "State")

    def test_overview_keeps_all_sixteen_tracks(self):
        snapshot = build_flow_snapshot(self.host)
        overview = next(section for section in snapshot["sections"] if section["id"] == "overview")
        self.assertEqual(overview["columns"], ["Stage", "Source / path", "Routes / value", "State"])
        labels = [row[0] for row in overview["rows"]]
        self.assertEqual([label for label in labels if label.startswith("Track ")],
                         [f"Track {index}" for index in range(1, 17)])
        self.assertTrue({"Master", "Master output", "Controls", "Clock"} <= set(labels))
        rendered = render_flow_snapshot(snapshot, "overview")
        self.assertLess(rendered.index("not live meters"), rendered.index("Track 1"))
        self.assertTrue(rendered.splitlines()[-1].startswith("Problems "))
        output = io.StringIO()
        flow_display.display_flow(Console(file=output, width=100), snapshot)
        rich = output.getvalue().rstrip()
        self.assertLess(rich.index("not live meters"), rich.index("Track 1 "))
        self.assertTrue(rich.splitlines()[-1].lstrip().startswith("Problems "))
        self.assertNotIn("/plugins/", rendered)
        self.assertNotIn("worker", rendered.lower())
        self.assertNotIn(self.track.plugin.identifier, rendered)

    def test_overview_displays_cached_gain_for_loaded_tracks_and_master(self):
        self.track.gain = 0.75
        self.track.muted = True
        self.engine.tracks[2] = copy.deepcopy(self.track)
        self.engine.tracks[2].gain = 0.0
        self.engine.master_gain = 0.85
        snapshot = build_flow_snapshot(self.host)
        for width, track_bar, zero_bar, master_bar in (
                (80, "[########--]", "[----------]", "[########--]"),
                (55, "[####-]", "[-----]", "[####-]")):
            with self.subTest(width=width):
                rendered = io.StringIO()
                flow_display.display_flow(Console(file=rendered, width=width), snapshot)
                rows = rendered.getvalue().splitlines()
                first_index = next(i for i, row in enumerate(rows) if row.lstrip().startswith("Track 1 "))
                first, gauge = rows[first_index:first_index + 2]
                empty, third = (next(row for row in rows if row.lstrip().startswith(f"Track {n} "))
                                for n in (2, 3))
                self.assertIn(f"gain {track_bar} 0.75", gauge)
                self.assertIn("muted", first)
                self.assertIn("ch 1", first)
                self.assertIn("empty", empty)
                self.assertNotIn("[", empty)
                self.assertIn(f"gain {zero_bar} 0", third)
                master = next(row for row in rows if "Limiter" in row)
                self.assertIn(f"gain {master_bar} 0.85", master)
        rendered = io.StringIO()
        flow_display.display_flow(Console(file=rendered, width=39), snapshot)
        text = rendered.getvalue()
        self.assertIn("gain [####-] 0.75", text)
        self.assertIn("Routes / value: gain [####-] 0.85", text)
        plain = render_flow_snapshot(snapshot, "overview")
        self.assertRegex(plain, r"(?m)^\s*Track 1\s*\|[^|]*\|\s*ch 1\s*\|\s*muted")
        self.assertRegex(plain, r"(?m)^\s*Master\s*\|[^|]*\|\s*gain 0\.85\s*\|")
        self.assertNotIn("[########--]", plain)

    def test_numeric_display_targets_include_every_track(self):
        snapshot = build_flow_snapshot(self.host)
        console = Console(width=100)
        for number in range(1, 17):
            with self.subTest(track=number):
                with console.capture() as capture:
                    flow_display.display_flow(console, snapshot, str(number))
                self.assertEqual(re.findall(r"Track (\d+) — General", capture.get()), [str(number)])

    def test_track_groups_keep_general_midi_and_source_details_separate(self):
        self.host.sequencer.banks[0].linked_track = 0
        self.track.deck = {"tracks": [{"id": "opening", "title": "Opening"}]}
        console = Console(width=120)
        output = io.StringIO()
        cli = HostCLI(self.host, stdout=output, owns_host=False)
        heading = r"Track \d+ — (?:General|MIDI|Deck details|Patch details|Source details|Playlist)"
        for number, source_type, source_heading, detail in (
                (1, "deck", "Deck details", "Opening"),
                (1, "vcv", "Patch details", "Sound controls"),
                (1, "pd", "Patch details", "Sound controls"),
                (16, None, "Source details", "empty")):
            with self.subTest(track=number, source=source_type):
                if source_type is not None:
                    self.track.source_type = source_type
                output.seek(0)
                output.truncate()
                cli.onecmd(f"show {number}")
                with console.capture() as capture:
                    flow_display.display_flow(console, build_flow_snapshot(self.host), f"track{number}")
                labels = ["MIDI", source_heading]
                if source_type == "deck":
                    labels.append("Playlist")
                labels.append("General")
                expected = [f"Track {number} — {label}" for label in labels]
                for text in (output.getvalue(), capture.get()):
                    self.assertEqual(re.findall(heading, text), expected)
                    _, midi, source, *rest = re.split(heading, text)
                    general = rest[-1]
                    self.assertIn("Master output", general)
                    self.assertNotIn("MIDI channels", general)
                    self.assertIn("MIDI channels", midi)
                    if source_type is not None:
                        self.assertIn("Bank 1", midi)
                        self.assertIn("MIDI Mix:", midi)
                    self.assertNotIn(detail, midi)
                    if source_type == "deck":
                        self.assertIn(detail, rest[0])
                        self.assertNotIn(detail, source)
                    else:
                        self.assertIn(detail, source)
                    self.assertNotIn("MIDI channels", source)
                    self.assertNotIn(f"Track {number} FX 1", text)
                    self.assertNotIn(f"Track {number} Playlist", text)

    def test_midimix_track_view_follows_the_selected_bank(self):
        self.engine.tracks[15] = copy.deepcopy(self.track)
        rows = self.rows("track16")
        self.assertFalse(any(row[0].startswith("MIDI Mix:") for row in rows))
        self.assertIn("16", next(row[1] for row in rows if row[0] == "MIDI channels"))
        self.host.midi.midimix.bank_offset = 8
        self.assertTrue(any(row[0].startswith("MIDI Mix:") for row in self.rows("track16")))
        self.assertFalse(any(row[0].startswith("MIDI Mix:") for row in self.rows("track1")))
        right = next(row for row in self.rows("midimidimix") if row[0] == "Bank Right")
        self.assertEqual(right[2], "Tracks 9–16")
        self.assertEqual(right[3].partition(";")[0], "selected")
        self.assertIn("feedback: LED on", right[3])

    def test_overview_keeps_problem_marker_when_source_names_are_long(self):
        self.track.plugin.name = "Long source " * 30
        self.track.worker_failure = "worker crashed " * 20
        overview = self.section("overview")
        self.assertEqual(overview["cell_states"][0][-1], "error")
        text = render_flow_snapshot({"title": "Cached", "sections": [overview]}, "overview")
        self.assertIn("worker failed", text)
        self.assertRegex(text, r"\b1 blocked track\b")

    def test_deck_view_includes_operational_state_and_grid_diagnostics(self):
        self.track.source_type = "deck"
        self.track.deck = {
            "track_id": "opening", "track_title": "Opening title",
            "requested_track_id": "next", "state": "loading", "play": False,
            "position": 12, "duration": 90, "cue": 4, "pitch": -1.25,
            "nudge": 0, "bpm": 123.5, "grid_octave": -1, "sync": True, "sync_active": False,
            "sync_error": "Waiting for global clock", "error": "Could not load next song",
            "beat_offset": 0.125, "beat_confidence": 0.9,
            "playback_speed": 1.02, "beat_phase_error": -0.01,
            "loop_state": "resize queued", "loop_bars": 0.125, "active_loop_bars": 0.5,
            "tracks": [{"id": "opening", "title": "Opening title", "path": "/music/opening.wav"}],
        }
        by_label = {row[0]: row for row in self.rows("track1")}
        self.assertEqual(by_label["Deck transport"][1], "paused")
        self.assertEqual(by_label["Grid BPM"][1:], ["123.5 BPM", "source grid: x1/2"])
        self.assertIn("loading", by_label["Deck transport"][2])
        self.assertEqual(by_label["Deck loop"][1:], ["resize queued", "1/2 bars active; 1/8 selected"])
        self.assertEqual(by_label["Deck sync"][1], "requested true; active false")
        self.assertEqual(by_label["Deck sync_error"][1], "Waiting for global clock")
        self.assertEqual(by_label["Deck error"][1], "Could not load next song")
        self.assertEqual(by_label["Deck track_id"][1], "opening")
        self.assertEqual(by_label["Deck requested_track_id"][1], "next")
        self.assertEqual(self.rows("track1songs"), [["1 (current)", "Opening title", "123.5", "music"]])
        for field, expected in (("beat_offset", "0.125"), ("beat_confidence", "0.9"),
                                ("playback_speed", "1.02"), ("beat_phase_error", "-0.01")):
            self.assertEqual(by_label[f"Deck {field}"][1], expected)
        midi = {row[0]: row[1] for row in self.rows("midi")}
        self.assertEqual(midi["Deck note 63"], "nudge_down")
        self.assertEqual(midi["Deck note 64"], "nudge_up")
        self.assertIn("pitch", midi["Deck CC 20"])

    def test_failed_selection_warns_without_blocking_the_playing_deck(self):
        self.track.source_type = "deck"
        self.track.deck = {"track_id": "first", "track_title": "Opening", "requested_track_id": "second",
                           "play": True, "ready": True, "error": "Cannot open second song"}
        self.assertEqual(self.track_state(), "eligible")
        overview = self.section("overview")
        self.assertIn("Opening", overview["rows"][0][1])
        self.assertEqual(overview["cell_states"][0][-1], "healthy")
        problems = next(row[1] for row in overview["rows"] if row[0] == "Problems")
        self.assertIn("Track 1: deck selection failed", problems)
        self.assertNotIn("blocked", problems)
        source = self.section("track1source")
        index = next(i for i, row in enumerate(source["rows"]) if row[0] == "Deck selection failed")
        self.assertEqual(source["rows"][index][1:], ["Cannot open second song", "requested: second"])
        self.assertEqual(source["cell_states"][index][-1], "warning")

        self.track.deck.update(requested_track_id="first", error="Cannot decode current song")
        self.assertEqual(self.track_state(), "deck error: Cannot decode current song")
        self.assertEqual(self.section("overview")["cell_states"][0][-1], "error")

    def test_deck_pitch_uses_applied_speed(self):
        self.track.source_type = "deck"
        for sync, speed, expected in ((True, 1.25, "+25.00%"), (False, 0.98, "-2.00%"),
                                      (True, None, "not cached")):
            self.track.deck = {"pitch": -1.25, "sync": sync, "sync_active": sync}
            if speed is not None:
                self.track.deck["playback_speed"] = speed
            with self.subTest(sync=sync, speed=speed):
                rows = {row[0]: row[1] for row in self.rows("track1")}
                self.assertEqual(rows["Deck pitch"], "-1.25 %")
                self.assertEqual(rows["Effective pitch"], expected)

    def test_deck_bpm_distinguishes_pending_and_unavailable_grid(self):
        self.track.source_type = "deck"
        for state, bpm, expected in (("loading", 0, "analyzing"), ("ready", 0, "unavailable"),
                                     ("ready", None, "unavailable"), ("ready", 128, "128 BPM")):
            with self.subTest(state=state, bpm=bpm):
                self.track.deck = {"state": state, "bpm": bpm}
                rows = {row[0]: row[1] for row in self.rows("track1")}
                self.assertEqual(rows["Grid BPM"], expected)

    def test_show_audio_identifies_live_primary_device_even_with_only_cue_open(self):
        self.host.outputs.master_route = None
        self.host.outputs.cue.snapshot = lambda: CueStatus(route=AudioRoute("Phones", "ALSA"))
        stats = dict(running=True, output_index=7, output_name="USB Phones", backend_label="ALSA",
                     master_gain=1.0, realtime={}, callback_count=10, render_errors=0,
                     underruns=0, deadline_misses=0, output_peak=0.0)
        self.engine.request = Mock(return_value={"output": stats, "tracks": []})
        for running in (True, False):
            with self.subTest(running=running):
                stats["running"] = running
                output = io.StringIO()
                HostCLI(self.host, stdout=output, owns_host=False).onecmd("show audio")
                text = output.getvalue()
                self.assertRegex(text, rf"(?m)^\s*Stream running\s+\|\s+{str(running).lower()}$")
                device = "USB Phones (index 7)" if running else "closed"
                self.assertRegex(text, rf"(?m)^\s*Primary device\s+\|\s+{re.escape(device)}$")
                if not running:
                    self.assertNotIn("USB Phones", text)

    def test_show_deck_reads_cached_state_and_full_paths_are_opt_in(self):
        self.track.source_type = "deck"
        self.track.path = "session:previous"
        self.track.plugin.path_to_plugin_file = self.track.path
        self.track.deck = {
            "bank_path": "session:current",
            "track_id": "first", "requested_track_id": "second",
            "track_title": "Opening", "bpm": 125, "play": True,
            "tracks": [{"id": "first", "path": "/music/opening.wav"}],
        }
        self.engine.request = Mock(side_effect=AssertionError("read must be cache-only"))
        output = io.StringIO()
        cli = HostCLI(self.host, stdout=output, owns_host=False)
        cli.onecmd("show 1")
        text = output.getvalue()
        self.assertIn("Playlist locator", text)
        self.assertEqual(text.count("session:current"), 1)
        self.assertNotIn("session:previous", text)
        self.assertNotIn("Source path", text)
        self.assertIn("125 BPM", text)
        self.assertRegex(text, r"1 \(current\)\s*\|\s*opening\.wav\s*\|\s*125\s*\|\s*music")
        self.assertNotIn("/music/opening.wav", text)
        self.assertIn("second", text)
        output.seek(0)
        output.truncate()
        cli.onecmd("show 1 playlist")
        self.assertIn("/music/opening.wav", output.getvalue())
        self.assertIn("first", output.getvalue())

        snapshot = build_flow_snapshot(self.host)
        self.assertNotIn("== Track 1 Playlist ==", render_flow_snapshot(snapshot))
        console = Console(width=100)
        with console.capture() as capture:
            flow_display.display_flow(console, snapshot, "track1playlist")
        self.assertIn("/music/opening.wav", capture.get())
        self.engine.request.assert_not_called()

    def test_deck_playlist_keeps_applied_selection_and_per_song_analysis_distinct(self):
        self.track.source_type = "deck"
        self.track.name = "first-filename"
        self.track.deck = {
            "track_id": "current", "track_title": "Playing", "bpm": 166,
            "requested_track_id": "next", "state": "loading",
            "analyzing_track_id": "next",
            "song_labels": {"current": "DJ - Playing", "next": "DJ - Next"},
            "song_bpms": {"current": 166, "next": None, "slow": 83, "silent": 0,
                          "waiting": None, "tied": 83},
            "tracks": [{"id": key, "title": title, "path": f"/music/{key}.wav"}
                       for key, title in (("current", "Playing"), ("next", "Next"),
                                          ("slow", "Slow"), ("silent", "Silent"),
                                          ("waiting", "Waiting"), ("tied", "Same Tempo"))],
        }
        routes = {row[0]: row[1] for row in self.rows("midi")}
        self.assertEqual(routes["MIDI channel 1"], "Track 1: DJ - Playing")
        self.assertEqual(self.rows("track1songs"), [
            ["3", "Slow", "83", "music"],
            ["6", "Same Tempo", "83", "music"],
            ["1 (current)", "DJ - Playing", "166", "music"],
            ["2 (requested)", "DJ - Next", "analyzing", "music"],
            ["4", "Silent", "unavailable; excluded", "music"],
            ["5", "Waiting", "pending analysis", "music"],
        ])
        self.assertEqual([row[0] for row in self.rows("track1playlist")],
                         ["3", "6", "1 (current)", "2 (requested)", "4", "5"])
        # A prepared/requested entry does not become current until commit.
        self.track.deck.update(track_id="next", requested_track_id="next",
                               track_title="Next", state="ready", bpm=174,
                               analyzing_track_id="")
        self.track.deck["song_bpms"]["next"] = 174
        rows = self.rows("track1songs")
        self.assertEqual(rows[2][0], "1")
        self.assertEqual(rows[3], ["2 (current)", "DJ - Next", "174", "music"])
        routes = {row[0]: row[1] for row in self.rows("midi")}
        self.assertEqual(routes["MIDI channel 1"], "Track 1: DJ - Next")
        self.track.deck["sync_filter"] = False
        rows = {row[0]: row for row in self.rows("track1")}
        self.assertEqual(rows["Deck selection filter"][1], "off")
        self.assertEqual(self.rows("track1songs")[4][2], "unavailable")

    def test_playlist_keeps_artist_and_order_across_source_folders(self):
        self.track.source_type = "deck"
        album = "DJ Koncept - Pacific Perception LP"
        self.track.deck = {
            "song_bpms": {"a": 120, "b": 122, "c": 121},
            "tracks": [
                {"id": "a", "title": f"{album} - Black Ice", "path": f"/music/{album}/black-ice.flac"},
                {"id": "b", "title": f"{album} - Inspiration", "path": f"/music/{album}/inspiration.flac"},
                {"id": "c", "title": "DJ Mix - Separate Title", "path": "/music/Singles/mix.flac"},
                {"id": "d", "title": "No cached path"},
            ],
        }
        snapshot = build_flow_snapshot(self.host)
        console = Console(width=100)
        with console.capture() as capture:
            flow_display.display_flow(console, snapshot, "track1")
        playlist = capture.get().split("Track 1 — Playlist", 1)[1].split("Track 1 — General", 1)[0]
        self.assertEqual([line.split() for line in playlist.splitlines() if re.match(r"\s*\d+\s", line)], [
            f"1 DJ Koncept - Black Ice 120 {album}".split(),
            "3 DJ Mix - Separate Title 121 Singles".split(),
            f"2 DJ Koncept - Inspiration 122 {album}".split(),
            "4 No cached path pending analysis —".split(),
        ])
        self.assertNotIn("/music/", playlist)
        self.assertEqual(self.rows("track1playlist")[0][1], f"{album} - Black Ice")

    def test_output_eligibility_tracks_independent_blockers(self):
        self.assertEqual(self.track_state(), "eligible")
        for field, value, reason in (
            ("muted", True, "muted"), ("enabled", False, "disabled"),
            ("worker_failure", "worker crashed", "worker crashed"), ("gain", 0, "gain zero"),
        ):
            original = getattr(self.track, field)
            setattr(self.track, field, value)
            self.assertIn(reason, self.track_state())
            self.assertNotIn("eligible", self.track_state())
            setattr(self.track, field, original)
        self.engine.tracks[1] = InstrumentTrack("Solo", "", PluginSnapshot(3), solo=True, enabled=False,
                                                source_type="vcv")
        self.assertEqual(self.track_state(), "eligible")
        self.engine.tracks[1].enabled = True
        self.assertIn("solo-excluded", self.track_state())
        self.track.solo = True
        self.assertEqual(self.track_state(), "eligible")
        self.engine._failure = "owner crashed"
        self.assertIn("audio owner failed", self.track_state())
        self.assertEqual(self.section("track1")["cell_states"][0][-1], "error")

    def test_track_output_separates_direct_hardware_from_the_master_mix(self):
        outputs = self.host.outputs
        route = AudioRoute("Mixer USB", "ALSA", (3, 4))
        outputs.direct_preferences = {}
        outputs.direct_routes = {}
        outputs.direct_errors = {}
        outputs.route_is_active = lambda route, *, running: running

        def output_rows():
            return {row[0]: row[1:] for row in self.rows("track1")
                    if row[0] in {"Direct output", "Master output"}}

        master = ["Output (ALSA) ch 1 2", "via track mixer and master bus"]
        direct = ["Mixer USB (ALSA) ch 3 4", "active; post-insert, pre-EQ/fader"]
        self.assertEqual(output_rows(), {"Master output": master})
        outputs.direct_preferences[0] = route
        outputs.direct_routes[0] = route
        self.assertEqual(output_rows(), {"Direct output": direct, "Master output": master})
        outputs.master_route = None
        self.assertEqual(output_rows(), {"Direct output": direct, "Master output": ["closed", "internal mix only"]})
        # A saved route does not count as active when the audio stream stops.
        self.engine._health[0] = 0
        self.assertEqual(output_rows(), {"Direct output": [direct[0], "waiting"],
                                        "Master output": ["closed", "audio stopped"]})
        self.engine._health[0] = 1
        outputs.direct_routes.clear()
        outputs.direct_errors[0] = "device disconnected"
        self.assertEqual(output_rows(), {"Direct output": [direct[0], "waiting: device disconnected"],
                                        "Master output": ["closed", "internal mix only"]})

    def test_cue_only_reports_eligible_track_without_master_hardware(self):
        self.host.outputs.master_route = None
        self.track.muted = True
        self.host.outputs.cue.snapshot = lambda: CueStatus(route=AudioRoute("Phones", "ALSA"), armed=True)
        section = self.section("audio")
        states = {row[0]: (row[1:], tokens[-1])
                  for row, tokens in zip(section["rows"], section["cell_states"])}
        self.assertEqual(states["Master output"], (["closed", "stopped"], "warning"))
        self.assertEqual(states["Headphone cue"][1], "healthy")
        self.assertEqual(self.track_state(), "eligible")
        rows = {row[0]: row[1:] for row in self.rows("track1")}
        self.assertEqual(rows["Headphone cue"], ["Phones (ALSA) ch 1 2", "eligible via focused track"])
        overview = {row[0]: row[-1] for row in self.rows("overview")}
        self.assertEqual(overview["Track 1"], "eligible: cue")
        self.assertEqual(overview["Problems"], "-")

    def test_failed_secondary_master_is_not_active_while_direct_runs(self):
        outputs = OutputRouting(self.engine, self.host.track_focus)
        self.host.outputs = outputs
        mixer = AudioRoute("Mixer USB", "ALSA", (3, 4))
        master = AudioRoute("Main DAC", "ALSA")
        outputs.master_route = outputs.master_preference = master
        outputs._primary = (mixer.endpoint,)
        outputs.direct_routes[0] = outputs.direct_preferences[0] = mixer
        sink = SimpleNamespace(error=None)
        outputs._secondary[master.hostapi_name, master.name] = sink
        rows = {row[0]: row[1:] for row in self.rows("overview")}
        self.assertEqual(rows["Track 1"][-1], "eligible: master/direct")
        self.assertEqual(rows["Master output"][0], "Main DAC (ALSA) ch 1 2")
        sink.error = "device disconnected"
        rows = {row[0]: row[1:] for row in self.rows("overview")}
        self.assertEqual(rows["Track 1"][-1], "eligible: direct")
        self.assertEqual(rows["Master output"][0], "closed")
        rows = {row[0]: row[1:] for row in self.rows("master")}
        self.assertEqual(rows["Master output"][0], "closed")
        self.assertTrue(rows["Chain"][-1].endswith("-> master mix"))

    def test_headphone_cue_failure_does_not_mark_master_failed(self):
        self.track.muted = True
        self.host.outputs.cue.snapshot = lambda: CueStatus(route=AudioRoute("K2", "ALSA"), armed=True)
        cue = next(row for row in self.rows("audio") if row[0] == "Headphone cue")
        self.assertIn("Track 1: Lead (post-EQ, pre-fader); level 0.1", cue[-1])
        self.assertNotIn("no eligible track input", cue[-1])
        self.host.outputs.cue.snapshot = lambda: CueStatus(error="cue output disconnected")
        rows = {row[0]: row[1:] for row in self.rows("audio")}
        self.assertEqual(rows["Headphone cue"][-1], "cue output disconnected")
        self.assertEqual(rows["Master output"][-1], "running")

    def test_headphone_cue_handles_each_tap_and_zero_level(self):
        self.track.muted = True
        self.engine.tracks[1] = InstrumentTrack("Solo", "", PluginSnapshot(3), solo=True, source_type="vcv")
        for enabled, master_gain, mix, level, has_input in (
            (False, 1, 0, 0.1, False), (True, 0, 1, 0.1, False),
            (False, 0, 0.5, 0.1, False), (False, 1, 0.5, 0.1, True),
            (True, 0, 0.5, 0.1, True), (True, 1, 0, 0.1, True),
            (True, 1, 1, 0, False),
        ):
            with self.subTest(enabled=enabled, master_gain=master_gain, mix=mix, level=level):
                self.track.enabled = enabled
                self.engine.master_gain = master_gain
                cue = CueStatus(route=AudioRoute("Phones", "ALSA"), armed=True, mix=mix, level=level)
                self.host.outputs.cue.snapshot = lambda: cue
                section = self.section("audio")
                state, token = next((row[-1], tokens[-1])
                                    for row, tokens in zip(section["rows"], section["cell_states"])
                                    if row[0] == "Headphone cue")
                self.assertEqual("post-EQ, pre-fader" in state, mix < 1)
                self.assertEqual("master mix" in state, mix > 0)
                self.assertEqual("no eligible track input" in state, level > 0 and not has_input)
                self.assertEqual("level zero" in state, level == 0)
                self.assertEqual(token, "healthy" if has_input else "warning")

    def test_mapping_targets_survive_muting_and_controller_disconnect(self):
        self.track.muted = True
        connected = self.rows("midimidimix")
        knob = next(row for row in connected if row[0] == "Track 1 knob 1")
        self.assertEqual(knob[2], "Track 1 high EQ")
        self.assertEqual(knob[-1], "mapped")
        self.host.midi.midimix.input_port_name = None
        disconnected = self.rows("midimidimix")
        knob = next(row for row in disconnected if row[0] == "Track 1 knob 1")
        self.assertEqual(knob[2], "Track 1 high EQ")
        self.assertEqual(knob[-1], "disconnected: controller input disconnected")

    def test_track_contains_relevant_bindings_from_both_controllers(self):
        self.engine.tracks[0], self.engine.tracks[4] = None, self.track
        self.host.track_focus.select(4)
        self.track.source_type = "deck"
        self.track.plugin = PluginSnapshot(1, name="Deck", parameters={
            "index": ParameterSnapshot(kind="int", range=(1, 1)),
            "seek": ParameterSnapshot(range=(0, 90), units="s"),
            "phase_offset": ParameterSnapshot(range=(-0.5, 0.5), units="beats"),
        })
        self.track.deck = {"play": True, "duration": 90, "position": 12,
                           "tracks": [{"id": "opening", "title": "Opening"}]}
        with patch.object(BeatStepProController, "input_port_name",
                          new_callable=PropertyMock, return_value="BeatStep"):
            rows = self.rows("track5")
            global_pad = next(row for row in self.rows("midibeatstep") if row[0] == "Pad 1")
        self.assertEqual(global_pad[2], "Track 5: play_toggle")
        self.assertIn(f"{global_pad[1]}; {global_pad[-1]}",
                      next(row[2] for row in rows if row[0] == "BeatStep Pro: Pad 1"))
        route = next(row for row in rows if row[0] == "BeatStep Pro: SEQ1")
        self.assertEqual(route[1:], ["ch 1", "unsupported: deck ignores sequencer notes"])
        labels = [row[0] for row in rows]
        self.assertTrue(any(label.startswith("MIDI Mix:") for label in labels))
        self.assertTrue(any(label.startswith("BeatStep Pro:") for label in labels))
        self.assertTrue(any("play_toggle" in row[1] for row in rows))
        self.assertTrue(any(label.startswith("MIDI Mix:") and "low EQ" in row[1]
                            for label, row in zip(labels, rows)))
        self.assertTrue(any(label.startswith("BeatStep Pro:") and "phase_offset" in row[1]
                            for label, row in zip(labels, rows)))
        self.assertFalse(any("Track 2" in row[0] for row in rows))

    def test_midi_reports_configured_and_unused_routes(self):
        rows = self.rows("midi")
        channel = next(row for row in rows if row[0] == "MIDI channel 16")
        bank = next(row for row in rows if row[0] == "Sequencer bank 1")
        self.assertIn("Track 16", channel[1])
        self.assertIn("empty", channel[2])
        self.assertIn("Track 16", bank[1])
        self.assertIn("empty", bank[2])
        self.assertEqual(sum(row[0].startswith("MIDI channel ") for row in rows), 16)
        self.assertEqual(next(row[1] for row in rows if row[0] == "Unused channels"), "14")
        self.assertEqual(sum(row[0].startswith("Sequencer bank ") for row in rows), 16)
        self.assertIn("C4 (60)", bank[2])
        self.assertIn(["Bank 1", "C4 (60)", "velocity 100"], self.rows("track16midi"))
        beatstep_routes = [row for row in self.rows("midibeatstep") if row[0] in {"SEQ1", "SEQ2", "DRUM"}]
        self.assertEqual([row[:3] for row in beatstep_routes], [
            ["SEQ1", "ch 1", "Track 5: empty"],
            ["SEQ2", "ch 2", "Track 6: empty"],
            ["DRUM", "ch 10", "Track 7: empty"],
        ])
        self.assertIn(["BeatStep Pro: SEQ2", "ch 2", beatstep_routes[1][-1]], self.rows("track6midi"))
        self.assertIn("disconnected", beatstep_routes[1][-1])
        xone_tempo = next(row for row in self.rows("midixonek2") if row[2] == "Shared tempo")
        self.assertEqual(xone_tempo[1], "ch 15 Note 31 + CC 21")
        self.assertIn("0.1 BPM per step", xone_tempo[3])
        tap_tempo = next(row for row in self.rows("midixonek2") if row[2] == "Tap tempo")
        self.assertEqual(tap_tempo[:3], ["Exit Setup", "ch 15 Note 15", "Tap tempo"])
        self.assertIn("LED follows shared clock", tap_tempo[3])
        self.host.timeline.select_source("beatstep")
        tap_tempo = next(row for row in self.rows("midixonek2") if row[2] == "Tap tempo")
        self.assertIn("requires internal clock", tap_tempo[-1])

    def test_show_midi_groups_general_routes_and_controller_details(self):
        self.host.midi.midimix.output_port_name = "Mixer LEDs"
        output = io.StringIO()
        cli = HostCLI(self.host, stdout=output, owns_host=False)
        snapshot = build_flow_snapshot(self.host)
        console = Console(width=130)
        heading = r"^[ \t]*(?:== )?(MIDI routing & sequencer|MIDI Mix|BeatStep Pro|Xone:K2)(?: ==)?[ \t]*$"
        general = ("MIDI routing & sequencer", "MIDI channel 1")
        midimix = ("MIDI Mix", "Mixer LEDs")
        beatstep = ("BeatStep Pro", "SEQ1")
        xonek2 = ("Xone:K2", "Tap tempo")
        for args, groups in (("midi", (midimix, beatstep, xonek2, general)),
                             ("midi midimix", (midimix,)), ("midi beatstep", (beatstep,)),
                             ("midi xonek2", (xonek2,)), ("all", (general, midimix, beatstep, xonek2))):
            with self.subTest(args=args):
                output.seek(0)
                output.truncate()
                cli.onecmd(f"show {args}")
                with console.capture() as capture:
                    flow_display.display_flow(console, snapshot, parse_show(args))
                for text in (output.getvalue(), capture.get()):
                    parts = re.split(heading, text, flags=re.MULTILINE)
                    self.assertEqual(parts[1::2], [title for title, _ in groups])
                    for body, (_, marker) in zip(parts[2::2], groups):
                        self.assertIn(marker, body)
                    for _, marker in (group for group in (general, midimix, beatstep, xonek2) if group not in groups):
                        self.assertNotIn(marker, text)

    def test_external_fields_are_literal_in_plain_and_rich_flow_layouts(self):
        snapshot = {
            "title": "Flow\x1b", "sections": [{
                "id": "track1", "title": "Set\x7f", "description": "Path\x9b",
                "columns": ["Key\x08", "Label\t"], "rows": [["DJ\r", "Café\n[red]\x07"]],
            }],
        }
        outputs = [render_flow_snapshot(snapshot, "track1")]
        for width in (120, 19):
            console = Console(width=width, color_system=None)
            with console.capture() as capture:
                flow_display.display_flow(console, snapshot, "track1")
            outputs.append(capture.get())
        for text in outputs:
            with self.subTest(output=text):
                compact = "".join(text.split())
                for field in (r"Flow\x1b", r"Set\x7f", r"Path\x9b", r"Key\x08", r"Label\t",
                              r"DJ\r", r"Café\n[red]\x07"):
                    self.assertIn(field, compact)
                self.assertNotRegex(text, r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")

    def test_show_colors_switch_values_but_not_track_numbers_or_midi_velocities(self):
        self.track.muted = True
        self.track.plugin.parameters["switch"] = ParameterSnapshot(kind="enum", valid_values=("0", "1"))
        self.track.plugin.values["switch"] = "0"
        snapshot = build_flow_snapshot(self.host)
        for view in ("track1", "midimidimix"):
            with self.subTest(view=view):
                output = io.StringIO()
                console = Console(file=output, width=160, force_terminal=True, color_system="standard",
                                  no_color=False)
                flow_display.display_flow(console, snapshot, view)
                text = output.getvalue()
                self.assertIn("\x1b[32mtrue\x1b[0m", text)
                self.assertIn("\x1b[31mfalse\x1b[0m", text)
                # Only the binary mapping's current value and two choices get digit colours.
                digits = re.findall(r"\x1b\[(?:31|32)m([01])\x1b\[0m", text)
                self.assertEqual(digits, ["0", "0", "1"] if view == "track1" else [])

    def test_track_view_includes_metadata_and_worker_diagnostics(self):
        rows = self.rows("track1")
        labels = {row[0] for row in rows}
        self.assertTrue({"State", "Chain", "MIDI channels", "Sequencer banks", "Mixer", "Master output"} <= labels)
        self.assertTrue({"Worker", "Worker buffering"} <= labels)
        self.assertNotIn("Source path", labels)
        self.assert_plugin_metadata(rows, self.track.plugin, (4, 3, 1, 2))

    def test_patch_paths_stay_distinct_from_plugin_path(self):
        for source, label in (("vcv", "VCV patch"), ("pd", "PD patch")):
            with self.subTest(source=source):
                self.track.source_type = source
                patch_path = f"/patches/lead.{source}"
                with patch.object(self.track, f"{source}_patch_path", patch_path):
                    rows = {row[0]: row[1] for row in self.rows("track1")}
                self.assertEqual(rows["Path"], self.track.plugin.path_to_plugin_file)
                self.assertEqual(rows[label], patch_path)

    def assert_plugin_metadata(self, rows, plugin, counts):
        text = "\n".join(" ".join(row) for row in rows)
        for value in (plugin.name, plugin.descriptive_name, plugin.manufacturer_name,
                      plugin.category, plugin.version, plugin.identifier, plugin.info_type,
                      plugin.path_to_plugin_file, str(plugin.reported_latency_samples)):
            with self.subTest(metadata=value):
                self.assertIn(value, text)
        by_field = {row[0].strip().lower(): row[1] for row in rows}
        self.assertEqual(by_field["path"], plugin.path_to_plugin_file)
        for field, count in zip(("reported parameters", "automatable parameters (reported)",
                                 "boolean parameters (reported)", "discrete parameters (reported)"), counts):
            self.assertEqual(by_field[field], str(count))
        self.assertEqual(by_field["sound controls"], str(counts[0]))

    def test_effect_views_include_full_metadata(self):
        snapshot = build_flow_snapshot(self.host)
        sections = {section["id"]: section for section in snapshot["sections"]}
        for section_id, plugin, counts in (
                ("track1fx1", self.track.effects[0], (1, 1, 0, 0)),
                ("masterfx1", self.engine.master_effects[0], (1, 0, 1, 1))):
            with self.subTest(section=section_id):
                self.assert_plugin_metadata(sections[section_id]["rows"], plugin, counts)
                self.assertIn(plugin.identifier, render_flow_snapshot(snapshot, section_id))
                self.assertIn(plugin.identifier, render_flow_snapshot(snapshot))

    def test_audio_is_output_configuration_not_repeated_track_chains(self):
        rows = self.rows("audio")
        self.assertTrue({"Master output", "Backend", "Primary stream", "Problems", "Scope"} <= {row[0] for row in rows})
        self.assertFalse(any(row[0].startswith("Track ") for row in rows))
        self.assertNotIn(self.track.plugin.name, str(rows))


    def test_snapshot_is_cached_only_and_does_not_mutate_plugins(self):
        forbidden = Mock(side_effect=AssertionError("flow requested live state or mutation"))
        self.engine.request = forbidden
        self.engine.set_parameter = forbidden
        original = copy.deepcopy((self.track, self.engine.master_effects))
        with patch("vcpi.midi.list_midi_input_ports", forbidden), \
                patch("vcpi.midi.list_midi_output_ports", forbidden):
            snapshot = build_flow_snapshot(self.host)
            render_flow_snapshot(snapshot)
        forbidden.assert_not_called()
        self.assertEqual((self.track, self.engine.master_effects), original)

    def controller_panel(self, name):
        output, _ = VcpiServer(self.host, Path("unused.sock"))._run_command(
            MIDI_SETUP_REQUEST + " " + json.dumps({"controller": name}), "controller-inspection")
        return json.loads(output)

    def test_controller_panel_observes_selected_mixer_bank_and_cached_ports_only(self):
        forbidden = Mock(side_effect=AssertionError("controller inspection requested unrelated live state"))
        self.host.midi.generic_input_options = self.engine.request = forbidden
        self.host.midi.beatstep.control_bindings = self.host.midi.xonek2.control_bindings = forbidden
        self.host.midi.preferred_midimix_ports = {"output": "Saved LEDs"}
        self.engine.tracks[8] = self.track
        self.host.midi.midimix.bank_offset = 8
        view = self.controller_panel("midimix")
        self.assertEqual(view["input"]["port"], "Mixer")
        self.assertEqual(view["led"], {"port": None, "preferred": "Saved LEDs"})
        knob = next(row for row in view["rows"] if row[0] == "Track 9 knob 1")
        self.assertIn("CC", knob[1])
        self.assertEqual(knob[2], "Track 9 high EQ")
        self.assertEqual(knob[-1], "mapped")
        self.host.midi.midimix.input_port_name = None
        self.host.midi.midimix.output_port_name = "Live LEDs"
        view = self.controller_panel("midimix")
        self.assertIsNone(view["input"]["port"])
        self.assertEqual(view["led"]["port"], "Live LEDs")
        knob = next(row for row in view["rows"] if row[0] == "Track 9 knob 1")
        self.assertEqual(knob[2], "Track 9 high EQ")
        self.assertEqual(knob[-1], "disconnected: controller input disconnected")

    def test_controller_panel_shows_beatstep_sequence_routes_and_focused_k2_reasons(self):
        beatstep = self.controller_panel("beatstep")
        self.assertIsNone(beatstep["led"])
        seq = next(row for row in beatstep["rows"] if row[0] == "SEQ1")
        self.assertEqual(seq[1:3], ["ch 1", "Track 5: empty"])
        self.assertIn("unavailable: empty track", seq[-1])
        self.engine.tracks[4] = self.track
        self.track.muted = True
        with patch.object(BeatStepProController, "input_port_name", new_callable=PropertyMock, return_value="BeatStep"):
            beatstep = self.controller_panel("beatstep")
        seq = next(row for row in beatstep["rows"] if row[0] == "SEQ1")
        self.assertEqual(seq[-1], "mapped")
        self.host.track_focus.select(5)
        k2 = self.controller_panel("xonek2")
        self.assertEqual(k2["led"]["port"], None)
        phase = next(row for row in k2["rows"] if row[0] == "Left lower encoder")
        self.assertEqual(phase[2], "Track 6 phase / seek")
        self.assertIn("unavailable: focus requires deck", phase[-1])

    def test_controller_binding_snapshot_leaves_engine_failure_lock_available(self):
        state_lock = self.engine.state_lock = Lock()
        beatstep = self.host.midi.beatstep
        bindings = beatstep.control_bindings

        def while_audio_failure_is_reported():
            if not state_lock.acquire(blocking=False):
                raise RuntimeError("an audio failure cannot be published during inspection")
            state_lock.release()
            return bindings()

        with patch.object(beatstep, "control_bindings", side_effect=while_audio_failure_is_reported):
            output = render_flow_snapshot(build_flow_snapshot(self.host))
        self.assertIn("BeatStep Pro", output)

    def test_effect_sections_follow_current_cached_chains(self):
        self.track.effects.clear()
        self.engine.master_effects.clear()
        snapshot = build_flow_snapshot(self.host)
        section_ids = {section["id"] for section in snapshot["sections"]}
        self.assertNotIn("track1fx1", section_ids)
        self.assertNotIn("masterfx1", section_ids)
        for section_id in ("track1fx1", "masterfx1"):
            with self.subTest(section=section_id), self.assertRaises(ValueError):
                render_flow_snapshot(snapshot, section_id)



if __name__ == '__main__':
    unittest.main()
