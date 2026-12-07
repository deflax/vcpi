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


class ScreenSvgTests(unittest.TestCase):
    def test_all_live_pages_draw_readouts_as_vector_text(self):
        dashboard = SvgDashboard()
        overview = DashboardState("127.3", "Internal", "RUNNING", 5, 0,
                                  OutputRow("Studio Audio", "LIVE"), OutputRow("No device open", "CLOSED"),
                                  20, 10)
        controls = MixerControls(-6, (0, 0, 0), False, False)
        mixer = MixerState(0, MasterStrip(0, -6), True,
                           (MixerStrip(1, True, controls, 0),
                            *(MixerStrip(n, False) for n in range(2, 9))))
        cases = (
            (overview, {"1/7  OVERVIEW", "127.3", "Studio Audio"}),
            (DecksState(FeaturedDeck(2, "Current Song", True, "ACTIVE", "OFF"), (30, 180), (0.25, 0.1), (), 0),
             {"2/7  DECKS", "Current Song", "-2:30", "NUDGE +0.10"}),
            (mixer, {"3/7  MIXER", "MASTER", "OVER"}),
            (PlaylistState(2, 4, (PlaylistRow(4, "Loaded Song", 124, "LOADED"),)),
             {"4/7  PLAYLIST", "Loaded Song", "124.0 BPM"}),
            (TrackState(1, 'Bass & <script>', "PURE DATA", "2", "Filter", "880 Hz"),
             {"5/7  TRACK FOCUS", 'Bass & <script>', "880 Hz"}),
            (SessionState((SessionColumn(2, "Loop Song", "4 beats", "LOOPING", True),), 1, 0),
             {"6/7  SESSION", "Loop Song", "LOOPING"}),
            (SignalCheckState(1, "Bass", "No MIDI route", "warning", (("MIDI", "No generic route"),)),
             {"7/7  SIGNAL CHECK", "No MIDI route", "No generic route"}),
        )
        previous_heading = None
        for i, (state, expected_text) in enumerate(cases):
            with self.subTest(page=type(state).__name__):
                frame = dashboard.frame(state, now=i)
                assert frame is not None
                root = ET.fromstring(frame)
                self.assertEqual(root.get("viewBox"), "0 0 480 320")
                self.assertEqual(root.findall(".//s:image", _NS), [])
                self.assertEqual(root.findall(".//s:script", _NS), [])
                labels = _svg_text(root)
                self.assertTrue(expected_text <= labels, expected_text - labels)
                self.assertNotIn(previous_heading, labels)
                previous_heading = next(label for label in expected_text if label.startswith(f"{i + 1}/7"))
                self.assertIsNone(dashboard.frame(state, now=i + 0.25))

    def test_scrolling_moves_and_removing_a_row_stops_its_animation(self):
        dashboard = SvgDashboard()
        title = ("A long song title that cannot fit on a single row of the playlist " * 2).rstrip()
        row = PlaylistRow(1, title, 128, "")
        playlist = PlaylistState(4, rows=(row,))
        first = dashboard.frame(playlist, now=0)
        self.assertEqual(first, dashboard.frame(playlist, now=0.5))
        moved = dashboard.frame(playlist, now=1.5)
        assert moved is not None
        self.assertIn(title, _svg_text(ET.fromstring(moved)))
        self.assertNotEqual(first, moved)
        emptied = playlist._replace(rows=())
        frame = dashboard.frame(emptied, now=2)
        assert frame is not None
        labels = _svg_text(ET.fromstring(frame))
        self.assertNotIn(title, labels)
        self.assertIsNone(dashboard.frame(emptied, now=3))
