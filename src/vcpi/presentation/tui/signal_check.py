"""Browse configured track paths and cached mix peaks without moving daemon focus."""

from collections.abc import Callable
from math import log10
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Label, OptionList, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui import PANEL_SHORTCUTS
from vcpi.presentation.tui.panels import PanelReply, PanelScreen


_PANELS = {key: f"{key.upper()} {label}" for key, label, _ in PANEL_SHORTCUTS}


def _track_prompt(number: int, name: str | None) -> Text:
    label = terminal_literal(name) if name is not None else "Empty"
    return Text(f"{number:02}  {label}", no_wrap=True, overflow="ellipsis")


def _peak(value: float | None) -> str:
    if value is None:
        return "unavailable"
    if value == 0:
        return "silence (0)"
    return f"{20 * log10(value):.1f} dBFS"


class SignalCheckPanel(PanelScreen):
    BINDINGS = [Binding("escape", "close", show=False)]
    DEFAULT_CSS = """
    SignalCheckPanel #signal-tracks { width: 24; border-top: none; border-bottom: none; }
    SignalCheckPanel #signal-route { height: 1fr; }
    SignalCheckPanel #signal-route:focus { background: $boost; }
    SignalCheckPanel #signal-meters { height: auto; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._inflight: dict[str, object] | None = None
        self._names: list[str | None] = []
        self._state: dict[str, Any] = {}
        self._title = Static("Signal Check", classes="panel-heading", markup=False)
        self._tracks = OptionList(id="signal-tracks", classes="split-sidebar")
        self._notice = Static("Reading signal path…", id="signal-notice", markup=False)
        self._stages = Static(id="signal-stages", markup=False)
        self._route = VerticalScroll(self._notice, self._stages, id="signal-route")
        self._meters = Static(id="signal-meters", markup=False)

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            yield self._title
            yield Label("↑/↓ Select track · Tab Scroll route · Esc Close · Read only")
            with Horizontal(classes="split-browser"):
                yield self._tracks
                yield Vertical(self._route, self._meters, classes="split-detail")

    def on_mount(self) -> None:
        self._tracks.focus()
        self._refresh()
        self.set_interval(0.25, self._refresh)

    def action_close(self) -> None:
        self.return_to_prompt()

    def _selected(self) -> int | None:
        index = self._tracks.highlighted
        return None if index is None else index + 1

    def _refresh(self) -> None:
        if self._inflight is None:
            track = self._selected()
            self._inflight = {} if track is None else {"track": track}
            self._request(self._inflight)

    def _clear_path(self, message: Text) -> None:
        self._state = {}
        self._notice.update(message)
        self._stages.update("")
        self._meters.update("")
        self._route.scroll_home(animate=False)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        track = self._selected()
        if track is not None and track != self._state.get("track"):
            self._title.update(f"Signal Check · Track {track:02}")
            self._clear_path(Text("Reading signal path…"))
            self._refresh()

    async def receive_reply(self, reply: PanelReply) -> None:
        request, self._inflight = self._inflight, None
        selected = self._selected()
        if request is not None and request.get("track") != selected:
            # Browsing can overtake a poll. Skip intermediate selections and their errors.
            self._refresh()
            return
        state = reply.data
        if state is None:
            self._clear_path(Text(reply.error, style=self.app.current_theme.error))
            return
        track = state["track"]
        if selected is not None and track != selected:
            return
        names = state["tracks"]
        if not self._names:
            self._tracks.add_options(_track_prompt(i, name) for i, name in enumerate(names, 1))
            self._tracks.highlighted = track - 1
        elif names != self._names:
            for i, name in enumerate(names):
                if name != self._names[i]:
                    self._tracks.replace_option_prompt_at_index(i, _track_prompt(i + 1, name))
        if track != self._state.get("track") or names[track - 1] != self._names[track - 1]:
            name = names[track - 1]
            label = terminal_literal(name) if name is not None else "Empty"
            self._title.update(Text(f"Signal Check · Track {track:02} · {label}", no_wrap=True, overflow="ellipsis"))
        self._names = names
        if state["notice"] != self._state.get("notice"):
            self._show_notice(state["notice"])
        if state["stages"] != self._state.get("stages"):
            self._show_stages(state["stages"])
        if state["meters"] != self._state.get("meters"):
            self._show_meters(state["meters"])
        self._state = state

    def _show_notice(self, notice: dict[str, Any]) -> None:
        theme = self.app.current_theme
        text = Text(overflow="fold")
        severity = notice["severity"]
        message = terminal_literal(notice["text"])
        if severity == "neutral":
            text.append(message, style="bold")
        else:
            color = theme.error if severity == "error" else theme.warning
            text.append("First known blocker", style=f"bold {color}")
        if panel := notice["panel"]:
            text.append(f" · {_PANELS[panel]}", style="bold")
        if severity != "neutral":
            text.append("\n" + message, style="bold")
        self._notice.update(text)

    def _show_stages(self, stages: list[dict[str, Any]]) -> None:
        accent = self.app.current_theme.accent
        text = Text(overflow="fold")
        text.append("Configured routing · not measured", style=f"bold {accent}")
        for stage in stages:
            text.append("\n" + terminal_literal(stage["label"]), style="bold")
            if panel := stage["panel"]:
                text.append(f" [{panel.upper()}]", style=accent)
            text.append(": " + terminal_literal(stage["text"]))
        self._stages.update(text)

    def _show_meters(self, meters: dict[str, float | None]) -> None:
        self._meters.update(Text.assemble(
            ("Measured peaks · cached", f"bold {self.app.current_theme.accent}"),
            f"\nTrack → master (post-fader): {_peak(meters['track'])}",
            f"\nMaster (whole mix, post-gain): {_peak(meters['master'])}",
            ("\nNo capture, direct or cue meters", "dim"),
        ))
