"""Live shared clock readout and explicit transport controls."""

from collections import deque
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from vcpi.presentation.tui.panels import PanelReply, PanelScreen

_SOURCES = {"auto": "Auto", "internal": "Internal", "link": "Ableton Link", "beatstep": "BeatStep Pro"}
_TRANSPORT = ("start", "stop", "continue", "align")


def _line(text: str, style: str = "") -> Text:
    return Text(text, style=style, no_wrap=True, overflow="ellipsis")


def _tempo_label(value: float) -> str:
    return f"{value:.2f}" if 0.01 <= value < 1000 else f"{value:.3g}"


class ClockPanel(PanelScreen):
    BINDINGS = [Binding("escape", "close", show=False)]
    DEFAULT_CSS = """
    ClockPanel .clock-line, ClockPanel .clock-actions { height: 1; }
    ClockPanel #clock-controls { height: 1fr; margin-top: 1; }
    ClockPanel #clock-sources { height: 6; }
    ClockPanel #clock-tempo-controls { height: 3; }
    ClockPanel #clock-bpm { width: 18; margin-right: 1; }
    ClockPanel #clock-set-bpm { margin-top: 1; }
    ClockPanel Button { min-width: 10; width: auto; margin-right: 1; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._inflight: dict[str, object] | None = None
        self._edits: deque[dict[str, object]] = deque()
        self._last: dict[str, Any] | None = None
        self._synced_tempo = ""

        self._position = Static("Reading shared clock…", classes="clock-line", markup=False)
        self._authority = Static(classes="clock-line", markup=False)
        self._health = Static(classes="clock-line", markup=False)
        self._link = Static(classes="clock-line", markup=False)
        self._status = Static(classes="clock-line", markup=False)
        self._sources = OptionList(*(Option(label, id=source) for source, label in _SOURCES.items()),
                                   id="clock-sources")
        self._bpm = Input(placeholder="BPM", id="clock-bpm", select_on_focus=True)
        self._set_bpm = Button("Set BPM", id="clock-set-bpm", classes="panel-action")
        self._enable = Button("Enable Link", id="clock-enable-link", classes="panel-action")
        self._disable = Button("Disable Link", id="clock-disable-link", classes="panel-action")
        self._transport = {action: Button(action.title(), id=f"clock-{action}", classes="panel-action")
                           for action in _TRANSPORT}

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            yield Label("Clock & Transport", classes="panel-heading")
            yield Label("Tab Controls · ↑/↓ Clock Source · Enter Apply · Esc Close")
            yield self._position
            yield self._authority
            yield self._health
            with Horizontal(id="clock-controls", classes="split-browser"):
                with Vertical(classes="split-sidebar"):
                    yield Label("Clock source", classes="panel-heading")
                    yield self._sources
                with Vertical(classes="split-detail"):
                    yield Label("Tempo · external clock may override it", classes="panel-heading")
                    yield Horizontal(self._bpm, self._set_bpm, id="clock-tempo-controls")
                    yield self._link
                    yield Horizontal(self._enable, self._disable, classes="clock-actions")
            yield Horizontal(*self._transport.values(), classes="clock-actions")
            yield Label("Start resets to beat one · Continue resumes · Align resets without starting")
            yield self._status

    def on_mount(self) -> None:
        self._sources.focus()
        self._refresh()
        self.set_interval(0.25, self._refresh)

    def action_close(self) -> None:
        self.return_to_prompt()

    def _send(self, payload: dict[str, object]) -> None:
        self._inflight = payload
        self._request(payload)

    def _refresh(self) -> None:
        if self._inflight is None:
            self._send({})

    def _edit(self, action: str, value: object) -> None:
        payload = {"action": action, "value": value}
        self._status.update("Applying clock control…")
        if self._inflight is None:
            self._send(payload)
        else:
            self._edits.append(payload)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        source = event.option.id
        if source is not None and (self._edits or self._inflight or not self._last or source != self._last["source"]):
            self._edit("source", source)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is self._bpm:
            self._edit("bpm", event.value)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if button is self._set_bpm:
            self._edit("bpm", self._bpm.value)
        elif button is self._enable or button is self._disable:
            self._edit("link", button is self._enable)
        else:
            for action, control in self._transport.items():
                if control is button:
                    self._edit("transport", action)
                    break

    async def receive_reply(self, reply: PanelReply) -> None:
        request, self._inflight = self._inflight, None
        if reply.data is None:
            self._status.update(_line(reply.error, "red"))
        else:
            if request:
                if request["action"] == "bpm" and self._bpm.value == request["value"]:
                    self._synced_tempo = self._bpm.value
                self._status.update(_line("Clock control applied.", "green"))
            self._show_clock(reply.data)
        if self._edits:
            self._send(self._edits.popleft())

    def _show_clock(self, state: dict[str, Any]) -> None:
        before, self._last = self._last or {}, state
        if any(before.get(key) != state[key] for key in ("bpm", "bar", "beat", "running")):
            transport = "RUNNING" if state["running"] else "STOPPED"
            position = ("Position —" if state["bar"] is None else
                        f"Bar {state['bar']} · Beat {state['beat']}/{state['beats_per_bar']}")
            self._position.update(Text.assemble((f"{_tempo_label(state['bpm'])} BPM", "bold"), "  ·  ",
                                                (transport, "bold green" if state["running"] else "bold yellow"),
                                                f"  ·  {position}", no_wrap=True, overflow="ellipsis"))
        if before.get("source") != state["source"] or before.get("active") != state["active"]:
            source, active = _SOURCES[state["source"]], _SOURCES[state["active"]]
            self._authority.update(_line(f"Selected: {source}  ·  Active: {active}"))
        if before.get("source") != state["source"]:
            for i, (key, label) in enumerate(_SOURCES.items()):
                self._sources.replace_option_prompt_at_index(i, f"{label} · Selected" if key == state["source"] else label)
                if key == state["source"] and (not before or not self._sources.has_focus):
                    self._sources.highlighted = i
        if any(before.get(key) != state[key] for key in ("status", "position_confirmed", "source", "link_peers")):
            status = state["status"]
            if state["source"] == "link" and state["link_peers"] is None:
                status = "waiting for Ableton Link"
            confirmed = state["position_confirmed"]
            if "position unconfirmed" not in status:
                status += f" · Position {'confirmed' if confirmed else 'unconfirmed'}"
            warning = not confirmed or any(word in status for word in ("holdover", "waiting", "acquiring"))
            self._health.update(_line("Clock status: " + status, "yellow" if warning else ""))

        if not self._bpm.has_focus and self._bpm.value == self._synced_tempo:
            tempo = f"{state['bpm']:.15g}"
            if self._synced_tempo != tempo:
                self._synced_tempo = self._bpm.value = tempo
        if not before or before["link_peers"] != state["link_peers"] or before["link_requested"] != state["link_requested"]:
            peers, requested = state["link_peers"], state["link_requested"]
            if peers is None:
                link = "Off · enable requested" if requested else "Off"
            else:
                link = f"On · {peers} {'peer' if peers == 1 else 'peers'}"
            self._link.update(_line(f"Ableton Link: {link}"))
            self._enable.disabled = peers is not None
            self._disable.disabled = peers is None and not requested
