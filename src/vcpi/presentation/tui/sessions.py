"""Browse saved sessions without changing playback and review edits before applying them."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Label, OptionList, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.panels import PanelReply, PanelScreen


def _session_details(data: dict[str, Any]) -> Text:
    text = Text(terminal_literal(data["name"]))
    if data["error"]:
        text.append("\nError: " + terminal_literal(data["error"]), style="red")
        return text

    def section(title: str, rows: list[Any]) -> None:
        text.append("\n" + title, style="bold yellow")
        if not rows:
            text.append(" · None", style="dim")

    section("Track sources", data["tracks"])
    for row in data["tracks"]:
        text.append("\n" + terminal_literal(f"{row['track']:02}  {row['kind']} · {row['name']}"))
    section("Master inserts", data["master_effects"])
    for slot, effect in enumerate(data["master_effects"], 1):
        text.append(f"\n{slot:02}  {terminal_literal(effect)}")
    for key, title in (("audio", "Audio connections"), ("midi", "MIDI connections")):
        section(title, data[key])
        for row in data[key]:
            text.append("\n" + terminal_literal(f"{row['label']}: {row['value']}"))
    return text


def _result(data: dict[str, Any]) -> Text:
    style = "red" if data["errors"] else "yellow" if data["warnings"] else "green"
    text = Text(terminal_literal(data["message"]), style=style)
    for warning in data["warnings"]:
        text.append("\nWarning: " + terminal_literal(warning), style="yellow")
    for error in data["errors"]:
        text.append("\nError: " + terminal_literal(error), style="red")
    return text


class SessionsPanel(PanelScreen):
    BINDINGS = [Binding("escape", "close", show=False), Binding("ctrl+r", "reload", show=False)]
    DEFAULT_CSS = """
    SessionsPanel #session-title { height: 1; }
    SessionsPanel VerticalScroll:focus { background: $boost; }
    SessionsPanel #session-status { height: auto; max-height: 4; }
    SessionsPanel #session-actions { height: 3; }
    SessionsPanel #session-actions Button { margin-top: 1; }
    SessionsPanel #session-name { width: 1fr; margin-right: 1; }
    SessionsPanel #session-review-actions { height: 1; }
    SessionsPanel Button { width: auto; min-width: 10; margin-right: 1; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._busy: str | None = None
        self._names: list[str] = []
        self._target: str | None = None
        self._revision: str | None = None
        self._token: str | None = None
        self._cancel_requested = False

        self._title = Static("Sessions", id="session-title", classes="panel-heading", markup=False)
        self._list = OptionList(id="session-list", classes="split-sidebar")
        self._details = Static(markup=False)
        self._preview = VerticalScroll(self._details, id="session-preview", classes="split-detail")
        self._load = Button("Load", id="session-load", classes="panel-action", disabled=True)
        self._overwrite = Button("Overwrite", id="session-overwrite", classes="panel-action", disabled=True)
        self._entry = Input(placeholder="New session name", id="session-name")
        self._save = Button("Save As", id="session-save-as", classes="panel-action", variant="primary")
        self._workspace = Vertical(
            Label("↑/↓ Browse · Enter Preview · Tab Controls · Ctrl+R Reload · Esc Close"),
            Horizontal(self._list, self._preview, classes="split-browser"),
            Horizontal(self._load, self._overwrite, self._entry, self._save, id="session-actions"),
        )

        self._confirmation = Static(markup=False)
        self._review_text = VerticalScroll(self._confirmation)
        self._cancel = Button("Cancel", id="session-cancel", classes="panel-action")
        self._confirm = Button("Confirm", id="session-confirm", classes="panel-action", variant="warning")
        self._review = Vertical(Label("Review session change", classes="panel-heading"), self._review_text,
                                Horizontal(self._cancel, self._confirm, id="session-review-actions"))
        self._status = Static(markup=False)
        self._status_area = VerticalScroll(self._status, id="session-status")

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            yield self._title
            yield self._workspace
            yield self._review
            yield self._status_area

    def on_mount(self) -> None:
        self._review.display = False
        self.action_reload()

    def _send(self, action: str, payload: dict[str, object]) -> None:
        self._busy = action
        self._request(payload)

    def _show_status(self, message: str | Text) -> None:
        self._status.update(message)
        self._status_area.scroll_home(animate=False)

    def _selected(self) -> str | None:
        index = self._list.highlighted
        return None if index is None else self._names[index]

    def action_reload(self) -> None:
        if self._busy or self._review.display:
            return
        if not self.command_prompt.has_focus:
            self._list.focus()
        self._show_status("Reading sessions…")
        self._send("list", {})

    def _show_list(self, data: dict[str, Any]) -> None:
        selected = data.get("selected", self._selected())
        active = data["active"]
        self._title.update(Text("Sessions · Active: " + terminal_literal(active or "None"),
                                no_wrap=True, overflow="ellipsis"))
        self._names = data["sessions"]
        self._list.clear_options().add_options(
            Text(terminal_literal(name), style="bold" if name == active else "", no_wrap=True, overflow="ellipsis")
            for name in self._names
        )
        if self._names:
            if selected not in self._names:
                selected = active
            self._list.highlighted = self._names.index(selected) if selected in self._names else 0
        self._inspect()

    def _inspect(self) -> None:
        self._revision = None
        self._load.disabled = self._overwrite.disabled = True
        self._preview.scroll_home(animate=False)
        name = self._selected()
        if name is None:
            self._details.update("No saved sessions. Enter a new session name and choose Save As.")
        else:
            self._details.update("Reading session…")
        if not self._busy:
            self._target = name
            if name is not None:
                self._send("inspect", {"action": "inspect", "name": name})

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if self._selected() != self._target and not self._review.display:
            self._show_status("")
            self._inspect()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._preview.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is self._entry:
            self._stage(self._save)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if not self._review.display:
            self._stage(button)
        elif button is self._cancel:
            self.action_close()
        elif button is self._confirm and self._token and not self._busy:
            self._show_status("Applying session change…")
            self._send("apply", {"action": "apply", "token": self._token})

    def _stage(self, button: Button) -> None:
        if self._busy or self._review.display or button.disabled:
            return
        payload: dict[str, object] = {"action": "preview"}
        if button is self._save:
            if not self._entry.value.strip():
                self._show_status("Enter a new session name, then press Enter or choose Save As.")
                self._entry.focus()
                return
            payload.update(edit="save-as", name=self._entry.value)
        elif button in (self._load, self._overwrite):
            if self._revision is None or self._selected() != self._target:
                return
            payload.update(edit="load" if button is self._load else "overwrite",
                           name=self._target, revision=self._revision)
        else:
            return
        self._workspace.display = False
        self._review.display = True
        self._confirmation.update("")
        self._confirm.disabled = True
        self._cancel.focus()
        self._cancel_requested = False
        self._show_status("Preparing preview…")
        self._send("preview", payload)

    def action_close(self) -> None:
        if not self._review.display:
            self.return_to_prompt()
        elif self._busy == "preview":
            self._cancel_requested = True
        elif self._token and not self._busy:
            self._show_status("Cancelling…")
            self._send("cancel", {"action": "cancel", "token": self._token})

    async def receive_reply(self, reply: PanelReply) -> None:
        action, self._busy = self._busy, None
        data = reply.data
        if action == "inspect":
            # Discard stale replies when the cursor moves faster than the daemon.
            if self._selected() != self._target:
                self._inspect()
            elif data is None:
                self._details.update(Text(reply.error, style="red"))
            else:
                self._details.update(_session_details(data))
                self._revision = data["revision"]
                self._overwrite.disabled = self._revision is None
                self._load.disabled = self._revision is None or bool(data["error"])
            return
        if action == "preview" and data is not None:
            self._token = data["token"]
            if self._cancel_requested:
                self.action_close()
                return
            self._confirmation.update("\n".join(map(terminal_literal, data["confirmation"].split("\n"))))
            self._review_text.scroll_home(animate=False)
            self._confirm.disabled = False
            self._show_status("Esc cancels. Tab to Confirm to apply this change.")
            return
        if self._review.display:
            self._token = None
            self._review.display = False
            self._workspace.display = True
            if not self.command_prompt.has_focus:
                self._list.focus()
        if data is None:
            self._show_status(Text(reply.error, style="red"))
        elif action == "cancel":
            self._show_status("Cancelled. No changes made.")
        else:
            self._show_list(data)
            if action == "apply":
                self._entry.value = ""
                self._show_status(_result(data))
            else:
                self._show_status("Choose a session to preview. All changes require confirmation.")
