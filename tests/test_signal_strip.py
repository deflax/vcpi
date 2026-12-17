"""Live prompt shows measured sends, even when there is no master output."""

import json
import unittest

from prompt_toolkit.formatted_text import FormattedText, fragment_list_to_text
from prompt_toolkit.utils import get_cwidth

from vcpi.presentation.signal_strip import read_signal_snapshot, signal_prompt


def frame(tracks: list[list[object]] | None = None, **options: object) -> list[str]:
    data: dict[str, object] = dict(
        running=True, fault=False, master_routed=True, master_peak=0.25, tracks=tracks or [],
    )
    data.update(options)
    return [json.dumps(data)]


def render(lines: list[str], columns: int = 100) -> FormattedText:
    snapshot = read_signal_snapshot(lines)
    if snapshot is None:
        raise AssertionError(f"invalid test snapshot: {lines!r}")
    return signal_prompt(snapshot, columns)


class SignalStripTests(unittest.TestCase):
    def test_only_measured_destinations_light_even_without_master_route(self):
        fragments = render(frame([
            [1, "Silent", 0, 0, 0.0009],
            [3, "Bass", 0.2, 0, 0],
            [7, "Drums", 0.8, 0, 1.0],
            [12, "Pad", 0, 0.05, 0],
        ], master_routed=False))
        text = fragment_list_to_text(fragments)
        self.assertNotIn("Silent", text)
        self.assertRegex(text, r"03 Bass [▰▱]+ → M\s+·")
        self.assertRegex(text, r"07 Drums [▰▱]+ → M\+OUT\s+·")
        self.assertRegex(text, r"12 Pad [▰▱]+ → CUE")
        self.assertIn("MASTER unrouted", text)
        self.assertIn(("ansiyellow", "M"), fragments)
        self.assertIn(("ansired", "OUT"), fragments)

    def test_all_track_ids_stay_visible_in_order_on_a_narrow_terminal(self):
        tracks: list[list[object]] = [[i, "楽器\x1b\nlong name", 0.5, 0.5, 0.5] for i in range(1, 17)]
        text = fragment_list_to_text(render(frame(tracks), columns=30))
        rows = text.splitlines()
        for i in range(1, 17):
            self.assertIn(f"{i:02d} ", rows[i - 1])
        self.assertTrue(all(get_cwidth(row) < 30 for row in rows), rows)
        self.assertNotIn("\x1b", text)
        self.assertEqual(rows[-1], "vcpi> ")

    def test_quiet_stopped_and_fault_are_distinct(self):
        for options, label in (({}, "SIGNAL quiet"), ({"running": False}, "AUDIO stopped"),
                               ({"running": False, "fault": True}, "AUDIO fault")):
            with self.subTest(options=options):
                self.assertIn(label, fragment_list_to_text(render(frame(**options))))

    def test_malformed_frames_cannot_render_a_misleading_strip(self):
        for lines in (None, [], ["unknown request"], frame([[0, "x", 0, 0, 1]]),
                      frame([[1, "x", 0, 0, float("nan")]]), frame(master_peak=True),
                      frame([[1, "x", 1, 0, 0], [1, "y", 0, 0, 1]])):
            with self.subTest(lines=lines):
                self.assertIsNone(read_signal_snapshot(lines))


if __name__ == "__main__":
    unittest.main()
