"""Session screen: configured and active loop sizes across decks."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from vcpi.deck_bank import current_song_label, deck_loop_bars_label

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

_BANK_SIZE = 6
# Native loop_state, not the loop switch: the switch is off during a queued exit.
# Labels are ordered (paused, playing).
_STATUS = {
    "off": ("OFF", "OFF"),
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
    selected: str = ""  # A different size selected while the active loop is held.


class SessionState(NamedTuple):
    columns: tuple[SessionColumn, ...]
    total: int
    start: int


def session_state(host: VcpiCore, target: int) -> SessionState:
    """Bank decks by track order, using only the applied daemon caches."""
    decks = [(index, track.deck) for index, track in enumerate(host.engine.tracks)
             if track is not None and track.source_type == "deck"]
    total = len(decks)
    if not total:
        return SessionState((), 0, 0)
    before_target = sum(index < target for index, _ in decks)
    start = min(before_target, total - 1) // _BANK_SIZE * _BANK_SIZE
    columns = []
    for i in range(start, min(start + _BANK_SIZE, total)):
        index, deck = decks[i]
        state = deck.get("loop_state", "off")
        selected = deck.get("loop_bars", 16)
        bars = (deck.get("active_loop_bars") or selected) if state != "off" else selected
        length = f"{deck_loop_bars_label(bars)} {'BARS' if bars > 1 else 'BAR'}"
        title = current_song_label(deck, "Title unavailable")
        status = _STATUS[state][bool(deck.get("play"))]
        columns.append(SessionColumn(index + 1, title, length, status, index == target,
                                     deck_loop_bars_label(selected) if bars != selected else ""))
    return SessionState(tuple(columns), total, start)
