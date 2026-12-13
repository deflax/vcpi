"""Session columns show applied loop state and configured sizes, not playlist requests."""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from vcpi.presentation.screen_session import session_state

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


def deck(title, state, *, playing=True, selected=16, active=0, **cache):
    return SimpleNamespace(source_type="deck", deck=dict(
        track_title=title, loop_state=state, play=playing, loop_bars=selected,
        active_loop_bars=active, **cache,
    ))


def host_with(*tracks):
    return cast("VcpiCore", SimpleNamespace(engine=SimpleNamespace(tracks=tracks)))


class ScreenSessionTests(unittest.TestCase):
    def test_inactive_decks_still_show_selected_loop_sizes_in_track_order(self):
        host = host_with(
            None, deck("Configured only", "off", selected=8),
            deck("breaks.wav", "looping", active=0.25, loading=True, track_id="current",
                 requested_track_id="incoming", song_labels={"current": "DJ - Breaks", "incoming": "Next"}),
            SimpleNamespace(source_type="instrument"),
            deck("Stabs", "armed", selected=2),
        )
        state = session_state(host, 4)
        self.assertEqual((state.total, state.start), (3, 0))
        self.assertEqual(state.columns, ((2, "Configured only", "8 BARS", "OFF", False, ""),
                                         (3, "DJ - Breaks", "1/4 BAR", "LOOPING", False, "16"),
                                         (5, "Stabs", "2 BARS", "NEXT DOWNBEAT", True, "")))

    def test_one_publication_covers_all_visible_song_and_loop_changes(self):
        first, second = deck("A", "off"), deck("B", "off")
        lock = ExitStack()
        lock.callback(first.deck.update, track_title="C", loop_state="looping", loop_bars=1)
        lock.callback(second.deck.update, track_title="D", loop_state="armed", loop_bars=2)
        host = cast("VcpiCore", SimpleNamespace(engine=SimpleNamespace(
            tracks=[first, second], state_lock=lock)))
        for expected in ([("A", "16 BARS", "OFF"), ("B", "16 BARS", "OFF")],
                         [("C", "1 BAR", "LOOPING"), ("D", "2 BARS", "NEXT DOWNBEAT")]):
            columns = session_state(host, 0).columns
            self.assertEqual([(col.title, col.length, col.status) for col in columns], expected)

    def test_paused_decks_keep_their_held_and_armed_loops(self):
        state = session_state(host_with(deck("Tail", "looping", playing=False, selected=1, active=1),
                                        deck("Pickup", "armed", playing=False, selected=0.5)), 0)
        self.assertEqual([(col.length, col.status) for col in state.columns],
                         [("1 BAR", "PAUSED"), ("1/2 BAR", "ARMED / PAUSED")])

    def test_queued_changes_keep_applied_lengths_until_they_take_effect(self):
        exiting = deck("Bass", "exit queued", selected=8, active=4, loop=False)
        resizing = deck("Beat", "resize queued", selected=2, active=1/32)
        host = host_with(exiting, resizing)
        self.assertEqual([(col.length, col.status, col.selected) for col in session_state(host, 0).columns],
                         [("4 BARS", "EXIT QUEUED", "8"), ("1/32 BAR", "RESIZE QUEUED", "2")])
        exiting.deck.update(loop_state="off", active_loop_bars=0)
        resizing.deck.update(loop_state="looping", active_loop_bars=2)
        self.assertEqual(session_state(host, 0).columns,
                         ((1, "Bass", "8 BARS", "OFF", True, ""), (2, "Beat", "2 BARS", "LOOPING", False, "")))

    def test_target_selects_stable_banks_of_six_decks(self):
        tracks = [deck(str(i), "armed") if i in (1, 3, 5, 6, 8, 10, 12, 14) else None
                  for i in range(1, 17)]
        host = host_with(*tracks)
        for focus, start, numbers in ((1, 0, (1, 3, 5, 6, 8, 10)),
                                      (10, 0, (1, 3, 5, 6, 8, 10)),
                                      (11, 6, (12, 14)), (12, 6, (12, 14)), (16, 6, (12, 14))):
            with self.subTest(focus=focus):
                state = session_state(host, focus - 1)
                self.assertEqual((state.total, state.start), (8, start))
                self.assertEqual(tuple(col.number for col in state.columns), numbers)
                self.assertEqual([col.number for col in state.columns if col.focused],
                                 [focus] if focus in numbers else [])

    def test_empty_bank_and_focus_past_exact_bank_boundary(self):
        host = host_with(*[deck(str(i), "armed") for i in range(6)], None)
        state = session_state(host, 6)
        self.assertEqual((state.total, state.start, tuple(col.number for col in state.columns)),
                         (6, 0, (1, 2, 3, 4, 5, 6)))
        self.assertEqual(session_state(host_with(None, None), 0), ((), 0, 0))
