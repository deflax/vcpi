"""Session columns follow applied loops and focus, not playlist requests."""

import unittest
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from vcpi.models import TrackFocus
from vcpi.presentation.screen_session import session_state

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


def deck(title, state, *, playing=True, selected=16, active=0, **cache):
    return SimpleNamespace(source_type="deck", deck=dict(
        track_title=title, loop_state=state, play=playing, loop_bars=selected,
        active_loop_bars=active, **cache,
    ))


def host_with(*tracks):
    return cast("VcpiCore", SimpleNamespace(track_focus=TrackFocus(), engine=SimpleNamespace(tracks=tracks)))


class ScreenSessionTests(unittest.TestCase):
    def test_only_live_deck_loops_appear_in_track_order(self):
        host = host_with(
            None, deck("Configured only", "off", selected=8),
            deck("breaks.wav", "looping", active=0.25, loading=True, track_id="current",
                 requested_track_id="incoming", song_labels={"current": "DJ - Breaks", "incoming": "Next"}),
            SimpleNamespace(source_type="instrument"),
            deck("Stabs", "armed", selected=2),
        )
        host.track_focus.select(4)
        state = session_state(host)
        self.assertEqual((state.total, state.start), (2, 0))
        self.assertEqual(state.columns, ((3, "DJ - Breaks", "1/4 BAR", "LOOPING", False),
                                         (5, "Stabs", "2 BARS", "NEXT DOWNBEAT", True)))

    def test_paused_decks_keep_their_held_and_armed_loops(self):
        state = session_state(host_with(deck("Tail", "looping", playing=False, active=1),
                                        deck("Pickup", "armed", playing=False, selected=0.5)))
        self.assertEqual([(col.length, col.status) for col in state.columns],
                         [("1 BAR", "PAUSED"), ("1/2 BAR", "ARMED / PAUSED")])

    def test_queued_changes_keep_applied_lengths_until_they_take_effect(self):
        exiting = deck("Bass", "exit queued", selected=8, active=4, loop=False)
        resizing = deck("Beat", "resize queued", selected=2, active=1/32)
        host = host_with(exiting, resizing)
        self.assertEqual([(col.length, col.status) for col in session_state(host).columns],
                         [("4 BARS", "EXIT QUEUED"), ("1/32 BAR", "RESIZE QUEUED")])
        exiting.deck.update(loop_state="off", active_loop_bars=0)
        resizing.deck.update(loop_state="looping", active_loop_bars=2)
        self.assertEqual(session_state(host).columns, ((2, "Beat", "2 BARS", "LOOPING", False),))

    def test_focus_selects_stable_banks_of_six_active_entries(self):
        tracks = [deck(str(i), "armed") if i in (1, 3, 5, 6, 8, 10, 12, 14) else None
                  for i in range(1, 17)]
        host = host_with(*tracks)
        for focus, start, numbers in ((1, 0, (1, 3, 5, 6, 8, 10)),
                                      (10, 0, (1, 3, 5, 6, 8, 10)),
                                      (11, 6, (12, 14)), (12, 6, (12, 14)), (16, 6, (12, 14))):
            with self.subTest(focus=focus):
                host.track_focus.select(focus - 1)
                state = session_state(host)
                self.assertEqual((state.total, state.start), (8, start))
                self.assertEqual(tuple(col.number for col in state.columns), numbers)
                self.assertEqual([col.number for col in state.columns if col.focused],
                                 [focus] if focus in numbers else [])

    def test_empty_bank_and_focus_past_exact_bank_boundary(self):
        host = host_with(*[deck(str(i), "armed") for i in range(6)], None)
        host.track_focus.select(6)
        state = session_state(host)
        self.assertEqual((state.total, state.start, tuple(col.number for col in state.columns)),
                         (6, 0, (1, 2, 3, 4, 5, 6)))
        self.assertEqual(session_state(host_with(None, deck("Song", "off"))), ((), 0, 0))
