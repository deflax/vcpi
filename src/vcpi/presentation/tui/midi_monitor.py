"""Filter a short history of generic MIDI input inside MIDI Setup."""

from collections import deque
from collections.abc import Callable
from typing import Any, NamedTuple

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, Label, RichLog, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.panels import PanelReply


_HISTORY = 128
_MESSAGES = {
    "note_on": "Note on", "note_off": "Note off", "control_change": "CC",
    "pitchwheel": "Pitch bend", "aftertouch": "Aftertouch",
}


class _Row(NamedTuple):
    line: str
    search: str


def _row(event: dict[str, Any]) -> _Row:
    channel, kind, number = event["channel"], event["kind"], event["number"]
    message = _MESSAGES[kind]
    aliases = f"channel {channel} ch {channel} ch{channel} {kind}"
    if number is not None:
        message += f" {number}"
        aliases += f" cc{number}" if kind == "control_change" else f" note {number}"
    track = event["track"]
    route = "Unmapped"
    if track is not None:
        route = f"Track {track:02}" + (" (empty)" if event["empty"] else "")
        aliases += f" track {track}"
    port = terminal_literal(event["port"])
    line = f"Ch {channel:02}  {message:<12}  {event['value']:>5}  {route:<16}  {port}"
    return _Row(line, f"{line.casefold()} {aliases}")


class MidiMonitorView(Vertical):
    DEFAULT_CSS = """
    MidiMonitorView #monitor-controls { height: 1; margin: 1 0; }
    MidiMonitorView Input { height: 1; width: 1fr; border: none !important; padding: 0 1; }
    MidiMonitorView Input:focus { background: $boost; }
    MidiMonitorView Button { min-width: 0; width: 10; margin-left: 1; }
    MidiMonitorView RichLog { height: 1fr; overflow: auto; }
    MidiMonitorView RichLog:focus { background: $boost; }
    MidiMonitorView #monitor-status { height: 1; }
    """

    def __init__(self, pause: Callable[[bool], None], clear: Callable[[], None], *, id: str | None = None):
        super().__init__(id=id)
        self._pause = pause
        self._clear = clear
        self._paused = False
        self._opening = True
        self._lost = 0
        self._history: deque[_Row] = deque(maxlen=_HISTORY)
        self._query = ""
        self._filter = Input(placeholder="Port, Ch 01, Note 60, CC 7, Track 02…", id="monitor-filter")
        self._pause_button = Button("Pause", id="monitor-pause", classes="panel-action")
        self._clear_button = Button("Clear", id="monitor-clear", classes="panel-action")
        self._events = RichLog(max_lines=_HISTORY, min_width=1, id="monitor-events")
        self._status = Static("Opening MIDI Monitor…", id="monitor-status", markup=False)

    def compose(self) -> ComposeResult:
        yield Label("MIDI Monitor · Generic inputs · Received, not proof of playback", classes="panel-heading")
        yield Label("Tab Focus · ↑/↓ Scroll history · End Latest · Esc Back")
        with Horizontal(id="monitor-controls"):
            yield Label("Filter ")
            yield self._filter
            yield self._pause_button
            yield self._clear_button
        yield Label("Ch     Message       Value  Route             Input port", classes="panel-heading")
        yield self._events
        yield self._status

    def activate(self) -> None:
        if self.is_mounted and self.display:
            self._filter.focus()

    def reset_view(self) -> None:
        self._filter.value = ""
        self._query = ""
        self._paused = False
        self._opening = True
        self._pause_button.label = "Pause"
        self.clear_history()

    def clear_history(self) -> None:
        self._history.clear()
        self._lost = 0
        self._events.clear()
        self._show_status()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self._opening = not paused
        self._pause_button.label = "Resume" if paused else "Pause"
        self._show_status()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button is self._pause_button:
            self._pause(not self._paused)
        elif event.button is self._clear_button:
            self._clear()

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        query = self._filter.value.strip().casefold()
        if query != self._query:
            self._query = query
            self._refilter()
            self._show_status()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._events.focus()

    def receive_monitor(self, operation: str, reply: PanelReply) -> None:
        data = reply.data
        if data is None:
            self._status.update(Text(reply.error, style="red", no_wrap=True, overflow="ellipsis"))
            return
        if operation == "clear":
            self.clear_history()
            return
        if operation == "open":
            self._opening = False
        elif operation == "read":
            if not data["events"] and not data["lost"]:
                return
            self._lost += data["lost"]
            self._append(data["events"])
        self._show_status()

    def _append(self, events: list[dict[str, Any]]) -> None:
        lines = []
        refilter = False
        for event in events:
            # RichLog prunes unfiltered rows itself. A filtered match can also
            # expire when its replacement is hidden, so rebuild in that case.
            if self._query and len(self._history) == _HISTORY and self._query in self._history[0].search:
                refilter = True
            row = _row(event)
            self._history.append(row)
            if not refilter and self._query in row.search:
                lines.append(row.line)
        if refilter:
            self._refilter()
        elif lines:
            self._events.write("\n".join(lines), shrink=False)

    def _refilter(self) -> None:
        self._events.clear()
        lines = "\n".join(row.line for row in self._history if self._query in row.search)
        if lines:
            self._events.write(lines, shrink=False)

    def _show_status(self) -> None:
        if self._opening:
            self._status.update("Opening MIDI Monitor…")
            return
        state = "Paused" if self._paused else "Live"
        if self._history:
            detail = f"{len(self._events.lines)} of {len(self._history)} recent events shown"
        else:
            detail = "No events" if self._paused else "Waiting for input…"
        loss = f" · {self._lost} lost" if self._lost else ""
        self._status.update(f"{state} · {detail}{loss}")
