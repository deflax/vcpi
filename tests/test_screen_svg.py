"""Exercise the dashboard as standalone vector frames without a USB panel."""

import unittest
from xml.etree import ElementTree as ET

from vcpi.presentation.screen_dashboard import (
    DashboardState, DecksState, FeaturedDeck, MasterStrip, MixerControls, MixerState, MixerStrip,
    OutputRow, PlaylistRow, PlaylistState, SvgDashboard, TrackState,
)
from vcpi.presentation.screen_session import SessionColumn, SessionState
from vcpi.presentation.screen_signal_check import SignalCheckState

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
                                  OutputRow("Studio Audio", "LIVE"), OutputRow("No device open", "CLOSED"),
                                  20, 10)
        controls = MixerControls(-6, (0, 0, 0), False, False)
        mixer = MixerState(0, MasterStrip(0, -6), True,
                           (MixerStrip(1, True, controls, 0),
                            *(MixerStrip(n, False) for n in range(2, 9))))
        cases = (
            (overview, {"1/7  OVERVIEW", "127.3", "Studio Audio"}),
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
        for wide, size in ((False, "0 0 480 320"), (True, "0 0 576 324")):
            dashboard = SvgDashboard(wide=wide)
            previous_heading = None
            for i, (state, expected_text) in enumerate(cases):
                with self.subTest(wide=wide, page=type(state).__name__):
                    root = _parse_frame(dashboard.frame(state, now=i))
                    self.assertEqual(root.get("viewBox"), size)
                    self.assertEqual(root.findall(".//s:image", _NS), [])
                    self.assertEqual(root.findall(".//s:script", _NS), [])
                    labels = _svg_text(root)
                    self.assertTrue(expected_text <= labels, expected_text - labels)
                    self.assertNotIn(previous_heading, labels)
                    previous_heading = next(label for label in expected_text if label.startswith(f"{i + 1}/7"))
                    self.assertIsNone(dashboard.frame(state, now=i + 0.25))

    def test_wide_overview_groups_transport_apart_from_clock_and_audio(self):
        state = DashboardState("127.3", "Internal", "RUNNING", 5, 0,
                               OutputRow("Studio Audio", "LIVE"), OutputRow("Headphones", "CLOSED"), 20, 10)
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

    def test_scrolling_moves_and_removing_a_row_stops_its_animation(self):
        title = ("A long song title that cannot fit on a single row of the playlist " * 2).rstrip()
        row = PlaylistRow(1, title, 128, "")
        playlist = PlaylistState(4, rows=(row,))
        for wide in (False, True):
            with self.subTest(wide=wide):
                dashboard = SvgDashboard(wide=wide)
                first = dashboard.frame(playlist, now=0)
                self.assertEqual(first, dashboard.frame(playlist, now=0.5))
                moved = dashboard.frame(playlist, now=1.5)
                self.assertIn(title, _svg_text(_parse_frame(moved)))
                self.assertNotEqual(first, moved)
                emptied = playlist._replace(rows=())
                labels = _svg_text(_parse_frame(dashboard.frame(emptied, now=2)))
                self.assertNotIn(title, labels)
                self.assertIsNone(dashboard.frame(emptied, now=3))
