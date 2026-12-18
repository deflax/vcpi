"""Check dashboard state and the image sent to a Rev A panel."""

import os
import struct
import unittest
import wave
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image, ImageChops, ImageColor

from vcpi.audio.protocol import MASTER_PEAK_INDEX, TRACK_PEAKS_OFFSET
from vcpi.audio.cue import CueStatus
from vcpi.audio.routes import AudioRoute
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.controllers.xone_k2 import XoneK2Controller
from vcpi.deck_bank import TEXT_LIMIT, read_song_labels
from vcpi.link import LinkSync
from vcpi.loop_recording import RecordingProgress
from vcpi.models import InstrumentTrack, ScreenPages, SourceControl, TrackFocus
from vcpi.presentation.screen_dashboard import Dashboard, SvgDashboard, rgb565
from vcpi.presentation.screen_session import SessionState
from vcpi.presentation.screen_signal_check import SignalCheckState
from vcpi.presentation.screen_state import (
    DashboardState, DecksState, FeaturedDeck, MasterStrip, MixerControls, MixerState, MixerStrip, Notice,
    OutputRow, PlaylistState, ResourceReading, ResourceUsage, TrackState, UnderrunMonitor, dashboard_state,
    mixer_state, screen_state,
)
from vcpi.timeline import MusicalTimeline

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


_STOPPED_MASTER = OutputRow("No device open", "STOPPED")
_CLOSED_CUE = OutputRow("No device open", "CLOSED")


