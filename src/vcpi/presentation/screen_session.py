"""Session screen: the deck loops currently armed or held across tracks."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from vcpi.deck_bank import deck_loop_bars_label

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

_BANK_SIZE = 6
# Native loop_state, not the loop switch: the switch is off during a queued exit.
# Labels are ordered (paused, playing).
_STATUS = {
    "armed": ("ARMED / PAUSED", "NEXT DOWNBEAT"),
    "looping": ("PAUSED", "LOOPING"),
    "resize queued": ("RESIZE QUEUED / PAUSED", "RESIZE QUEUED"),
    "exit queued": ("EXIT QUEUED / PAUSED", "EXIT QUEUED"),
}


class SessionColumn(NamedTuple):
    number: int
    title: str
    length: str
    status: str
    focused: bool


class SessionState(NamedTuple):
    columns: tuple[SessionColumn, ...]
    total: int
    start: int


def session_state(host: VcpiCore) -> SessionState:
    """Bank active decks by track order, using only the applied daemon caches."""
    focus = host.track_focus.snapshot()[0] + 1
    active = []
    before_focus = 0
    for number, track in enumerate(host.engine.tracks, 1):
        if track is None or track.source_type != "deck":
            continue
        deck = track.deck
        labels = _STATUS.get(deck.get("loop_state"))
        if labels is not None:
            active.append((number, deck, labels))
            if number < focus:
                before_focus += 1

    total = len(active)
    if not total:
        return SessionState((), 0, 0)
    start = min(before_focus, total - 1) // _BANK_SIZE * _BANK_SIZE
    columns = []
    for i in range(start, min(start + _BANK_SIZE, total)):
        number, deck, labels = active[i]
        bars = deck.get("active_loop_bars") or deck["loop_bars"]
        length = f"{deck_loop_bars_label(bars)} {'BARS' if bars > 1 else 'BAR'}"
        title = " ".join((deck.get("track_title") or "Title unavailable").split())
        columns.append(SessionColumn(number, title, length, labels[bool(deck.get("play"))], number == focus))
    return SessionState(tuple(columns), total, start)
