"""Browse one read-only audio owner snapshot inside Audio Setup."""

from collections.abc import Callable
from time import strftime
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Label, OptionList, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.panels import PanelReply


class AudioDiagnostics(Vertical):
    DEFAULT_CSS = """
    AudioDiagnostics #audio-diagnostic-heading { height: 1; }
    AudioDiagnostics #audio-diagnostic-status { width: 1fr; }
    AudioDiagnostics #audio-diagnostic-refresh { min-width: 11; }
    AudioDiagnostics #audio-diagnostic-sections { width: 24; border-top: none; border-bottom: none; }
    AudioDiagnostics #audio-diagnostic-scroll:focus { background: $boost; }
    AudioDiagnostics #audio-diagnostic-detail { height: auto; }
    """

    def __init__(self, request: Callable[[], None], *, id: str | None = None):
        super().__init__(id=id)
        self._request = request
        self._sections: list[dict[str, Any]] = []
        self._status = Static(id="audio-diagnostic-status", markup=False)
        self._refresh_button = Button("Refresh", id="audio-diagnostic-refresh", classes="panel-action")
        self._chooser = OptionList(id="audio-diagnostic-sections", classes="split-sidebar")
        self._detail = Static(id="audio-diagnostic-detail", markup=False)
        self._scroll = VerticalScroll(self._detail, id="audio-diagnostic-scroll", classes="split-detail")
        self._peaks = Static(id="audio-diagnostic-peaks", markup=False)

    def compose(self) -> ComposeResult:
        with Horizontal(id="audio-diagnostic-heading"):
            yield Label("Audio Diagnostics · Read only · ", classes="panel-heading")
            yield self._status
            yield self._refresh_button
        yield Label("↑/↓ Browse · Tab Scroll details · Ctrl+R Refresh · Esc Routes")
        with Horizontal(classes="split-browser"):
            yield self._chooser
            yield self._scroll
        yield self._peaks

    def activate(self) -> None:
        self._chooser.focus()

    def set_reading(self) -> None:
        if self._refresh_button.has_focus:
            self._chooser.focus()
        self._refresh_button.disabled = True
        self._status.update("Reading snapshot…")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._request()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._show_detail()
        self._scroll.scroll_home(animate=False)

    def receive_diagnostics(self, reply: PanelReply) -> None:
        self._refresh_button.disabled = False
        if reply.data is None:
            sections = [{"id": "audiolive", "title": "Engine", "rows": [["Unavailable", reply.error]]}]
        else:
            sections = reply.data["diagnostics"]

        index = self._chooser.highlighted
        selected = self._sections[index]["id"] if index is not None else None
        self._sections = sections
        current = next((i for i, section in enumerate(sections) if section["id"] == selected), 0)
        with self._chooser.prevent(OptionList.OptionHighlighted):
            self._chooser.clear_options().add_options(
                Text("Engine" if i == 0 else terminal_literal(section["title"]), no_wrap=True, overflow="ellipsis")
                for i, section in enumerate(sections)
            )
            self._chooser.highlighted = current

        unavailable = sections[0]["rows"][0][0] == "Unavailable"
        self._status.update("No snapshot" if unavailable else strftime("Snapshot received %H:%M:%S"))
        if unavailable or sections[current]["id"] != selected:
            self._scroll.scroll_home(animate=False)
        self._show_detail()

    def _show_detail(self) -> None:
        index = self._chooser.highlighted
        if index is None:
            return
        section = self._sections[index]
        theme = self.app.current_theme
        text = Text(terminal_literal(section["title"]), style="", overflow="fold")
        text.stylize(f"bold {theme.accent}")
        for field, value in section["rows"]:
            text.append(f"\n{terminal_literal(field)}: ", style="bold")
            text.append(terminal_literal(value), style=theme.error if field == "Unavailable" else "")
        self._detail.update(text)
        if section["rows"][0][0] == "Unavailable":
            self._peaks.update("")
        elif index == 0:
            self._peaks.update("Lifetime peak · Primary output callback only · Since audio owner creation")
        else:
            self._peaks.update("Lifetime peak · After inserts, before mixer · Since track creation")