class ScreenDashboardTests(unittest.TestCase):
    def test_selected_clock_and_last_device_do_not_mask_actual_state(self):
        timeline = SimpleNamespace(cached_snapshot=SimpleNamespace(
            bpm=127.24, source="beatstep", active_source="internal", running=True, beat=0.0,
            status="waiting for clock",
        ))
        engine = SimpleNamespace(_closed=False, _health=[0, 0], _failure="owner exited", audio_output_name="USB Audio")
        host = SimpleNamespace(timeline=timeline, engine=engine, outputs=SimpleNamespace(master_route=None, cue=SimpleNamespace(snapshot=CueStatus)))
        state = dashboard_state(cast("VcpiCore", host))
        self.assertEqual((state.clock, state.master_output), ("Internal", OutputRow("No device open", "FAILED")))
        assert state.clock_health is not None and state.warning is not None
        self.assertEqual((state.clock_health.text, state.warning.text), ("WAITING", "Audio: owner exited"))

    def test_running_beat_and_phase_at_170_bpm(self):
        sample = SimpleNamespace(bpm=170.0, active_source="internal", source="internal",
                                 status="internal", running=True)
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample),
                                                outputs=SimpleNamespace(master_route=None, cue=SimpleNamespace(snapshot=CueStatus)),
                                                engine=SimpleNamespace(audio_output_name=None,
                                                                       _closed=False, _health=[0, 0], _failure=None, tracks=())))
        for beat, expected in ((-0.25, (0, 3)), (0.0, (1, 0)), (0.99, (1, 0)),
                               (1.0, (2, 1)), (1.75, (2, 1)), (2.0, (3, 2)),
                               (3.0, (4, 3)), (3.99, (4, 3)), (4.0, (5, 0)),
                               (float("inf"), (None, None))):
            with self.subTest(beat=beat):
                sample.beat = beat
                state = dashboard_state(host)
                self.assertEqual((state.tempo, state.beat, state.bar_phase), ("170.0", *expected))

    def test_clock_health_tracks_active_authority_and_holdover(self):
        sample = SimpleNamespace(bpm=170.0, beat=0.0, running=True)
        engine = SimpleNamespace(audio_output_name=None, _closed=False, _health=[0, 0], _failure=None, tracks=())
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample),
                                                engine=engine, outputs=SimpleNamespace(master_route=None, cue=SimpleNamespace(snapshot=CueStatus))))
        for active, source, status, confirmed, peers, expected in (
            ("link", "auto", "holdover", True, 2, "2 PEERS"),
            ("link", "link", "link", True, 1, "1 PEER"),
            ("link", "link", "link", True, 0, "0 PEERS"),
            ("beatstep", "auto", "locked", True, 0, "LOCKED"),
            ("beatstep", "beatstep", "clock locked; position unconfirmed", False, 0, "UNCONFIRMED"),
            ("internal", "auto", "holdover", False, 0, "HOLDOVER"),
            ("internal", "internal", "holdover", False, 0, None),
            ("internal", "link", "internal; acquiring link at bar", True, 1, "SYNC AT BAR"),
            ("internal", "link", "internal", True, 0, "LINK OFF"),
        ):
            with self.subTest(active=active, source=source, status=status, peers=peers):
                sample.active_source, sample.source, sample.status = active, source, status
                sample.position_confirmed, sample.link_peers = confirmed, peers
                health = dashboard_state(host).clock_health
                self.assertEqual(health.text if health is not None else None, expected)

    def test_warning_prioritizes_audio_stop_then_track_failure_then_underrun(self):
        sample = SimpleNamespace(bpm=170.0, beat=0.0, active_source="internal", source="internal",
                                 status="internal", running=True)
        track = SimpleNamespace(worker_failure="worker exited")
        engine = SimpleNamespace(audio_output_name="Studio USB", _closed=False, _health=[0, 0],
                                 _failure="audio callback stopped making progress; owner stopped",
                                 tracks=[None, track])
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample),
                                                engine=engine, outputs=SimpleNamespace(
                                                    master_route=AudioRoute("Studio USB", "ALSA"),
                                                    route_is_active=lambda route, *, running: running,
                                                    cue=SimpleNamespace(snapshot=CueStatus))))

        def warning():
            notice = dashboard_state(host, recent_underrun=True).warning
            return notice.text if notice else None

        self.assertEqual(warning(), "Audio: audio callback stopped making progress; owner stopped")
        engine._failure = None
        engine._health[0] = True
        self.assertEqual(warning(), "Track 02 failed: worker exited")
        track.worker_failure = None
        self.assertEqual(warning(), "Recent audio underrun")
        engine._health[0] = False
        self.assertIsNone(warning())

    def test_old_underruns_are_ignored_and_new_warnings_expire(self):
        monitor = UnderrunMonitor()
        self.assertFalse(monitor.observe(40, 100))
        self.assertFalse(monitor.observe(40, 101))
        self.assertTrue(monitor.observe(41, 102))
        self.assertTrue(monitor.observe(41, 106))
        self.assertTrue(monitor.observe(42, 106.5))
        self.assertTrue(monitor.observe(42, 111.49))
        self.assertFalse(monitor.observe(42, 111.5))
        self.assertTrue(monitor.observe(43, 112))
        self.assertFalse(monitor.observe(0, 113))  # Counter reset, not an underrun.
        self.assertTrue(monitor.observe(1, 114))

    def test_clock_health_and_warning_can_be_painted_and_erased_independently(self):
        ui = Dashboard((480, 320))
        healthy = DashboardState("170.0", "Internal", "RUNNING", 5, 0,
                                 OutputRow("Studio USB", "ON"), _CLOSED_CUE, 10, 0)
        alert = healthy._replace(clock_health=Notice("HOLDOVER", "warning"),
                                 warning=Notice("Recent audio underrun", "warning"))
        for before, after in ((healthy, alert), (alert, healthy)):
            (x0, y0, clock), (x1, y1, warning) = ui.updates(after, before)
            self.assertEqual((x0 % 32, x1 % 32, clock.width % 32, warning.width % 32), (0, 0, 0, 0))
            self.assertGreater(y1, y0)
            (_, _, initial), = ui.updates(before)
            initial.paste(clock, (x0, y0))
            initial.paste(warning, (x1, y1))
            (_, _, expected), = ui.updates(after)
            self.assertEqual(initial.tobytes(), expected.tobytes())

    def test_bar_phase_and_beat_updates_use_small_aligned_tiles(self):
        ui = Dashboard((480, 320))
        before = DashboardState("170.0", "Internal", "RUNNING", 4, 3, _STOPPED_MASTER, _CLOSED_CUE, 10, 0)
        for beat, phase, tile_count in ((8, 3, 1), (5, 0, 2), (6, 1, 2), (7, 2, 2), (None, None, 2)):
            after = before._replace(beat=beat, bar_phase=phase)
            patches = list(ui.updates(after, before))
            self.assertEqual(len(patches), tile_count)
            (_, _, initial), = ui.updates(before)
            for x, y, tile in patches:
                self.assertEqual((x % 32, tile.width % 32), (0, 0))
                initial.paste(tile, (x, y))
            self.assertLess(sum(tile.width * tile.height for _, _, tile in patches), 8000)
            (_, _, expected), = ui.updates(after)
            self.assertEqual(initial.tobytes(), expected.tobytes())
            for marker in range(4):
                left = 160 + marker * 72
                outline = initial.getpixel((left + 36, 194))
                for offset in (4, 36, 64):
                    self.assertEqual(initial.getpixel((left + offset, 202)) == outline, marker == phase)

    def test_partial_updates_match_a_fresh_dashboard(self):
        dashboard = Dashboard((480, 320))
        before = DashboardState("120.0", "Internal", "STOPPED", 1, 0, _STOPPED_MASTER, _CLOSED_CUE, 10, 0)
        after = before._replace(tempo="128.5", master_output=OutputRow("Studio interface " * 20, "ON"))
        prior_usage = ResourceUsage(ResourceReading.from_percent(0), ResourceReading.from_percent(100))
        usage = ResourceUsage(prior_usage.memory, prior_usage.cpu)
        (_, _, image), = dashboard.updates(before, resources=prior_usage)
        patches = list(dashboard.updates(after, before, resources=usage, previous_resources=prior_usage))
        for x, y, tile in patches:
            self.assertEqual((x % 32, tile.width % 32), (0, 0))
            image.paste(tile, (x, y))
        (_, _, expected), = dashboard.updates(after, resources=usage)
        self.assertEqual(image.tobytes(), expected.tobytes())
        self.assertLess(sum(tile.width * tile.height for _, _, tile in patches), 480 * 320)
        self.assertEqual(list(dashboard.updates(after, after, resources=usage, previous_resources=usage)), [])

    def test_recording_countdown_patches_and_clears_the_usb_display(self):
        dashboard = Dashboard((480, 320))
        page = TrackState(1, "Bass", "PURE DATA")
        (_, _, image), = dashboard.updates(page)
        idle = image.copy()
        previous = None
        for progress in (RecordingProgress(2, "recording", 4), RecordingProgress(2, "recording", 1), None):
            (x, y, tile), = dashboard.updates(page, page, recording=progress, previous_recording=previous)
            self.assertEqual((x % 32, tile.width % 32), (0, 0))
            image.paste(tile, (x, y))
            (_, _, full), = dashboard.updates(page, recording=progress)
            self.assertIsNone(ImageChops.difference(image, full).getbbox())
            self.assertEqual(ImageChops.difference(image, idle).getbbox() is None, progress is None)
            previous = progress

    def test_overview_repaints_cue_status_separately_from_master_output(self):
        sample = SimpleNamespace(bpm=120.0, active_source="internal", source="internal",
                                 status="internal", running=False, beat=0.0)
        cue = CueStatus()
        phones = AudioRoute("USB Headphones", "ALSA")
        engine = SimpleNamespace(_closed=False, _health=[1, 0], _failure=None, audio_output_name="Master DAC", tracks=())
        host = cast("VcpiCore", SimpleNamespace(timeline=SimpleNamespace(cached_snapshot=sample),
                                                engine=engine, outputs=SimpleNamespace(
                                                    master_route=AudioRoute("Master DAC", "ALSA"),
                                                    route_is_active=lambda route, *, running: running,
                                                    cue=SimpleNamespace(snapshot=lambda: cue))))
        ui = Dashboard((480, 320))
        before = dashboard_state(host)
        self.assertEqual(before.cue_output, _CLOSED_CUE)
        (_, _, image), = ui.updates(before)

        for cue, status in (
            (CueStatus(route=phones, armed=True), "ON"),
            (CueStatus(route=phones), "OFF"),
            (CueStatus(preferred_route=phones, error="disconnected"), "FAILED"),
        ):
            with self.subTest(status=status):
                after = dashboard_state(host)
                self.assertEqual(after.master_output, OutputRow("Master DAC (ALSA) ch 1 2", "ON"))
                self.assertEqual(after.cue_output, OutputRow("USB Headphones (ALSA) ch 1 2", status))
                (x, y, tile), = ui.updates(after, before)
                image.paste(tile, (x, y))
                (_, _, expected), = ui.updates(after)
                self.assertEqual(image.tobytes(), expected.tobytes())
                before = after

        engine._health[0] = False
        cue = CueStatus(preferred_route=phones, preferred_armed=True)
        waiting = dashboard_state(host)
        self.assertEqual(waiting.master_output, _STOPPED_MASTER)
        self.assertEqual(waiting.cue_output, OutputRow("USB Headphones (ALSA) ch 1 2", "WAITING"))

    def test_overview_repaints_each_cue_value_even_with_the_device_closed(self):
        sample = SimpleNamespace(bpm=120.0, active_source="internal", source="internal",
                                 status="internal", running=False, beat=0.0)
        cue = CueStatus()
        host = cast("VcpiCore", SimpleNamespace(
            screen_pages=ScreenPages(), track_focus=TrackFocus(),
            timeline=SimpleNamespace(cached_snapshot=sample),
            engine=SimpleNamespace(_closed=False, _health=[0, 0], _failure=None, audio_output_name=None, tracks=()),
            outputs=SimpleNamespace(master_route=None, cue=SimpleNamespace(snapshot=lambda: cue)),
        ))
        ui = Dashboard((480, 320))
        before = screen_state(host)
        (_, _, image), = ui.updates(before)

        for volume, mix in ((100, 0), (100, 100), (0, 100), (0, 37)):
            with self.subTest(volume=volume, mix=mix):
                cue = CueStatus(level=volume / 100, mix=mix / 100)
                after = screen_state(host)
                assert isinstance(after, DashboardState)
                self.assertEqual((after.cue_volume_percent, after.cue_mix_percent), (volume, mix))
                (x, y, tile), = ui.updates(after, before)
                self.assertEqual((x % 32, tile.width % 32), (0, 0))
                old_tile = image.crop((x, y, x + tile.width, y + tile.height))
                self.assertIsNotNone(ImageChops.difference(old_tile, tile).getbbox())
                image.paste(tile, (x, y))
                (_, _, expected), = ui.updates(after)
                self.assertEqual(image.tobytes(), expected.tobytes())
                before = after

    def test_decks_page_follows_focus_and_falls_back_to_a_playing_track(self):
        def deck(title, playing=True, position=0):
            return SimpleNamespace(name="Deck", source_type="deck", deck={
                "track_title": title, "play": playing, "position": position, "duration": 120,
                "sync": True, "sync_active": playing, "loop_state": "looping" if playing else "off",
            })

        pages = ScreenPages()
        pages.select("decks")
        focus = TrackFocus()
        tracks = [deck("Late Night", position=9.8), None, deck("Sound Check", playing=False)]
        tracks[0].deck.update(phase_offset=0.125, nudge=-1)
        tracks[2].deck.update(phase_offset=-0.25)
        focus.select(2)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus,
                                               engine=SimpleNamespace(tracks=tracks),
                                               timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(bpm=120))))
        focused = screen_state(host)
        assert isinstance(focused, DecksState) and focused.featured is not None
        self.assertEqual((focused.featured.number, focused.featured.title, focused.featured.playing),
                         (3, "Sound Check", False))
        self.assertEqual(focused.adjustment, (-0.25, 0))
        focus.select(1)
        fallback = screen_state(host)
        assert isinstance(fallback, DecksState) and fallback.featured is not None
        self.assertEqual((fallback.featured.number, fallback.featured.title), (1, "Late Night"))
        focus.select(0)
        playing = screen_state(host)
        assert isinstance(playing, DecksState) and playing.featured is not None
        self.assertEqual((playing.featured.number, playing.featured.sync, playing.featured.loop, playing.timing),
                         (1, "ACTIVE", "ACTIVE", (9, 120)))
        self.assertEqual(playing.adjustment, (0.125, -1))

        dashboard = Dashboard((480, 320))
        (_, _, image), = dashboard.updates(playing)
        meter_region = (176, 210, 305, 230)
        advanced_meter = image.crop(meter_region)
        previous = playing
        for field, expected in (("nudge", (0.125, 0)), ("phase_offset", (0, 0))):
            with self.subTest(field=field):
                tracks[0].deck[field] = 0
                updated = screen_state(host)
                assert isinstance(updated, DecksState)
                self.assertEqual(updated.adjustment, expected)
                (x, y, tile), = dashboard.updates(updated, previous)
                self.assertEqual((x % 32, tile.width % 32), (0, 0))
                self.assertNotEqual(tile.tobytes(), image.crop((x, y, x + tile.width, y + tile.height)).tobytes())
                image.paste(tile, (x, y))
                (_, _, fresh), = dashboard.updates(updated)
                self.assertEqual(image.tobytes(), fresh.tobytes())
                if field == "nudge":
                    self.assertIsNone(ImageChops.difference(advanced_meter, image.crop(meter_region)).getbbox())
                previous = updated

        (_, _, delayed), = dashboard.updates(focused)
        centered_meter = image.crop(meter_region)
        # Both endpoints of the wider rail are equally far from the screen center.
        self.assertEqual(centered_meter.getpixel((0, 9)), ImageColor.getrgb("#c2bacb"))
        self.assertEqual(centered_meter.getpixel((128, 9)), centered_meter.getpixel((0, 9)))
        left = ImageChops.difference(delayed.crop(meter_region), centered_meter).getbbox()
        right = ImageChops.difference(advanced_meter, centered_meter).getbbox()
        assert left is not None and right is not None
        self.assertLess((left[0] + left[2]) / 2, centered_meter.width / 2)
        self.assertGreater((right[0] + right[2]) / 2, centered_meter.width / 2)
        self.assertEqual(pages.page, "decks")

    def test_deck_pitch_compares_applied_speed_with_source_and_live_clock(self):
        pages = ScreenPages()
        pages.select("decks")
        deck = {"track_title": "Breaks", "play": True}
        track = SimpleNamespace(name="Deck", source_type="deck", deck=deck)
        clock = SimpleNamespace(bpm=126, running=False)  # The clock still sets deck tempo when transport stops.
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                               engine=SimpleNamespace(tracks=[track]),
                                               timeline=SimpleNamespace(cached_snapshot=clock)))
        panel = Dashboard((480, 320))
        svg = SvgDashboard()
        deck.update(bpm=120, playback_speed=1.05, pitch=-12, sync=True, sync_active=True)
        previous = screen_state(host)
        (_, _, image), = panel.updates(previous)
        thumbs = {}
        for i, (octave, bpm, speed, clock_bpm, playback, pitch, delta) in enumerate((
            (0, 120, 1.05, 126, "126.0", "+5.00%", "+0.0"),
            (0, 120, 1.05, 124, "126.0", "+5.00%", "+2.0"),
            (1, 240, 0.95, 124, "228.0", "-5.00%", "+104.0"),
            (-1, 60, 1, 124, "60.0", "+0.00%", "-64.0"),
            (0, 120, 0.6, 124, "72.0", "-40.00%", "-52.0"),
            (0, 120, 1.4, 124, "168.0", "+40.00%", "+44.0"),
            (0, 0, 1.4, 124, "--", "+40.00%", "--"),
            (0, 0, None, 124, "--", "--", "--"),
        )):
            with self.subTest(octave=octave, bpm=bpm, speed=speed, clock=clock_bpm):
                deck["grid_octave"] = octave
                deck["bpm"], clock.bpm = bpm, clock_bpm
                if speed is not None:
                    deck["playback_speed"] = speed
                else:
                    deck.pop("playback_speed")
                if i == 2:
                    deck.update(sync=False, sync_active=False, pitch=-5)
                state = screen_state(host)
                frame = svg.frame(state, now=i)
                assert frame is not None
                grid_bpm = f"{bpm:.1f}" if bpm else "--"
                grid_label = {0: "GRID AUTO", 1: "GRID x2", -1: "GRID x1/2"}[octave]
                for label in (grid_label, grid_bpm, "DECK BPM", playback, "CLOCK", f"{clock_bpm:.1f}",
                              "-16%", "+16%", f"{delta} BPM vs CLOCK"):
                    self.assertIn(f">{label}</text>".encode(), frame)
                root = ET.fromstring(frame)
                pitch_tile = next(tile for tile in root.findall("./{*}svg")
                                  if any(node.text == "+16%" for node in tile.findall("./{*}text")))
                pitch_labels = {node.text: (int(node.attrib["x"]), int(node.attrib["y"]))
                                for node in pitch_tile.findall("./{*}text")}
                x, y = pitch_labels[pitch]
                limit_x, limit_y = pitch_labels["+16%"]
                self.assertLess(x, limit_x)
                self.assertAlmostEqual(y, (pitch_labels["-16%"][1] + limit_y) / 2, delta=5)
                nudge_baseline = next(int(tile.attrib["y"]) + int(node.attrib["y"])
                                      for tile in root.findall("./{*}svg")
                                      for node in tile.findall("./{*}text") if node.text == "NUDGE OFF")
                self.assertEqual(int(pitch_tile.attrib["y"]) + limit_y, nudge_baseline)
                patches = list(panel.updates(state, previous))
                if i == 1:  # A clock-only change updates just the tempo tile on the USB display.
                    self.assertEqual(len(patches), 1)
                for x, y, tile in patches:
                    image.paste(tile, (x, y))
                (_, _, fresh), = panel.updates(state)
                self.assertEqual(image.tobytes(), fresh.tobytes())
                self.assertEqual(image.getpixel((386, 154)), (0, 0, 0))  # No card behind the rail.
                # Sample the fader handle, away from its white center stripe.
                accent = ImageColor.getrgb("#8404D9")
                thumb = [y for y in range(137, 214) if image.getpixel((436, y)) == accent]
                if speed is None:
                    self.assertFalse(thumb)
                else:
                    self.assertTrue(thumb)
                    thumbs[speed] = sum(thumb) / len(thumb)
                previous = state
        self.assertLess(thumbs[0.6], thumbs[0.95])
        self.assertLess(thumbs[0.95], thumbs[1])  # Slower belongs above zero.
        self.assertLess(thumbs[1], thumbs[1.05])
        self.assertLess(thumbs[1.05], thumbs[1.4])

    def test_waveform_colors_follow_frequency_and_playhead_follows_the_seek_bar(self):
        pages = ScreenPages()
        pages.select("decks")
        deck = {"track_title": "Breaks", "duration": 120, "position": 30, "play": True}
        track = SimpleNamespace(name="Deck", source_type="deck", deck=deck)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                               engine=SimpleNamespace(tracks=[track]),
                                               timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(bpm=120))))
        panel = Dashboard((480, 320))
        svg = SvgDashboard()
        previous = screen_state(host)
        (_, _, image), = panel.updates(previous)
        frame = svg.frame(previous, now=0)
        assert frame is not None
        self.assertIn(b">WAVEFORM PENDING</text>", frame)
        deck["waveform"] = bytes((20, 255, 0, 255, 255, 0, 255, 0, 255, 255, 0, 0))
        for position in (30, 30.5, 95, 4):
            with self.subTest(position=position):
                deck["position"] = position
                state = screen_state(host)
                for x, y, tile in panel.updates(state, previous):
                    self.assertEqual((x % 32, tile.width % 32), (0, 0))
                    image.paste(tile, (x, y))
                (_, _, fresh), = panel.updates(state)
                self.assertEqual(image.tobytes(), fresh.tobytes())
                head = next(x for x in range(32, 448) if image.getpixel((x, 257)) == (255, 255, 255))
                self.assertAlmostEqual(head, 32 + 415 * position / 120, delta=1)
                self.assertEqual(image.getpixel((head, 252)), ImageColor.getrgb("#ffe037"))
                self.assertNotEqual(image.getpixel((head + 1, 252)), image.getpixel((head, 252)))
                self.assertEqual(image.getpixel((45, 285)), ImageColor.getrgb("#8404d9"))  # Quiet bass.
                self.assertEqual(image.getpixel((190, 268)), ImageColor.getrgb("#8404d9"))  # Loud bass.
                self.assertEqual(image.getpixel((320, 285)), ImageColor.getrgb("#ffe037"))  # Treble.
                self.assertEqual(image.getpixel((429, 285)), ImageColor.getrgb("#00c600"))  # Mids.
                self.assertEqual(image.getpixel((45, 268)), (0, 0, 0))
                self.assertNotEqual(image.getpixel((429, 268)), (0, 0, 0))
                previous = state
        deck["waveform"] = b""
        frame = svg.frame(screen_state(host), now=5)
        assert frame is not None
        self.assertIn(b">WAVEFORM UNAVAILABLE</text>", frame)

    def test_paused_waveform_seeks_locally_without_zooming_the_song_progress_bar(self):
        pages = ScreenPages()
        pages.select("decks")
        overview = bytes((0, 0, 0, 0, 0, 0, 0, 0, 0, 255, 0, 0))
        detail = bytes((20, 255, 0, 255, 0, 255, 0, 0, 0, 0, 0, 0))
        later = bytes((0, 0, 0, 0, 0, 0, 255, 0, 255, 0, 0, 0))
        deck = {"track_title": "Cue check", "duration": 120, "position": 30, "play": True,
                "waveform": overview}
        track = SimpleNamespace(name="Deck", source_type="deck", deck=deck)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                               engine=SimpleNamespace(tracks=[track]),
                                               timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(bpm=120))))
        panel = Dashboard((480, 320))
        svg = SvgDashboard(wide=True)
        previous = screen_state(host)
        (_, _, image), = panel.updates(previous)
        for playing, seconds, zoom, head, peak in (
            (False, 30, (detail, 0.5), 240, 160),
            # A scrub smaller than one overview pixel still updates the waveform.
            (False, 30.1, (detail, 0.52), 248, 160),
            (False, 30.15, (detail, 0.54), 256, 160),  # Caps cross a USB tile boundary.
            (False, 30.1, (detail, 0.52), 248, 160),  # Scrub backward within the same second.
            (False, 31, (later, 0.52), 248, 300),
            (False, 0.2, (detail, 0.02), 40, 160),
            (False, 0, (detail, 0), 32, 160),
            (False, 120, (later, 1), 447, 300),
            (False, 120, (overview, 1), 447, 400),  # Only styling changes when playback resumes.
            (True, 120, None, 447, 400),
        ):
            with self.subTest(playing=playing, seconds=seconds):
                deck.update(play=playing, position=seconds, waveform_detail=zoom)
                state = screen_state(host)
                for x, y, tile in panel.updates(state, previous):
                    self.assertEqual((x % 32, tile.width % 32), (0, 0))
                    image.paste(tile, (x, y))
                (_, _, fresh), = panel.updates(state)
                self.assertIsNone(ImageChops.difference(image, fresh).getbbox())
                self.assertEqual(image.getpixel((head, 257)), (255, 255, 255))
                if not playing:
                    for x in range(max(32, head - 4), min(448, head + 5)):
                        self.assertEqual(image.getpixel((x, 257)), (255, 255, 255))
                        self.assertEqual(image.getpixel((x, 312)), (255, 255, 255))
                    if zoom == (detail, 0.5):
                        # The quiet bass is solid all the way to the next bin; silence stays flat.
                        self.assertEqual(image.getpixel((135, 283)), ImageColor.getrgb("#c5a1ff"))
                        self.assertEqual(image.getpixel((136, 283)), ImageColor.getrgb("#ffe16b"))
                        self.assertEqual(image.getpixel((300, 283)), (0, 0, 0))
                expected = "#00c600" if playing else "#59efa4" if peak == 400 else "#ffe16b"
                self.assertEqual(image.getpixel((peak, 268)), ImageColor.getrgb(expected))
                seek = 32 + round(round(seconds * 512 / 120) * 415 / 512)
                colour = ImageColor.getrgb("#ffe037")
                if seek > 32:
                    self.assertEqual(image.getpixel((seek, 252)), colour)
                if seek < 447:
                    self.assertNotEqual(image.getpixel((seek + 1, 252)), colour)
                frame = svg.frame(state, now=seconds)
                assert frame is not None
                self.assertEqual(b">CUE ZOOM</text>" in frame, not playing)
                self.assertIn(f'fill="{expected}"'.encode(), frame)
                previous = state

    def test_waveform_repaints_phrase_markers_without_changing_samples(self):
        pages = ScreenPages()
        pages.select("decks")
        deck = {"track_title": "Breaks", "duration": 120, "position": 30, "play": True,
                "waveform": bytes((0, 0, 0)) * 4}
        track = SimpleNamespace(name="Deck", source_type="deck", deck=deck)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                               engine=SimpleNamespace(tracks=[track]),
                                               timeline=MusicalTimeline(LinkSync())))
        panel = Dashboard((480, 320))
        svg = SvgDashboard()
        previous = screen_state(host)
        (_, _, image), = panel.updates(previous)
        marker_ink = ImageColor.getrgb("#63cfe1")
        for position, markers, expected, erased in (
            (30, (0.25, 0.75), (135, 343), ()),
            (31, (0.25, 0.75), (136, 343), ()),
            (31, (0.5,), (240,), (135, 343)),
            (31, (), (), (240,)),
        ):
            with self.subTest(position=position, markers=markers):
                deck.update(position=position, waveform_markers=markers)
                state = screen_state(host)
                for x, y, tile in panel.updates(state, previous):
                    image.paste(tile, (x, y))
                (_, _, fresh), = panel.updates(state)
                self.assertIsNone(ImageChops.difference(image, fresh).getbbox())
                for x in expected:
                    self.assertEqual(image.getpixel((x, 258)), marker_ink)
                for x in erased:
                    self.assertNotEqual(image.getpixel((x, 258)), marker_ink)
                frame = svg.frame(state, now=position)
                assert frame is not None
                self.assertEqual(frame.count(b'fill="#63cfe1"'), len(markers))
                previous = state

    def test_decks_page_repaints_when_only_the_loop_size_changes(self):
        pages = ScreenPages()
        pages.select("decks")
        deck = {"track_title": "Breaks", "play": True}
        track = SimpleNamespace(name="Deck", source_type="deck", deck=deck)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                               engine=SimpleNamespace(tracks=[track]),
                                               timeline=SimpleNamespace(cached_snapshot=SimpleNamespace(bpm=120))))
        dashboard = Dashboard((480, 320))
        svg = SvgDashboard()
        previous = screen_state(host)
        (_, _, image), = dashboard.updates(previous)
        for i, (state, selected, active, label) in enumerate((
            ("off", 1, 0, "OFF / 1 BAR"),
            ("armed", 1/32, 0, "ARMED / 1/32 BAR"),
            ("looping", 32, 32, "ACTIVE / 32 BARS"),
            ("resize queued", 1/16, 32, "RESIZE / 32 BARS TO 1/16 BAR"),
            ("resize queued", 1/32, 32, "RESIZE / 32 BARS TO 1/32 BAR"),
            ("looping", 1/32, 1/32, "ACTIVE / 1/32 BAR"),
            ("looping", 4, 4, "ACTIVE / 4 BARS"),
            ("exit queued", 2, 4, "EXIT QUEUED / 4 BARS"),
            ("off", 2, 0, "OFF / 2 BARS"),
        )):
            with self.subTest(label=label):
                deck.update(loop_state=state, loop_bars=selected, active_loop_bars=active)
                updated = screen_state(host)
                frame = svg.frame(updated, now=i)
                assert frame is not None
                labels = {item.text: int(item.attrib["y"]) for item in ET.fromstring(frame).findall(".//{*}text")}
                self.assertLess(labels[f"LOOP {label}"], labels["SYNC OFF"])
                self.assertLess(labels["SYNC OFF"], labels["NUDGE OFF"])
                (x, y, tile), = dashboard.updates(updated, previous)
                self.assertIsNotNone(ImageChops.difference(
                    image.crop((x, y, x + tile.width, y + tile.height)), tile,
                ).getbbox())
                image.paste(tile, (x, y))
                (_, _, fresh), = dashboard.updates(updated)
                self.assertEqual(image.tobytes(), fresh.tobytes())
                previous = updated

    def test_deck_song_displays_use_applied_tags_and_fall_back_without_them(self):
        def chunk(name: bytes, data: bytes) -> bytes:
            return name + struct.pack("<I", len(data)) + data + b"\0" * (len(data) % 2)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name, info in (
                ("both", chunk(b"IART", b"The  Artist\0") + chunk(b"INAM", b"The Song\0")),
                ("title", chunk(b"INAM", b"Live Cut\0")),
                ("artist", chunk(b"IART", b"The Band\0")),
                ("long-artist", chunk(b"IART", b"A" * (TEXT_LIMIT + 1)) + chunk(b"INAM", b"Cut\0")),
                ("long-title", chunk(b"INAM", b"T" * (TEXT_LIMIT + 1))),
                ("long-pair", chunk(b"IART", b"A" * TEXT_LIMIT) + chunk(b"INAM", b"Song\0")),
                ("untagged", b""),
            ):
                path = root / f"{name}.wav"
                with wave.open(str(path), "wb") as wav:
                    wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
                    wav.writeframes(b"\0" * 64)
                if info:
                    body = path.read_bytes()[8:] + chunk(b"LIST", b"INFO" + info)
                    path.write_bytes(chunk(b"RIFF", body))

            expected = {
                "both": "The Artist - The Song", "title": "Live Cut", "artist": "The Band - artist-file",
                "untagged": "untagged-file", "unreadable": "unreadable-file",
            }
            entries = [{"id": name, "path": str(root / f"{name}.wav")} for name in expected]
            tagged = [{"id": name, "path": str(root / f"{name}.wav"), "title": name}
                      for name in ("long-artist", "long-title", "long-pair")]
            self.assertEqual(read_song_labels(tagged), {"long-artist": "Cut", "long-pair": "Song"})
            for entry in entries:
                entry["title"] = f'{entry["id"]}-file'
            labels = read_song_labels(entries)
            # Model a device at a formerly playable path without opening one.
            def device_status(fd):
                self.assertFalse(os.get_blocking(fd))
                return os.stat(os.devnull)

            with patch("vcpi.deck_bank.os.fstat", side_effect=device_status):
                self.assertEqual(read_song_labels(entries), {})

            def deck(name, index):
                return SimpleNamespace(name="both-file", source_type="deck", midi_channels=set(), deck={
                    "track_id": name, "track_title": f"{name}-file", "index": index,
                    "requested_track_id": "artist", "tracks": entries, "song_labels": labels, "play": True,
                })

            pages = ScreenPages()
            tracks = [deck("both", 2), deck("both", 1)]
            host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                                   engine=SimpleNamespace(tracks=tracks), channel_map={},
                                                   timeline=MusicalTimeline(LinkSync())))
            host.midi = SimpleNamespace(xonek2=XoneK2Controller(host.engine, host.timeline, host.track_focus, pages))
            track_display = SvgDashboard()
            for index, (name, label) in enumerate(expected.items(), 1):
                with self.subTest(name=name):
                    # The stale slot and pending request must not change the applied label.
                    tracks[0] = deck(name, 2 if name == "both" else index)
                    pages.select("decks")
                    state = screen_state(host)
                    assert isinstance(state, DecksState) and state.featured is not None
                    self.assertEqual(state.featured.title, label)
                    pages.select("track")
                    frame = track_display.frame(screen_state(host), now=index)
                    assert frame is not None
                    self.assertIn(f">{label}</text>".encode(), frame)

            tracks[0].deck["sync_filter"] = False
            pages.select("playlist")
            playlist = screen_state(host)
            assert isinstance(playlist, PlaylistState)
            self.assertEqual([row.title for row in playlist.rows], list(expected.values()))

    def test_playlist_follows_the_requested_window_without_marking_it_loaded(self):
        songs = [{"id": str(i), "title": f"Song {i}", "path": f"/missing/{i}.wav"} for i in range(1, 14)]
        bpms = {str(i): 140 - i for i in range(1, 13)}
        bpms["11"] = 0  # The hardware index control skips this song under the sync filter.
        deck = {"tracks": songs, "song_bpms": bpms, "track_id": "1", "index": 1}
        tracks = [None, SimpleNamespace(source_type="deck", deck=deck)]
        pages = ScreenPages()
        pages.enable_follow()
        pages.activity("playlist", 1)
        focus = TrackFocus()
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus,
                                               engine=SimpleNamespace(tracks=tracks),
                                               timeline=MusicalTimeline(LinkSync())))
        host.midi = SimpleNamespace(xonek2=XoneK2Controller(host.engine, host.timeline, focus, pages))

        loaded = screen_state(host)
        assert isinstance(loaded, PlaylistState)
        self.assertEqual((loaded.number, loaded.loaded), (2, 1))
        self.assertEqual([row.slot for row in loaded.rows], [4, 3, 2, 1])
        self.assertEqual((loaded.rows[-1].title, loaded.rows[-1].status), ("Song 1", "LOADED"))

        deck.update(loading=True, requested_track_id="10")
        requested = screen_state(host)
        assert isinstance(requested, PlaylistState)
        self.assertEqual((requested.number, requested.loaded), (2, 1))
        self.assertEqual([row.slot for row in requested.rows], [12, 10, 9, 8, 7, 6, 5])
        self.assertEqual((requested.rows[1].title, requested.rows[1].status), ("Song 10", "LOADING"))

        ui = Dashboard((480, 320))
        for before, after in ((loaded, requested), (requested, loaded)):
            (_, _, image), = ui.updates(before)
            for x, y, tile in ui.updates(after, before):
                self.assertEqual((x % 32, tile.width % 32), (0, 0))
                image.paste(tile, (x, y))
            (_, _, fresh), = ui.updates(after)
            self.assertEqual(image.tobytes(), fresh.tobytes())

        deck["loading"] = False  # An unsuccessful request leaves the loaded song selected.
        self.assertEqual(screen_state(host), loaded)

        deck.update(track_id="10", index=10)
        applied = screen_state(host)
        assert isinstance(applied, PlaylistState)
        self.assertEqual((applied.loaded, applied.rows[1].status), (10, "LOADED"))

        # A direct request for an ungridded song still moves to its page.
        # Song 11 is also ungridded, but has not been requested.
        deck.update(loading=True, requested_track_id="13")
        waiting = screen_state(host)
        assert isinstance(waiting, PlaylistState)
        self.assertEqual(waiting.loaded, 10)
        self.assertEqual([row.slot for row in waiting.rows], [4, 3, 2, 1, 13])
        self.assertEqual(waiting.rows[-1], (13, "Song 13", None, "LOADING"))
        deck["loading"] = False
        self.assertEqual(screen_state(host), applied)

        pages.select("playlist")
        pages.activity("playlist", 1)
        pinned = screen_state(host)
        assert isinstance(pinned, PlaylistState)
        self.assertIsNone(pinned.number)
        focus.select(1)
        self.assertEqual(screen_state(host), applied)

    def test_playlist_follows_staged_selection_across_pages_while_loading(self):
        songs = [{"id": str(i), "title": f"Song {i}"} for i in range(1, 10)]
        deck = {"tracks": songs, "song_bpms": {str(i): 100 + i for i in range(1, 10)},
                "track_id": "8", "index": 8, "loading": True, "requested_track_id": "7"}
        track = InstrumentTrack("Deck", "", None, source_type="deck", deck=deck)
        pages, focus = ScreenPages(), TrackFocus()
        pages.select("playlist")
        engine = SimpleNamespace(tracks=[track])
        controller = XoneK2Controller(engine, MusicalTimeline(LinkSync()), focus, pages)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus, engine=engine,
                                               midi=SimpleNamespace(xonek2=controller)))

        controller.on_midi(([0xBE, 21, 1], 0))  # Stage the still-loaded song.
        staged = screen_state(host)
        assert isinstance(staged, PlaylistState)
        self.assertEqual([(row.slot, row.status) for row in staged.rows], [(8, "SELECT / LOADED!"), (9, "")])
        frame = SvgDashboard().frame(staged, now=0)
        assert frame is not None
        self.assertIn(b">SELECT / LOADED!</text>", frame)
        controller.on_midi(([0xBE, 21, 1], 0))
        selected = screen_state(host)
        assert isinstance(selected, PlaylistState)
        self.assertEqual([(row.slot, row.status) for row in selected.rows], [(8, "LOADED"), (9, "SELECT")])

        deck["requested_track_id"] = "8"
        deck.update(track_id="1", index=1)
        nearby = screen_state(host)
        assert isinstance(nearby, PlaylistState)
        self.assertEqual([(row.slot, row.status) for row in nearby.rows], [(8, "LOADING"), (9, "SELECT")])

    def test_deck_title_timing_and_waveform_share_one_applied_snapshot(self):
        deck = {"track_title": "First", "position": 10, "duration": 120, "waveform": b"abc"}
        track = InstrumentTrack("Deck", "", None, source_type="deck", deck=deck)
        pages = ScreenPages()
        pages.select("decks")
        lock = ExitStack()
        lock.callback(deck.update, track_title="Second", position=0, duration=90, waveform=b"xyz")
        host = cast("VcpiCore", SimpleNamespace(
            screen_pages=pages, track_focus=TrackFocus(), timeline=MusicalTimeline(LinkSync()),
            engine=SimpleNamespace(tracks=[track], state_lock=lock)))
        for expected in (("First", (10, 120), b"abc"), ("Second", (0, 90), b"xyz")):
            state = screen_state(host)
            assert isinstance(state, DecksState) and state.featured is not None
            self.assertEqual((state.featured.title, state.timing, state.waveform), expected)

    def test_playlist_header_and_rows_share_one_applied_snapshot(self):
        deck = {"tracks": [{"id": "a", "title": "First"}, {"id": "b", "title": "Second"}],
                "track_id": "a", "index": 1, "sync_filter": False}
        track = InstrumentTrack("Deck", "", None, source_type="deck", deck=deck)
        pages, focus = ScreenPages(), TrackFocus()
        pages.select("playlist")
        # Publish a song change at the first opportunity after the snapshot.
        lock = ExitStack()
        lock.callback(deck.update, track_id="b", index=2)
        engine = SimpleNamespace(tracks=[track], state_lock=lock)
        controller = XoneK2Controller(engine, MusicalTimeline(LinkSync()), focus, pages)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus, engine=engine,
                                               midi=SimpleNamespace(xonek2=controller)))
        for expected in (1, 2):
            state = screen_state(host)
            assert isinstance(state, PlaylistState)
            self.assertEqual(state.loaded, expected)
            self.assertEqual([row.slot for row in state.rows if row.status == "LOADED"], [expected])

    def test_track_focus_shows_the_target_and_updates_with_the_applied_control_value(self):
        pages = ScreenPages()
        focus = TrackFocus()
        parameter = ParameterSnapshot(label="Filter Cutoff", string_value="240 Hz")
        synth = PluginSnapshot(12, parameters={"cutoff": parameter}, values={"cutoff": 240.0})
        track = InstrumentTrack("Bass", "bass.pd", synth, midi_channels={0, 5}, source_type="pd", generation=3)
        routes = {0: 1, 5: 1}
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus,
                                               engine=SimpleNamespace(tracks=[None, track]), channel_map=routes))
        pages.enable_follow()
        pages.activity("track", 1, SourceControl(3, "cutoff"))
        before = screen_state(host)
        self.assertEqual(before, TrackState(2, "Bass", "PURE DATA", "1, 6", "Filter Cutoff", "240 Hz"))
        parameter.string_value = "880 Hz"
        after = screen_state(host)
        self.assertEqual(after, TrackState(2, "Bass", "PURE DATA", "1, 6", "Filter Cutoff", "880 Hz"))
        ui = Dashboard((480, 320))
        (_, _, prior), = ui.updates(before)
        (x, y, tile), = ui.updates(after, before)
        self.assertEqual((x % 32, tile.width % 32), (0, 0))
        prior.paste(tile, (x, y))
        (_, _, expected), = ui.updates(after)
        self.assertEqual(prior.tobytes(), expected.tobytes())

        pages.select("track")
        self.assertEqual(screen_state(host), TrackState(1, "Empty track", "NO SOURCE"))
        routes.update({15: 0, 2: 0})
        self.assertEqual(screen_state(host), TrackState(1, "Empty track", "NO SOURCE", "3, 16"))
        focus.select(1)
        self.assertEqual(screen_state(host), after)
        track.generation += 1
        self.assertEqual(screen_state(host), TrackState(2, "Bass", "PURE DATA", "1, 6"))

    def test_session_repaints_on_loop_changes_and_clears_departed_decks(self):
        pages = ScreenPages()
        pages.select("session")
        tracks = []
        for name in ("Night Bus", "Pocket Drums"):
            tracks.append(InstrumentTrack(name, "", None, source_type="deck", deck={
                "track_title": name, "loop_state": "looping", "loop_bars": 4,
                "active_loop_bars": 4, "play": True,
            }))
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(),
                                               engine=SimpleNamespace(tracks=tracks)))
        ui = Dashboard((480, 320))
        before = screen_state(host)
        assert isinstance(before, SessionState)
        self.assertEqual([col.title for col in before.columns], ["Night Bus", "Pocket Drums"])
        (_, _, image), = ui.updates(before)
        tracks[1].deck["play"] = False
        paused = screen_state(host)
        (x, y, tile), = ui.updates(paused, before)
        self.assertEqual((x % 32, tile.width % 32), (0, 0))
        self.assertLess(tile.width, image.width // 2)
        image.paste(tile, (x, y))
        for track in tracks:
            track.deck["loop_state"] = "off"
        inactive = screen_state(host)
        assert isinstance(inactive, SessionState)
        self.assertEqual([(col.status, col.length) for col in inactive.columns], [("OFF", "4 BARS")] * 2)
        for x, y, tile in ui.updates(inactive, paused):
            image.paste(tile, (x, y))
        tracks.clear()
        empty = screen_state(host)
        for x, y, tile in ui.updates(empty, inactive):
            image.paste(tile, (x, y))
        (_, _, expected), = ui.updates(empty)
        self.assertEqual(image.tobytes(), expected.tobytes())

    def test_follow_session_highlights_the_touched_deck_without_changing_track_focus(self):
        pages = ScreenPages()
        focus = TrackFocus()
        tracks = [InstrumentTrack(str(i), "", None, source_type="deck") for i in range(7)]
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus,
                                               engine=SimpleNamespace(tracks=tracks)))
        pages.enable_follow()
        pages.activity("session", 6)
        followed = screen_state(host)
        assert isinstance(followed, SessionState)
        self.assertEqual([(col.number, col.focused) for col in followed.columns], [(7, True)])
        self.assertEqual(focus.snapshot()[0], 0)
        pages.select("session")
        pinned = screen_state(host)
        assert isinstance(pinned, SessionState)
        self.assertEqual([col.number for col in pinned.columns if col.focused], [1])

    def test_pinned_signal_check_refreshes_the_blocker_without_changing_the_page(self):
        pages = ScreenPages()
        pages.select("signal")
        focus = TrackFocus()
        focus.select(1)
        track = InstrumentTrack("Bass", "", PluginSnapshot(1, name="Cardinal"), source_type="vcv", muted=True)
        engine = SimpleNamespace(tracks=[None, track], _closed=False, _failure=None, _health=[1, 0],
                                 master_gain=1.0, master_effects=[], audio_output_name="Stage Box",
                                 audio_output_index=3)
        host = cast("VcpiCore", SimpleNamespace(screen_pages=pages, track_focus=focus, engine=engine,
                                               outputs=SimpleNamespace(master_route=AudioRoute("Stage Box", "ALSA"),
                                                                       route_is_active=lambda route, *, running: running,
                                                                       cue=SimpleNamespace(snapshot=CueStatus)),
                                               channel_map={0: 1},
                                               sequencer=SimpleNamespace(banks=[]),
                                               midi=SimpleNamespace(inputs=[], beatstep=SimpleNamespace(input_port_name=None))))
        before = screen_state(host)
        assert isinstance(before, SignalCheckState)
        self.assertEqual((before.number, before.notice, before.severity), (2, "Muted", "warning"))
        track.muted = False
        pages.activity("mixer")
        after = screen_state(host)
        assert isinstance(after, SignalCheckState)
        self.assertEqual((after.notice, after.severity), ("No known blocker", "neutral"))
        self.assertEqual(pages.snapshot(), ("signal", "pinned"))

        ui = Dashboard((480, 320))
        (_, _, image), = ui.updates(before)
        (x, y, tile), = ui.updates(after, before)
        self.assertEqual((x % 32, tile.width % 32), (0, 0))
        image.paste(tile, (x, y))
        (_, _, expected), = ui.updates(after)
        self.assertEqual(image.tobytes(), expected.tobytes())

    def test_deck_marquee_moves_only_long_labels_and_resets_after_track_changes(self):
        dashboard = Dashboard((480, 320))
        featured = FeaturedDeck(1, "Artist - A song title that cannot fit on the featured deck", False, "OFF", "OFF", 16)
        state = DecksState(featured, (0, 120), (0, 0), None, 0, None)
        (_, _, image), = dashboard.updates(state, now=0)
        initial = image.copy()
        self.assertEqual(list(dashboard.updates(state, state, now=0.5)), [])

        patches = list(dashboard.updates(state, state, now=1.5))
        (x, y, patch), = patches
        # Half a second of scrolling moves the title eight pixels left.
        self.assertEqual(patch.crop((0, 0, patch.width - 8, patch.height)).tobytes(),
                         initial.crop((x + 8, y, x + patch.width, y + patch.height)).tobytes())
        image.paste(patch, (x, y))

        # The featured title comes back to its beginning without a playback update.
        title_bounds = (x, y, x + patch.width, y + patch.height)
        initial_title = initial.crop(title_bounds).tobytes()
        for tick in range(16, 1000):
            for x, y, patch in dashboard.updates(state, state, now=tick / 10):
                image.paste(patch, (x, y))
            if image.crop(title_bounds).tobytes() == initial_title:
                break
        else:
            self.fail("the marquee never looped back to the start")

        short = state._replace(featured=featured._replace(title="New Artist - New Song"))
        for x, y, patch in dashboard.updates(short, state, now=100):
            image.paste(patch, (x, y))
        (_, _, expected), = Dashboard((480, 320)).updates(short, now=100)
        self.assertEqual(image.tobytes(), expected.tobytes())
        self.assertEqual(list(dashboard.updates(short, short, now=102)), [])

        for x, y, patch in dashboard.updates(state, short, now=103):
            image.paste(patch, (x, y))
        self.assertEqual(image.tobytes(), initial.tobytes())
        self.assertEqual(list(dashboard.updates(state, state, now=103.5)), [])

    def test_mixer_uses_controller_bank_or_focus_and_reads_cached_levels_and_eq(self):
        pages = ScreenPages()
        pages.select("mixer")
        focus = TrackFocus()
        focus.select(9)
        tracks: list[SimpleNamespace | None] = [None] * 16
        tracks[9] = SimpleNamespace(gain=0.46, eq_low=-12, eq_mid=2.5, eq_high=0, muted=False, solo=True)
        health = [0.0] * (TRACK_PEAKS_OFFSET + 16)
        health[0], health[MASTER_PEAK_INDEX], health[TRACK_PEAKS_OFFSET + 9] = 1, 0.5, 0.25
        engine = SimpleNamespace(tracks=tracks, master_gain=0.72, _health=health, _closed=False, _failure=None)
        controller = SimpleNamespace(input_port_name="MIDI Mix", bank_offset=0)
        host = cast("VcpiCore", SimpleNamespace(
            screen_pages=pages, track_focus=focus, midi=SimpleNamespace(midimix=controller),
            engine=engine,
        ))
        first = screen_state(host)
        assert isinstance(first, MixerState)
        self.assertEqual(first.bank, 0)
        self.assertFalse(any(strip.focused for strip in first.strips))
        controller.bank_offset = 8
        second = screen_state(host)
        assert isinstance(second, MixerState)
        self.assertEqual((second.bank, second.master, second.strips[1]),
                         (8, MasterStrip(-2.9, -6.0),
                          MixerStrip(10, True, MixerControls(-6.7, (-12, 2.5, 0), False, True), -12.0)))
        controller.input_port_name = None
        controller.bank_offset = 0
        self.assertEqual(screen_state(host), second)

        for amplitude, expected in ((0.9999, -0.1), (1.0, 0), (2.0, 6), (0.01, -40), (0, None)):
            with self.subTest(amplitude=amplitude):
                health[TRACK_PEAKS_OFFSET + 9] = amplitude
                self.assertEqual(mixer_state(host).strips[1].peak_db, expected)
        health[TRACK_PEAKS_OFFSET + 9] = 2.0
        health[0] = 0
        self.assertIsNone(mixer_state(host).strips[1].peak_db)
        self.assertIsNone(mixer_state(host).master.peak_db)

    def test_master_is_pinned_when_focus_moves_from_track_one_to_sixteen(self):
        dashboard = Dashboard((480, 320))
        focus = TrackFocus()
        track = SimpleNamespace(gain=1.0, eq_low=0, eq_mid=0, eq_high=0, muted=False, solo=False)
        health = [0.0] * TRACK_PEAKS_OFFSET + [0.25] * 16
        health[0], health[MASTER_PEAK_INDEX] = 1, 0.25
        engine = SimpleNamespace(tracks=[track, *([None] * 14), track], master_gain=0.5,
                                 _health=health, _closed=False, _failure=None)
        host = cast("VcpiCore", SimpleNamespace(track_focus=focus, engine=engine,
                                              midi=SimpleNamespace(midimix=SimpleNamespace(input_port_name=None))))
        focus.select(0)
        first = mixer_state(host)
        focus.select(15)
        last = mixer_state(host)
        self.assertEqual((first.bank, last.bank, last.strips[-1].number, last.strips[-1].focused), (0, 8, 16, True))
        self.assertEqual(first.master, MasterStrip(-6.0, -12.0))
        self.assertEqual(last.master, first.master)
        (_, _, image), = dashboard.updates(first)
        for x, y, patch in dashboard.updates(last, first):
            self.assertLessEqual(x + patch.width, 416)
            image.paste(patch, (x, y))
        (_, _, expected), = dashboard.updates(last)
        self.assertEqual(image.tobytes(), expected.tobytes())

        health[MASTER_PEAK_INDEX] = 1.25
        hot = mixer_state(host)
        self.assertEqual(hot.master.peak_db, 1.9)
        red = ImageColor.getrgb("#ff8b89")
        patches = list(dashboard.updates(hot, last))
        self.assertEqual(len(patches), 2)
        badge = patches[0][2].crop((40, 0, 64, 18))
        self.assertIn(red, (colour for _, colour in badge.getcolors(24 * 18)))
        for x, y, patch in patches:
            self.assertGreaterEqual(x, 416)
            self.assertLessEqual(x + patch.width, 480)
            image.paste(patch, (x, y))
        (_, _, expected), = dashboard.updates(hot)
        self.assertEqual(image.tobytes(), expected.tobytes())

    def test_revision_is_drawn_beside_the_wordmark_only_when_known(self):
        dashboard = Dashboard((480, 320))
        state = DashboardState("120.0", "Internal", "STOPPED", 1, 0, _STOPPED_MASTER, _CLOSED_CUE, 10, 0)
        region = (84, 0, 160, 46)
        with patch("vcpi.presentation.screen_dashboard.SHORT_REVISION", None):
            (_, _, unknown), = dashboard.updates(state)
        blank = unknown.crop(region)
        background = Image.new("RGB", blank.size, unknown.getpixel((0, 0)))
        self.assertIsNone(ImageChops.difference(blank, background).getbbox())

        with patch("vcpi.presentation.screen_dashboard.SHORT_REVISION", "0123456"):
            (_, _, known), = dashboard.updates(state)
        bounds = ImageChops.difference(known, unknown).getbbox()
        self.assertIsNotNone(bounds)
        left, top, right, bottom = bounds
        self.assertTrue(region[0] <= left < right <= region[2])
        self.assertTrue(region[1] < top < bottom < region[3])
        self.assertIn(ImageColor.getrgb("#8404D9"), (colour for _, colour in known.crop(bounds).getcolors()))

    def test_page_switch_replaces_previous_pixels_and_gain_repaints_controls(self):
        dashboard = Dashboard((480, 320))
        overview = DashboardState("120.0", "Internal", "STOPPED", 1, 0, _STOPPED_MASTER, _CLOSED_CUE, 10, 0)
        decks = DecksState(None, None, None, None, 0, None)
        controls = MixerControls(-6.0, (0, 0, 0), False, False)
        mixer = MixerState(0, MasterStrip(-1.9, None), True, tuple(MixerStrip(i, i == 1, controls) for i in range(1, 9)))
        for state, previous in ((decks, overview), (mixer, decks), (overview, mixer)):
            (x, y, image), = dashboard.updates(state, previous)
            self.assertEqual((x, y, image.size), (0, 0, (480, 320)))
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 0))
            (_, _, initial), = dashboard.updates(state)
            self.assertEqual(image.tobytes(), initial.tobytes())
            wordmark = image.crop((32, 0, 112, 46))
            colours = {pixel for (pixel,) in struct.iter_unpack("<H", rgb565(wordmark))}
            self.assertIn(0xFF06, colours)  # Logo yellow.
            self.assertIn(0x803B, colours)  # Logo purple.
            self.assertTrue(
                any(pixel >> 11 <= 3 and ((pixel >> 5) & 63) >= 44 and (pixel & 31) <= 4
                    for pixel in colours),
                "expected green in the middle of the logo gradient",
            )
        edited = mixer._replace(strips=(mixer.strips[0]._replace(controls=controls._replace(fader_db=-2.9)),
                                       *mixer.strips[1:]))
        (x, y, patch), = dashboard.updates(edited, mixer)
        self.assertEqual((x % 32, patch.width % 32), (0, 0))
        (_, _, image), = dashboard.updates(mixer)
        image.paste(patch, (x, y))
        (_, _, expected), = dashboard.updates(edited)
        self.assertEqual(image.tobytes(), expected.tobytes())

    def test_track_peak_patch_adds_and_clears_overload_without_redrawing_controls(self):
        dashboard = Dashboard((480, 320))
        controls = MixerControls(-6.0, (-24.0, 0, 6.0), False, False)
        strips = (MixerStrip(1, True, controls, -18.4), *(MixerStrip(i, False) for i in range(2, 9)))
        quiet = MixerState(0, MasterStrip(0, None), True, strips)
        hot = quiet._replace(strips=(strips[0]._replace(peak_db=0), *strips[1:]))
        stopped = quiet._replace(running=False, strips=(strips[0]._replace(peak_db=None), *strips[1:]))
        (_, _, image), = dashboard.updates(quiet)
        (_, _, readout), (x, _, meter) = dashboard.updates(hot, quiet)
        self.assertEqual((x % 32, meter.width % 32), (0, 0))
        self.assertLessEqual(meter.width, 64)
        red = ImageColor.getrgb("#ff8b89")
        self.assertIn(red, (colour for _, colour in readout.getcolors(readout.width * readout.height)))
        near = quiet._replace(strips=(strips[0]._replace(peak_db=-0.1), *strips[1:]))
        (_, _, readout), (_, _, _) = dashboard.updates(near, quiet)
        self.assertNotIn(red, (colour for _, colour in readout.getcolors(readout.width * readout.height)))
        empty = quiet._replace(strips=(MixerStrip(1, True), *strips[1:]))
        for state, previous in ((hot, quiet), (quiet, hot), (stopped, quiet), (empty, stopped), (quiet, empty)):
            for x, y, patch in dashboard.updates(state, previous):
                image.paste(patch, (x, y))
            (_, _, expected), = dashboard.updates(state)
            self.assertEqual(image.tobytes(), expected.tobytes())

    def test_fourteen_db_drop_uses_nearly_half_the_meter(self):
        dashboard = Dashboard((480, 320))
        controls = MixerControls(0, (0, 0, 0), False, False)
        strips = (MixerStrip(1, True, controls), *(MixerStrip(i, False) for i in range(2, 9)))
        silent = MixerState(0, MasterStrip(0, None), True, strips)
        (_, _, baseline), = dashboard.updates(silent)

        def filled(db):
            state = silent._replace(strips=(strips[0]._replace(peak_db=db), *strips[1:]))
            (_, _, image), = dashboard.updates(state)
            # Scan a column through the bar, above the readout and controls.
            return [y for y in range(84, 224) if image.getpixel((26, y)) != baseline.getpixel((26, y))]

        full = filled(0)
        self.assertGreater(len(full), 120)
        before, after = filled(-10), filled(-24)
        self.assertTrue(after)
        self.assertEqual(before[-1], full[-1])
        self.assertEqual(after[-1], full[-1])
        self.assertLess(full[0], before[0])
        self.assertLess(before[0], after[0])
        self.assertAlmostEqual((len(before) - len(after)) / len(full), 14 / 30, delta=0.02)
        self.assertFalse(filled(-30))
        self.assertFalse(filled(-40))

    def test_rgb565_preserves_channel_order_and_byte_order(self):
        image = Image.new("RGB", (3, 1))
        image.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        self.assertEqual(rgb565(image).tobytes(), b"\x00\xf8\xe0\x07\x1f\x00")
