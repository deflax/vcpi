"""Follow the daemon's focused track and request a quantized loop take."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Button, Label, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.panels import PanelReply, PanelScreen


def _take_status(state: dict[str, Any]) -> Text:
    progress = state["progress"]
    if progress is None:
        return Text(terminal_literal(state["status"]), overflow="fold")
    phase = progress["phase"]
    text = Text.assemble((phase.title(), "bold"), f" · Track {progress['track']:02}")
    if phase == "armed":
        text.append(" · Starts on the next bar")
    elif phase == "recording":
        bars = progress["bars_left"]
        text.append(f" · {bars} {'bar' if bars == 1 else 'bars'} left")
    return text


class LoopRecorderPanel(PanelScreen):
    BINDINGS = [Binding("escape", "close", show=False)]
    DEFAULT_CSS = """
    LoopRecorderPanel #loop-target { height: 1; margin: 1 0; }
    LoopRecorderPanel #loop-details { height: 1fr; }
    LoopRecorderPanel #loop-details:focus { background: $boost; }
    LoopRecorderPanel #loop-status { margin-top: 1; }
    LoopRecorderPanel #loop-blocker { color: $warning; }
    LoopRecorderPanel #loop-record { width: 20; margin-top: 1; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._inflight: dict[str, object] | None = None
        self._pending_action: dict[str, object] | None = None
        self._state: dict[str, Any] = {}
        self._target = Static("Reading focused track…", id="loop-target", classes="panel-heading", markup=False)
        self._status = Static(id="loop-status", markup=False)
        self._queued = Static(id="loop-queued", markup=False)
        self._blocker = Static(id="loop-blocker", markup=False)
        self._result = Static(id="loop-result", markup=False)
        self._capture = Static(id="loop-capture", markup=False)
        self._details = VerticalScroll(self._capture, self._status, self._queued, self._blocker,
                                       self._result, id="loop-details")
        self._record = Button("Record", id="loop-record", classes="panel-action", disabled=True)

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            yield Label("Loop Recorder", classes="panel-heading")
            yield Label("↑/↓ Scroll · Tab Focus button · Enter Activate · Esc Close")
            yield self._target
            yield self._details
            yield Label("Four bars from the next downbeat · Current loop plays until replaced")
            yield self._record

    def on_mount(self) -> None:
        self._details.focus()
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

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if (event.button is not self._record or self._record.disabled
                or self._pending_action is not None or self._inflight):
            return
        target = self._state["target"]
        payload = {"action": "record", "track": target["track"], "revision": target["revision"],
                   "generation": target["generation"], "capture": target["capture"]}
        self._result.update(f"Requesting take for track {target['track']:02}…")
        if self._inflight is None:
            self._send(payload)
        else:
            self._pending_action = payload

    async def receive_reply(self, reply: PanelReply) -> None:
        request, self._inflight = self._inflight, None
        if self._pending_action is not None:
            # The press overtook this poll. Never retarget it to the poll's newer focus.
            payload, self._pending_action = self._pending_action, None
            self._send(payload)
            return

        state = reply.data
        if request:
            result = Text(overflow="fold")
            if state is None or state["error"]:
                message = reply.error if state is None else state["message"]
                result.append("Record request: " + terminal_literal(message), style=self.app.current_theme.error)
            self._result.update(result)
        if state is None:
            self._state = {}
            self._record.disabled = True
            self._target.update("Focused track unavailable")
            self._status.update("")
            self._queued.update("")
            self._capture.update("")
            self._blocker.update("" if request else Text(reply.error, overflow="fold"))
            return

        self._record.disabled = state["action"] is None
        if state == self._state:
            return
        target = state["target"]
        if target != self._state.get("target"):
            name = terminal_literal(target["name"]) if target["name"] is not None else "Empty"
            self._target.update(Text(f"Focused track {target['track']:02} · {name}", no_wrap=True, overflow="ellipsis"))
            self._capture.update(Text.assemble(
                ("Capture input", "bold"), " · ", terminal_literal(target["capture_status"]),
                "\n", terminal_literal(target["capture"]), overflow="fold",
            ))
            self._details.scroll_home(animate=False)
        self._status.update(_take_status(state))
        queued = state["queued"]
        self._queued.update("" if queued is None else f"Queued: Track {queued:02}")
        self._blocker.update(Text(terminal_literal(state["blocker"] or ""), overflow="fold"))
        self._record.label = "Queue Next Take" if state["progress"] is not None else "Record"
        self._state = state
