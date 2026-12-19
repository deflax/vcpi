"""Browse track sources and inserts, then review a daemon-prepared edit."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Checkbox, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.panels import PanelReply, PanelScreen


_ACTIONS = {
    "pd": "Load Pd patch",
    "vcv": "Load VCV patch",
    "deck": "Load deck file or directory",
    "loop": "Create loop",
    "fx": "Add VST3 effect",
    "clear": "Clear source",
}


def _line(text: str) -> Text:
    return Text(terminal_literal(text), no_wrap=True, overflow="ellipsis")


class TrackSetup(PanelScreen):
    BINDINGS = [Binding("escape", "close", show=False), Binding("ctrl+r", "reload", show=False)]
    DEFAULT_CSS = """
    TrackSetup #track-source { height: auto; max-height: 3; }
    TrackSetup #track-actions { height: auto; max-height: 8; }
    TrackSetup #track-inserts, TrackSetup #track-assets { height: 1fr; }
    TrackSetup .track-buttons { height: 1; }
    TrackSetup .track-buttons Button { width: auto; min-width: 9; margin-right: 1; }
    TrackSetup #track-status { height: auto; max-height: 2; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._busy: str | None = None
        self._target: int | str | None = None
        self._view: dict[str, Any] | None = None
        self._open_target: int | str | None = None
        self._kind = ""
        self._items: list[dict[str, Any]] = []
        self._chosen = ""
        self._token: str | None = None
        self._cancel_requested = False

        self._title = Label("Track Setup", classes="panel-heading")
        self._tracks = OptionList(id="track-targets", classes="split-sidebar")
        self._source = Static(markup=False)
        self._source_area = VerticalScroll(self._source, id="track-source")
        self._actions = OptionList(id="track-actions")
        self._inserts = OptionList(id="track-inserts")
        self._chain = Static(classes="panel-heading", markup=False)
        self._overview = Vertical(self._source_area, self._actions, self._chain, self._inserts,
                                  classes="split-detail")

        self._asset_title = Label(classes="panel-heading")
        self._assets = OptionList(id="track-assets")
        self._entry = Input(id="track-value")
        self._sync = Checkbox("Sync filter", value=True, id="track-sync")
        self._load = Button("Load", id="track-load", classes="panel-action", variant="primary")
        self._browse = Button("Browse", classes="panel-action panel-view-toggle")
        self._back = Button("Back", classes="panel-action panel-view-toggle")
        self._browser = Vertical(self._asset_title, self._assets, self._entry, self._sync,
                                 Horizontal(self._load, self._browse, self._back, classes="track-buttons"),
                                 classes="split-detail")
        self._workspace = Horizontal(self._tracks, self._overview, self._browser, classes="split-browser")

        self._confirmation = Static(markup=False)
        self._review_text = VerticalScroll(self._confirmation)
        self._cancel = Button("Cancel", id="track-cancel", classes="panel-action")
        self._confirm = Button("Confirm", id="track-confirm", classes="panel-action", variant="warning")
        self._review = Vertical(Label("Review change", classes="panel-heading"), self._review_text,
                                Horizontal(self._cancel, self._confirm, classes="track-buttons"))
        self._status = Static(id="track-status", markup=False)

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            yield self._title
            yield Label("↑/↓ Browse · Enter Choose · Tab Controls · Ctrl+R Reload · Esc Cancel/Close")
            yield self._workspace
            yield self._review
            yield self._status

    def on_mount(self) -> None:
        self._review.display = False
        self.action_reload()

    def _selected(self) -> int | str | None:
        index = self._tracks.highlighted
        if index is None:
            return None
        return "master" if index == 16 else index + 1

    def _send(self, action: str, payload: dict[str, object], status: str) -> None:
        self._busy = action
        self._status.update(status)
        self._request(payload)

    def action_reload(self) -> None:
        if self._busy is not None or self._review.display:
            return
        self._target = self._selected()
        self._view = None
        self._overview.display = self._browser.display = False
        if not self.command_prompt.has_focus:
            self._tracks.focus()
        self._title.update("Track Setup")
        self._send("read", {} if self._target is None else {"target": self._target}, "Reading track setup…")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list is self._tracks and self._selected() != self._target:
            self._open_target = None
            self.action_reload()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list is self._tracks and self._busy == "read":
            self._open_target = self._selected()
            return
        if self._busy or self._review.display or self._view is None or self._target != self._selected():
            return
        if event.option_list is self._tracks:
            self._show_overview()
        elif event.option_list is self._actions and self._overview.display:
            kind = event.option.id
            if kind == "clear":
                self._preview("clear")
            elif kind == "loop":
                self._preview("load", kind="loop", value="")
            elif kind:
                self._kind = kind
                self._asset_title.update(_ACTIONS[kind])
                self._entry.placeholder = "Audio file or directory" if kind == "deck" else "Name or path"
                self._sync.display = self._browse.display = kind == "deck"
                self._sync.value = True
                self._overview.display = False
                self._browser.display = True
                self._list_assets("")
        elif event.option_list is self._inserts and self._overview.display:
            self._preview("remove", slot=event.option_index + 1)
        elif event.option_list is self._assets and self._browser.display:
            item = self._items[event.option_index]
            if item["directory"]:
                self._list_assets(item["value"])
            else:
                self._choose(item["value"])
                self._load.focus()

    def _show_overview(self) -> None:
        self._browser.display = False
        self._overview.display = True
        self._actions.focus()
        self._status.update("Choose an action or Tab to the insert chain. Edits require confirmation.")

    def _show_view(self, data: dict[str, Any]) -> None:
        self._view = data
        target = self._target = data["target"]
        master = target == "master"
        self._title.update("Track Setup · Master" if master else f"Track Setup · Track {target:02}")
        self._tracks.clear_options().add_options(
            _line(f"{i:02}  {row['kind']} · {row['name']}" if row else f"{i:02}  Empty")
            for i, row in enumerate(data["tracks"], 1)
        ).add_option("Master")
        self._tracks.highlighted = 16 if master else target - 1
        source = data["source"]
        actions = [] if master else ["pd", "vcv", "deck", "loop"]
        if master or source:
            actions.append("fx")
        if source and not master:
            actions.append("clear")
            label = terminal_literal(f"Source: {source['kind']} · {source['name']}")
            if source["detail"]:
                label += "\n" + terminal_literal(source["detail"])
        else:
            label = "Master bus · effects only" if master else "Source: Empty"
        self._source.update(label)
        self._source_area.scroll_home(animate=False)
        self._actions.clear_options().add_options(Option(_ACTIONS[key], id=key) for key in actions)
        self._actions.highlighted = 0
        effects = data["effects"]
        self._inserts.clear_options().add_options(
            _line(f"{slot:02}  {effect['name']}") for slot, effect in enumerate(effects, 1)
        )
        self._inserts.display = bool(effects)
        if effects:
            self._chain.update("Inserts · Enter to review removal")
        else:
            self._chain.update("No inserts. " + ("Choose Add VST3 effect." if master or source
                                               else "Load a source to add effects."))
        self._overview.display = True
        self._browser.display = False

    def _choose(self, value: str) -> None:
        # Keep the daemon's exact filename even when controls must be escaped for display.
        self._chosen = value
        self._entry.value = terminal_literal(value)

    def _value(self) -> str:
        return self._chosen if self._entry.value == terminal_literal(self._chosen) else self._entry.value

    def _list_assets(self, path: str) -> None:
        self._assets.clear_options()
        self._assets.focus()
        self._choose(path)
        self._entry.disabled = True
        payload = {"action": "browse", "kind": self._kind}
        if self._kind == "deck":
            payload["path"] = path
        self._send("browse", payload, "Browsing…")

    def _show_assets(self, data: dict[str, Any]) -> None:
        self._items = data["items"]
        self._assets.add_options(_line(("▸ " if item["directory"] else "  ") + item["label"])
                                 for item in self._items)
        self._choose(data["path"] or "")
        if self._kind == "deck":
            if any(not item["directory"] for item in self._items):
                self._status.update("Enter opens a folder or picks a file. Load uses the path below the list.")
            else:
                self._status.update("No audio files here. Open another folder or enter a file or directory.")
        elif self._items:
            self._status.update("Choose an item or type a name or path. Load opens a preview.")
        else:
            self._status.update("None found. Enter a name or full path, or choose Back.")
        if not self.command_prompt.has_focus:
            (self._assets if self._items else self._entry).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is self._entry and not self._busy:
            self._load.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if self._review.display:
            if button is self._cancel:
                self.action_close()
            elif button is self._confirm and not self._busy and self._token:
                self._send("apply", {"action": "apply", "token": self._token}, "Applying change…")
            return
        if self._busy or not self._browser.display or self._selected() != self._target:
            return
        if button is self._back:
            self._show_overview()
        elif button is self._browse:
            self._list_assets(self._value())
        elif button is self._load:
            value = self._value()
            if not value:
                self._status.update("Choose an item or enter a name or path first.")
                self._entry.focus()
                return
            fields = {"sync_filter": self._sync.value} if self._kind == "deck" else {}
            self._preview("load", kind=self._kind, value=value, **fields)

    def _preview(self, edit: str, **fields: object) -> None:
        assert self._view is not None
        self._workspace.display = False
        self._review.display = True
        self._confirmation.update("")
        self._confirm.disabled = True
        self._cancel.focus()
        self._cancel_requested = False
        self._send("preview", {"action": "preview", "target": self._target, "identity": self._view["identity"],
                               "edit": edit, **fields}, "Preparing preview…")

    def action_close(self) -> None:
        if self._busy == "preview":
            self._cancel_requested = True
        elif self._token and not self._busy:
            self._send("cancel", {"action": "cancel", "token": self._token}, "Cancelling…")
        else:
            self.return_to_prompt()

    async def receive_reply(self, reply: PanelReply) -> None:
        action, self._busy = self._busy, None
        data = reply.data
        prompt_focused = self.command_prompt.has_focus
        if action == "browse":
            self._entry.disabled = False
        # Arrow keys can move faster than the daemon. Only populate the highlighted target.
        if action in ("read", "browse") and self._selected() != self._target:
            self.action_reload()
            return
        if action == "preview" and data is not None:
            self._token = data["token"]
            if self._cancel_requested:
                self.action_close()
                return
            self._confirmation.update("\n".join(map(terminal_literal, data["confirmation"].split("\n"))))
            self._review_text.scroll_home(animate=False)
            self._confirm.disabled = False
            self._status.update("Esc cancels. Tab to Confirm to apply this change.")
            return
        if self._review.display:
            self._token = None
            self._review.display = False
            self._workspace.display = True
            if not prompt_focused:
                (self._load if self._browser.display else self._actions).focus()
        if data is None:
            self._status.update(Text(reply.error, style="red"))
            if action == "browse" and not prompt_focused:
                self._entry.focus()
        elif action == "browse":
            self._show_assets(data)
        elif action == "cancel":
            self._status.update("Cancelled. No changes made.")
        else:
            self._show_view(data)
            if not prompt_focused and (action == "apply" or self._open_target == self._target):
                self._actions.focus()
            self._open_target = None
            self._status.update(Text(terminal_literal(data.get("message", "Change applied." if action == "apply"
                                                          else "Select a track or Master. Enter opens actions.")),
                                     style="green" if action == "apply" else ""))
