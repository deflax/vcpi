"""Cached deck performance status and explicit controls for the loaded song."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Label, OptionList, Static

from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL
from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.deck_timeline import DeckTimeline


_LOOP_SIZES = tuple(DECK_LOOP_BARS_BY_LABEL)
_LOOP_ACTIONS = {
    "off": ("Arm Loop", True),
    "armed": ("Cancel Loop", False),
    "looping": ("Exit Loop", False),
    "resize queued": ("Exit Loop", False),
    "exit queued": ("Re-arm Loop", True),
}


def _bars(label: str) -> str:
    return f"{label} {'bar' if label == '1' or '/' in label else 'bars'}"


def _summary(state: dict[str, Any]) -> Text:
    sync = "off"
    if state["sync"]:
        sync = "on (active)" if state["sync_active"] else "on (waiting)"
    grid = f"{state['bpm']:.1f} BPM" if state["bpm"] else "no beat grid"
    text = Text.assemble(("Sync: ", "bold"), sync, " · ", grid,
                         ("\nLoop: ", "bold"), state["loop_state"], overflow="fold")
    held, requested = state["active_loop_bars"], state["loop_bars"]
    if held and held != requested:
        text.append(f"\nHeld: {_bars(held)} · Requested: {_bars(requested)}")
    else:
        text.append(f" · {_bars(requested)}")
    if state["pending_seek"] is not None:
        text.append(f"\nPending source seek: {state['pending_seek']:.3f} s")

    # The same missing grid or unavailable deck can block several controls.
    reasons: dict[str, list[str]] = {}
    for key, label in (("sync", "Sync"), ("loop", "Loop"), ("loop_bars", "Size"), ("phrase", "Phrase")):
        if reason := state["blockers"][key]:
            reasons.setdefault(reason, []).append(label)
    for key, label in (("sync_error", "Sync"), ("loop_error", "Loop")):
        if reason := state[key]:
            labels = reasons.setdefault(reason, [])
            if label not in labels:
                labels.append(label)
    for reason, labels in reasons.items():
        text.append("\n" + ", ".join(labels) + ": " + terminal_literal(reason), style="yellow")
    return text


class DeckPerformance(Vertical):
    DEFAULT_CSS = """
    DeckPerformance #deck-performance-details { height: 1fr; }
    DeckPerformance #deck-performance-details:focus { background: $boost; }
    DeckPerformance Horizontal { height: 1; }
    DeckPerformance Button { width: 1fr; min-width: 0; }
    DeckPerformance #sync, DeckPerformance #phrase_previous { margin-right: 1; }
    DeckPerformance #deck-size-row { height: 5; }
    DeckPerformance #deck-loop-size { width: 16; height: 5; margin-right: 1; }
    DeckPerformance #deck-size-row Vertical { width: 1fr; padding-top: 1; }
    """

    def __init__(self, apply: Callable[..., None], *, id: str | None = None):
        super().__init__(id=id)
        self._apply = apply
        self._scope: tuple[int, int, str | None] | None = None
        self._state: dict[str, Any] | None = None
        self._status = Static("Select a deck to see its controls.", markup=False)
        self._timeline = DeckTimeline(id="deck-timeline")
        self._details = VerticalScroll(self._timeline, self._status, id="deck-performance-details")
        self._sync = Button("Enable Sync", id="sync", classes="panel-action", disabled=True)
        self._loop_button = Button("Arm Loop", id="loop", classes="panel-action", disabled=True)
        self._sizes = OptionList(*_LOOP_SIZES, id="deck-loop-size", disabled=True)
        self._set_size = Button("Set Size", id="loop_bars", classes="panel-action", disabled=True)
        self._previous = Button("Previous Phrase", id="phrase_previous", classes="panel-action", disabled=True)
        self._next = Button("Next Phrase", id="phrase_next", classes="panel-action", disabled=True)

    def compose(self) -> ComposeResult:
        yield self._details
        yield Horizontal(self._sync, self._loop_button)
        with Horizontal(id="deck-size-row"):
            yield self._sizes
            with Vertical():
                yield Label("↑/↓ Loop size (bars)")
                yield self._set_size
        yield Horizontal(self._previous, self._next)

    def activate(self) -> None:
        self._details.focus()

    def show_deck(self, deck: dict[str, Any] | None) -> None:
        self._timeline.show_deck(deck)
        scope = (deck["track"], deck["generation"], deck["loaded"]) if deck else None
        state = deck["performance"] if deck else None
        if scope == self._scope and state == self._state:
            return
        if scope != self._scope:
            self._details.scroll_home(animate=False)
        if state is None:
            self._status.update("Select a deck to see its controls.")
            self._sizes.highlighted = None
        else:
            self._status.update(_summary(state))
            self._sync.label = "Disable Sync" if state["sync"] else "Enable Sync"
            self._loop_button.label = _LOOP_ACTIONS[state["loop_state"]][0]
            # The highlight is a local draft. Follow external changes only if it
            # still matches the previous snapshot and isn't being edited.
            if scope != self._scope or (self._state and not self._sizes.has_focus
                                        and self._sizes.highlighted == _LOOP_SIZES.index(self._state["loop_bars"])):
                self._sizes.highlighted = _LOOP_SIZES.index(state["loop_bars"])
        self._scope, self._state = scope, state
        for control, key in ((self._sync, "sync"), (self._loop_button, "loop"),
                             (self._sizes, "loop_bars"), (self._set_size, "loop_bars"),
                             (self._previous, "phrase"), (self._next, "phrase")):
            control.disabled = state is None or state["blockers"][key] is not None

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._set_size.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button, state = event.button, self._state
        if button.disabled or state is None:
            return
        if button is self._sync:
            self._apply("sync", value=not state["sync"])
        elif button is self._loop_button:
            self._apply("loop", value=_LOOP_ACTIONS[state["loop_state"]][1])
        elif button is self._set_size:
            index = self._sizes.highlighted
            if index is not None:
                self._apply("loop_bars", value=_LOOP_SIZES[index])
        else:
            self._apply(button.id)
