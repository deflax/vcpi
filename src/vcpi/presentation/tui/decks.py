"""Browse deck playlists with a waveform and transport for the loaded song."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.deck_timeline import DeckTimeline
from vcpi.presentation.tui.panels import PanelReply, PanelScreen


_SongRow = tuple[int, str, float | None, str]


def _time(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes}:{seconds:02d}"


def _line(text: str) -> Text:
    return Text(text, no_wrap=True, overflow="ellipsis")


class DecksPanel(PanelScreen):
    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
    ]
    DEFAULT_CSS = """
    DecksPanel #deck-list { width: 24; }
    DecksPanel .deck-heading { height: 1; }
    DecksPanel #deck-playlist { height: 1fr; }
    DecksPanel .deck-actions { height: 1; }
    DecksPanel .deck-actions Button { min-width: 8; width: auto; margin-right: 1; }
    DecksPanel #deck-status { height: 1; color: $warning; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._busy = False
        self._queued: dict[str, object] | None = None
        self._decks: list[dict[str, Any]] = []
        self._deck: dict[str, Any] | None = None
        self._song_scope: tuple[int, int] | None = None
        self._rows: dict[str, _SongRow] = {}
        self._deck_list = OptionList(id="deck-list", classes="split-sidebar")
        self._playlist = OptionList(id="deck-playlist")
        self._heading = Label("Decks", classes="panel-heading", markup=False)
        self._song_id = Static(classes="deck-heading", markup=False)
        self._timeline = DeckTimeline(id="deck-timeline")
        self._timeline.display = False
        self._loaded = Static("Reading decks…", classes="deck-heading", markup=False)
        self._transport = Static(classes="deck-heading", markup=False)
        self._requested = Static(classes="deck-heading", markup=False)
        self._play = Button("Play", id="play_toggle", classes="panel-action", disabled=True)
        self._cue = Button("Cue", id="cue", classes="panel-action", disabled=True)
        self._cue_set = Button("Set Cue", id="cue_set", classes="panel-action", disabled=True)
        self._status = Static(id="deck-status", markup=False)
        self._command_error = ""

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            yield self._heading
            yield Label("↑/↓ Browse · Enter Select · Tab Controls · Esc Back")
            with Horizontal(classes="split-browser"):
                yield self._deck_list
                with Vertical(classes="split-detail"):
                    yield self._loaded
                    yield self._transport
                    yield self._requested
                    yield self._song_id
                    yield self._timeline
                    yield self._playlist
                    yield Horizontal(self._play, self._cue, self._cue_set, classes="deck-actions")
            yield self._status

    def on_mount(self) -> None:
        self._deck_list.focus()
        self._read()
        self.set_interval(0.5, self._read)

    def action_close(self) -> None:
        self.return_to_prompt()

    def _selected(self) -> int | None:
        index = self._deck_list.highlighted
        return None if index is None else self._decks[index]["track"]

    def _send(self, payload: dict[str, object]) -> None:
        self._busy = True
        self._request(payload)

    def _read(self) -> None:
        if not self._busy:
            number = self._selected()
            self._send({} if number is None else {"track": number})

    def _current(self) -> dict[str, Any] | None:
        return self._deck if self._deck and self._deck["track"] == self._selected() else None

    def _apply(self, action: str, song_id: str, **fields: object) -> None:
        deck = self._current()
        if deck is None or self._queued is not None:
            return
        self._command_error = ""
        payload = {"track": deck["track"], "generation": deck["generation"],
                   "song_id": song_id, "action": action, **fields}
        if self._busy:
            self._queued = payload
        else:
            self._send(payload)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list is self._deck_list and self._current() is None and self._selected() is not None:
            self._command_error = ""
            self._show_deck(None)
            self._read()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        deck = self._current()
        if deck is None:
            return
        if event.option_list is self._deck_list:
            if self._rows:
                self._playlist.focus()
            return
        if event.option_list is not self._playlist or deck["failed"] or event.option.id not in self._rows:
            return
        slot, _, _, marker = self._rows[event.option.id]
        if marker not in {"Excluded", "Requested"} and not (
                event.option.id == deck["loaded"] and not deck["switching"]):
            self._apply("select", event.option.id, slot=slot)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button not in (self._play, self._cue, self._cue_set):
            return
        deck = self._current()
        if deck and deck["loaded"] and not deck["switching"] and not deck["failed"]:
            self._apply(event.button.id, deck["loaded"])

    async def receive_reply(self, reply: PanelReply) -> None:
        self._busy = False
        if reply.data is None:
            self._command_error = reply.error
            self._status.update(_line(self._command_error))
        else:
            self._deck = reply.data["deck"]
            self._show_decks(reply.data["decks"])
            self._show_deck(self._current())
        if self._queued is not None:
            payload, self._queued = self._queued, None
            self._send(payload)
        elif reply.data is not None and self._deck is not None and self._current() is None:
            self._read()

    def _show_decks(self, decks: list[dict[str, Any]]) -> None:
        if decks == self._decks:
            return
        selected = self._selected()
        self._decks = decks
        self._deck_list.clear_options().add_options(
            _line(f"{deck['track']:02}  {terminal_literal(deck['name'])}")
            for deck in decks
        )
        if self._deck is not None:
            numbers = [deck["track"] for deck in decks]
            self._deck_list.highlighted = numbers.index(selected if selected in numbers else self._deck["track"])

    def _show_deck(self, deck: dict[str, Any] | None) -> None:
        self._show_playlist(deck)
        loaded = deck["loaded"] if deck else None
        self._timeline.show_deck(deck)
        self._song_id.display = self._transport.display = bool(loaded)
        enabled = bool(deck and loaded and not deck["switching"] and not deck["failed"])
        self._requested.display = bool(deck and deck["requested"] in self._rows)
        for button in (self._play, self._cue, self._cue_set):
            button.disabled = not enabled
        if deck is None:
            self._heading.update("Decks")
            self._loaded.update("Reading deck…" if self._decks else "No deck or loop tracks loaded.")
            self._requested.update("")
            self._status.update(_line(self._command_error))
            return
        self._heading.update(f"Decks · Track {deck['track']:02}")
        self._play.label = "Pause" if deck["playing"] else "Play"
        if loaded:
            self._song_id.update(_line("ID: " + terminal_literal(loaded)))
            transport = "Playing" if deck["playing"] else "Paused"
            if deck["state"] in {"buffering", "ended"}:
                transport += f" ({deck['state']})"
            position, duration = _time(deck["position"]), _time(deck["duration"])
            cue = "unset" if deck["cue"] is None else _time(deck["cue"])
            self._loaded.update(_line("Loaded: " + terminal_literal(deck["title"] or loaded)))
            self._transport.update(_line(f"{transport}  {position}/{duration}  ·  Cue {cue}"))
        else:
            self._loaded.update("No song loaded.")
        if deck["requested"] in self._rows:
            slot, title, _, _ = self._rows[deck["requested"]]
            label = "Requested" if deck["switching"] else "Request failed"
            self._requested.update(_line(f"{label}: {slot} · {terminal_literal(title)}"))
        else:
            self._requested.update("")
        self._status.update(_line(self._command_error or terminal_literal(deck["error"] or "")))

    def _show_playlist(self, deck: dict[str, Any] | None) -> None:
        scope = (deck["track"], deck["generation"]) if deck else None
        rows: dict[str, _SongRow] = {}
        if deck is not None:
            for song in deck["songs"]:
                song_id = song["id"]
                if song_id == deck["loaded"]:
                    marker = "Loaded"
                elif song_id == deck["requested"]:
                    marker = "Requested" if deck["switching"] else "Failed"
                elif song["excluded"]:
                    marker = "Excluded"
                else:
                    marker = ""
                rows[song_id] = (song["slot"], song["title"], song["bpm"], marker)
        if scope != self._song_scope or tuple(rows) != tuple(self._rows):
            index = self._playlist.highlighted
            option = (self._playlist.get_option_at_index(index)
                      if index is not None and scope == self._song_scope else None)
            wanted = option.id if option is not None else deck["loaded"] if deck else None
            self._playlist.clear_options().add_options(Option(self._song_prompt(*row), id=song_id)
                                                       for song_id, row in rows.items())
            if wanted in rows:
                self._playlist.highlighted = self._playlist.get_option_index(wanted)
        else:
            for i, (song_id, row) in enumerate(rows.items()):
                if row != self._rows[song_id]:
                    self._playlist.replace_option_prompt_at_index(i, self._song_prompt(*row))
        self._song_scope, self._rows = scope, rows

    @staticmethod
    def _song_prompt(slot: int, title: str, bpm: float | None, marker: str) -> Text:
        tempo = f"{bpm:.1f} BPM" if bpm else "pending" if bpm is None else "no grid"
        style = {"Loaded": "bold green", "Requested": "bold yellow", "Failed": "bold red"}.get(marker, "dim")
        return Text.assemble(f"{slot:>4}  {tempo:>10}  ", (f"{marker:9} ", style), terminal_literal(title),
                             no_wrap=True, overflow="ellipsis")
