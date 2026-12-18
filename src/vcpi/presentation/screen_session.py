"""Session screen: configured and active loop sizes across decks."""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING, NamedTuple

from vcpi.deck_bank import current_song_label, deck_loop_bars_label, deck_loop_display_bars
from vcpi.models import is_deck_track, is_empty_loop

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
    engine = host.engine
    with getattr(engine, "state_lock", nullcontext()):
        indices = [index for index, track in enumerate(engine.tracks) if is_deck_track(track)]
        total = len(indices)
        if not total:
            return SessionState((), 0, 0)
        before_target = sum(index < target for index in indices)
        start = min(before_target, total - 1) // _BANK_SIZE * _BANK_SIZE
        decks = []
        for index in indices[start:start + _BANK_SIZE]:
            track = engine.tracks[index]
            decks.append((index, None if is_empty_loop(track) else track.deck.copy()))
    columns = []
    for index, deck in decks:
        if deck is None:
            columns.append(SessionColumn(index + 1, "Empty loop", "", "EMPTY", index == target))
            continue
        state = deck.get("loop_state", "off")
        selected = deck.get("loop_bars", 16)
        bars = deck_loop_display_bars(deck)
        length = f"{deck_loop_bars_label(bars)} {'BARS' if bars > 1 else 'BAR'}"
        title = current_song_label(deck, "Title unavailable")
        status = _STATUS[state][bool(deck.get("play"))]
        columns.append(SessionColumn(index + 1, title, length, status, index == target,
                                     deck_loop_bars_label(selected) if bars != selected else ""))
    return SessionState(tuple(columns), total, start)
