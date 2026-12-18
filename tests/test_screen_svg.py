"""Exercise the dashboard as standalone vector frames without a USB panel."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

from vcpi.loop_recording import RecordingProgress
from vcpi.models import ScreenPages, TrackFocus
from vcpi.presentation.screen_dashboard import SvgDashboard, svg_renderer
from vcpi.presentation.screen_session import SessionColumn, SessionState
from vcpi.presentation.screen_signal_check import SignalCheckState
from vcpi.presentation.screen_state import (
    DashboardState, DecksState, FeaturedDeck, MasterStrip, MixerControls, MixerState, MixerStrip,
    OutputRow, PlaylistRow, PlaylistState, ResourceReading, ResourceUsage, ScreenSample, ScreenSampler, TrackState,
)

_NS = {"s": "http://www.w3.org/2000/svg"}


def _svg_text(root: ET.Element) -> set[str]:
    return {element.text for element in root.findall(".//s:text", _NS) if element.text is not None}


def _text_x(element: ET.Element, label: str, origin: float = 0) -> float | None:
    if element.tag == f'{{{_NS["s"]}}}text' and element.text == label:
        return origin + float(element.attrib["x"])
    if element.tag == f'{{{_NS["s"]}}}svg':
        origin += float(element.get("x", "0"))
    for child in element:
        if (x := _text_x(child, label, origin)) is not None:
            return x
    return None


def _parse_frame(frame: bytes | None) -> ET.Element:
    assert frame is not None
    return ET.fromstring(frame)


class ScreenSvgTests(unittest.TestCase):
    def test_all_live_pages_draw_readouts_as_vector_text(self):
        overview = DashboardState("127.3", "Internal", "RUNNING", 5, 0,
                                  OutputRow("Studio Audio", "ON"), OutputRow("Headphones", "ON"),
                                  20, 10)
        controls = MixerControls(-6, (0, 0, 0), False, False)
        mixer = MixerState(0, MasterStrip(0, -6), True,
                           (MixerStrip(1, True, controls, 0),
                            *(MixerStrip(n, False) for n in range(2, 9))))
        cases = (
            (overview, {"1/7  OVERVIEW", "127.3", "Studio Audio", "Headphones", "ON"}),
            (DecksState(FeaturedDeck(2, "Current Song", True, "ACTIVE", "OFF", 16),
                        (30, 180), (0.25, 0.1), None, 85, bytes((50, 180, 0, 230, 0, 240, 92, 0, 0))),
             {"2/7  DECKS", "Current Song", "-2:30", "NUDGE +0.10", "LOOP OFF / 16 BARS"}),
            (mixer, {"3/7  MIXER", "MASTER", "OVER"}),
            (PlaylistState(2, 4, (PlaylistRow(4, "Loaded Song", 124, "LOADED"),)),
             {"4/7  PLAYLIST", "Loaded Song", "124.0 BPM"}),
            (TrackState(1, 'Bass & <script>', "PURE DATA", "2", "Filter", "880 Hz"),
             {"5/7  TRACK FOCUS", 'Bass & <script>', "880 Hz"}),
            (SessionState((SessionColumn(2, "Loop Song", "1/32 BAR", "RESIZE QUEUED", True, "2"),
                           SessionColumn(3, "Next Song", "32 BARS", "OFF", False)), 2, 0),
             {"6/7  SESSION", "Loop Song", "1/32 BAR", "SET 2", "32 BARS", "OFF"}),
            (SignalCheckState(1, "Bass", "No MIDI route", "warning", (("MIDI", "No generic route"),)),
             {"7/7  SIGNAL CHECK", "No MIDI route", "No generic route"}),
        )
        usage = ResourceUsage(ResourceReading.from_percent(73), ResourceReading.from_percent(92))
        for wide, size in ((False, "0 0 480 320"), (True, "0 0 576 324")):
            dashboard = SvgDashboard(wide=wide)
            previous_heading = None
            for i, (state, expected_text) in enumerate(cases):
                with self.subTest(wide=wide, page=type(state).__name__):
                    root = _parse_frame(dashboard.frame(state, now=i, resources=usage))
                    self.assertEqual(root.get("viewBox"), size)
                    self.assertEqual(root.findall(".//s:image", _NS), [])
                    self.assertEqual(root.findall(".//s:script", _NS), [])
                    labels = _svg_text(root)
                    self.assertTrue(expected_text <= labels, expected_text - labels)
                    readouts = {element.text: element.get("fill") for element in root.findall(".//s:text", _NS)
                                if element.text in {"CPU", "73%", "MEM", "92%"}}
                    self.assertEqual(readouts, {"CPU": "#c2bacb", "73%": "#ffffff", "MEM": "#ff8b89", "92%": "#ff8b89"})
                    self.assertNotIn(previous_heading, labels)
                    previous_heading = next(label for label in expected_text if label.startswith(f"{i + 1}/7"))
                    self.assertIsNone(dashboard.frame(state, now=i + 0.25, resources=usage))

    def test_failed_wide_render_does_not_consume_the_compact_update(self):
        state = TrackState(1, "Bass", "PURE DATA", "2")
        render = svg_renderer(SimpleNamespace(sample=lambda now: ScreenSample(state, ResourceUsage())))
        with patch("vcpi.presentation.screen_dashboard.SvgTile.to_svg",
                   side_effect=[b"compact", ValueError("wide frame failed")]):
            with self.assertRaises(ValueError):
                render(0)
        for frame in render(0.25):
            self.assertIn("Bass", _svg_text(_parse_frame(frame)))

    def test_resource_only_changes_refresh_a_stationary_page_at_the_threshold(self):
        pages = ScreenPages()
        pages.select("track")
        host = SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(), channel_map={},
                               engine=SimpleNamespace(tracks=(None,), underruns=0))
        host.loop_recorder = SimpleNamespace(progress=None)
        sampler = ScreenSampler(host)
        dashboard = SvgDashboard()
        module = "vcpi.presentation.screen_state.psutil"
        with patch(f"{module}.cpu_percent", side_effect=[0, 80, 80.1, 79.9]), \
                patch(f"{module}.virtual_memory", side_effect=[
                    SimpleNamespace(percent=value) for value in (80, 81, 80, 80)
                ]):
            for now, expected in enumerate((
                ("#c2bacb", "--", "#c2bacb", "80%"),
                ("#c2bacb", "80%", "#ff8b89", "81%"),
                ("#ff8b89", "80%", "#c2bacb", "80%"),
                ("#c2bacb", "80%", "#c2bacb", "80%"),
            )):
                with self.subTest(now=now):
                    sample = sampler.sample(now)
                    root = _parse_frame(dashboard.frame(sample.state, now=now, resources=sample.resources))
                    readouts = []
                    for tile in root.findall("s:svg", _NS):
                        texts = tile.findall("s:text", _NS)
                        if texts and texts[0].text in ("CPU", "MEM"):
                            readouts.extend((texts[0].get("fill"), texts[1].text))
                    self.assertEqual(tuple(readouts), expected)

    def test_recording_progress_updates_both_layouts_on_a_stationary_page(self):
        pages = ScreenPages()
        pages.select("track")
        recorder = SimpleNamespace(progress=None)
        host = SimpleNamespace(screen_pages=pages, track_focus=TrackFocus(), channel_map={},
                               engine=SimpleNamespace(tracks=(None,), underruns=0), loop_recorder=recorder)
        render = svg_renderer(ScreenSampler(host))
        cases = (
            (RecordingProgress(2, "armed"), "ARMED T02 / NEXT BAR"),
            (RecordingProgress(2, "recording", 4), "REC T02 / 4 BARS LEFT"),
            (RecordingProgress(2, "recording", 1), "REC T02 / 1 BAR LEFT"),
            (RecordingProgress(2, "saving"), "SAVING T02"),
            (None, None),
        )
        for i, (progress, expected) in enumerate(cases):
            recorder.progress = progress
            now = i / 10
            for frame in render(now):
                labels = _svg_text(_parse_frame(frame))
                self.assertIn("5/7  TRACK FOCUS", labels)
                self.assertEqual({label for label in labels if "T02" in label},
                                 {expected} if expected else set())
            self.assertEqual(render(now), (None, None))

    def test_wide_overview_groups_transport_apart_from_clock_and_audio(self):
        state = DashboardState("127.3", "Internal", "RUNNING", 5, 0,
                               OutputRow("Studio Audio", "ON"), OutputRow("Headphones", "CLOSED"), 20, 10)
        root = _parse_frame(SvgDashboard(wide=True).frame(state, now=0))
        tempo = _text_x(root, "127.3")
        transport = _text_x(root, "RUNNING")
        clock = _text_x(root, "Internal")
        master = _text_x(root, "Studio Audio")
        cue = _text_x(root, "Headphones")
        assert tempo is not None and transport is not None and clock is not None
        assert master is not None and cue is not None
        self.assertLess(max(tempo, transport), min(clock, master, cue))

    def test_wide_mixer_gives_each_track_more_room(self):
        state = MixerState(8, MasterStrip(0, -6), True,
                           tuple(MixerStrip(n, False) for n in range(9, 17)))
        compact = _parse_frame(SvgDashboard().frame(state, now=0))
        wide = _parse_frame(SvgDashboard(wide=True).frame(state, now=0))

        def span(root: ET.Element) -> float:
            first = _text_x(root, "09")
            last = _text_x(root, "16")
            assert first is not None and last is not None
            return last - first

        self.assertGreater(span(wide), span(compact))
        first = _text_x(wide, "09")
        master = _text_x(wide, "MASTER")
        assert first is not None and master is not None
        self.assertGreaterEqual(first, 24)
        self.assertLess(master, 576 - 32)

    def test_long_playlist_titles_are_truncated_without_scrolling(self):
        title = ("A long song title that cannot fit on a single row of the playlist " * 2).rstrip()
        row = PlaylistRow(1, title, 128, "")
        playlist = PlaylistState(4, rows=(row,))
        for wide in (False, True):
            with self.subTest(wide=wide):
                dashboard = SvgDashboard(wide=wide)
                labels = _svg_text(_parse_frame(dashboard.frame(playlist, now=0)))
                (display_title,) = (label for label in labels if label.startswith("A long song title"))
                self.assertTrue(display_title.endswith("..."), display_title)
                self.assertTrue(title.startswith(display_title[:-3]), display_title)
                self.assertIn("128.0 BPM", labels)
                self.assertIsNone(dashboard.frame(playlist, now=1.5))
                emptied = playlist._replace(rows=())
                labels = _svg_text(_parse_frame(dashboard.frame(emptied, now=2)))
                self.assertNotIn(display_title, labels)
                self.assertIsNone(dashboard.frame(emptied, now=3))
