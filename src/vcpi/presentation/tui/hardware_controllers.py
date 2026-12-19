"""Configure hardware ports and browse expected controller maps inside MIDI Setup."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, Label, OptionList, Static
from textual.widgets.option_list import Option

from vcpi.presentation.terminal_text import switch_text, terminal_literal
from vcpi.presentation.tui.panels import PanelReply


_DEVICES = (("midimix", "MIDI Mix"), ("beatstep", "BeatStep Pro"), ("xonek2", "Xone:K2"))


def _append_port(text: Text, label: str, port: str | None, preferred: str | None) -> None:
    text.append(f"\n{label}: ", style="bold")
    if port is None:
        text.append("disconnected")
    else:
        text.append("connected · " + terminal_literal(port))
    if preferred is not None and preferred == port:
        text.append(" (saved)")
    else:
        text.append(" · saved: " + (terminal_literal(preferred) if preferred is not None else "none"))


class _PortPicker(Vertical):
    def __init__(self, direction: str, label: str):
        super().__init__(classes="controller-picker")
        self.direction = direction
        self._label = label
        self.choices = OptionList(id=f"controller-{direction}")
        self.apply = Button(f"Apply {label}", id=f"controller-apply-{direction}",
                            classes="panel-action", variant="primary")
        self.expected: dict[str, str | None] = {}

    def compose(self) -> ComposeResult:
        yield Label(self._label, classes="panel-heading")
        yield self.choices
        yield self.apply

    def selected(self) -> Option | None:
        index = self.choices.highlighted
        return None if index is None else self.choices.get_option_at_index(index)

    def load(self, current: dict[str, str | None], entries: list[dict[str, Any]], error: str | None,
             *, preserve: bool) -> None:
        # A change in one direction shouldn't discard an uncommitted choice in the other.
        selected = self.selected() if preserve and self.expected == current else None
        wanted = selected.id if selected is not None else current["port"] or current["preferred"]
        self.expected = current
        options = [Option("Off · forget saved port")]
        if error:
            options.append(Option(Text("Discovery failed: " + terminal_literal(error)), disabled=True))
        elif not entries:
            options.append(Option("No ports found.", disabled=True))
        highlighted = 0
        for entry in entries:
            name, selectable = entry["name"], entry["selectable"]
            if selectable and name == wanted:
                highlighted = len(options)
            prompt = Text(terminal_literal(f"{entry['status']} · {name}"), overflow="fold")
            options.append(Option(prompt, id=name if selectable else None, disabled=not selectable))
        self.choices.clear_options().add_options(options)
        self.choices.highlighted = highlighted


class HardwareControllers(Vertical):
    DEFAULT_CSS = """
    HardwareControllers .split-sidebar { width: 25; }
    HardwareControllers OptionList { border-top: none !important; border-bottom: none !important; }
    HardwareControllers #controller-bindings { height: 1fr; }
    HardwareControllers #controller-devices { height: 3; }
    HardwareControllers #controller-inspector:focus { background: $boost; }
    HardwareControllers #controller-detail { margin: 1 0; }
    HardwareControllers #controller-editor { height: 5; }
    HardwareControllers .controller-picker { width: 1fr; }
    HardwareControllers .controller-picker OptionList { height: 1fr; }
    HardwareControllers .controller-picker Button { min-width: 20; }
    HardwareControllers #controller-status { height: auto; max-height: 2; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None], *, id: str | None = None):
        super().__init__(id=id)
        self._request = request
        self._controller = _DEVICES[0][0]
        self._data: dict[str, Any] = {}
        self._devices = OptionList(*(title for _, title in _DEVICES), id="controller-devices")
        self._bindings_list = OptionList(id="controller-bindings")
        self._ports = Static("Reading controller map…", id="controller-ports", markup=False)
        self._detail = Static(id="controller-detail", markup=False)
        self._description = Static(markup=False)
        self._inspector = VerticalScroll(self._ports, self._detail, self._description,
                                         id="controller-inspector", classes="split-detail")
        self._pickers = (_PortPicker("input", "Input"), _PortPicker("output", "LED output"))
        self._editor = Horizontal(*self._pickers, id="controller-editor")
        self._editor.display = False
        self._restore_focus: Widget | None = None
        self._status = Static(id="controller-status", markup=False)

    def compose(self) -> ComposeResult:
        yield Label("Hardware Controllers · Expected map, not verified", classes="panel-heading")
        yield Label("↑/↓ Browse · Tab Fields · Enter Select · Ctrl+R Reload ports · Esc Back")
        with Horizontal(classes="split-browser"):
            with Vertical(classes="split-sidebar"):
                yield self._devices
                yield Label("Bindings", classes="panel-heading")
                yield self._bindings_list
            yield self._inspector
        yield self._editor
        yield self._status

    def activate(self) -> None:
        self._devices.focus()

    def _set_busy(self, busy: bool) -> None:
        # Disabling an ancestor blurs its focused child. Restore it only if the
        # user hasn't continued browsing or moved to the command prompt.
        if busy:
            self._restore_focus = self.screen.focused if self._editor.has_focus_within else None
        self._editor.disabled = busy
        if not busy and self._restore_focus is not None:
            if self.screen.focused is None:
                self._restore_focus.focus()
            self._restore_focus = None

    def refresh_controller(self, *, scan: bool = False) -> None:
        payload: dict[str, object] = {"controller": self._controller}
        if scan:
            self._set_busy(True)
            self._status.update("Reading controller ports…")
            payload["scan"] = True
        self._request(payload)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if event.option_list is self._devices:
            controller = _DEVICES[self._devices.highlighted or 0][0]
            if controller != self._controller:
                self._controller = controller
                self._clear()
                self.refresh_controller(scan=True)
        elif event.option_list is self._bindings_list:
            self._show_detail()
            self._inspector.scroll_home(animate=False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_list is self._devices:
            self._bindings_list.focus()
        else:
            for picker in self._pickers:
                if event.option_list is picker.choices:
                    picker.apply.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if self._editor.disabled or not self._editor.display:
            return
        for picker in self._pickers:
            if event.button is picker.apply and picker.display:
                option = picker.selected()
                if option is None or option.disabled:
                    return
                self._set_busy(True)
                self._status.update("Applying controller port…")
                self._request({"controller": self._controller, "direction": picker.direction,
                               "port": option.id, "expected": picker.expected})

    def _clear(self) -> None:
        self._editor.display = False
        self._data = {}
        self._bindings_list.clear_options()
        self._ports.update("Reading controller map…")
        self._detail.update("")
        self._description.update("")
        self._inspector.scroll_home(animate=False)

    def receive_controller(self, reply: PanelReply, *, edited: str | None = None) -> None:
        data = reply.data
        if data is None:
            self._set_busy(False)
            if not self._data:
                self._ports.update("")
            self._status.update(Text(reply.error, style=self.app.current_theme.error, overflow="fold"))
            return
        if data["controller"] != self._controller:
            return
        # Only enumerated replies own the pickers and their compare-and-set snapshots.
        # Cached map updates must not rebase a pending edit or erase its result.
        if "ports" in data:
            for picker in self._pickers:
                direction = picker.direction
                picker.display = direction in data["ports"]
                if picker.display:
                    picker.load(data["input" if direction == "input" else "led"], data["ports"][direction],
                                data["discovery_errors"][direction], preserve=edited is not None and edited != direction)
            self._editor.display = True
            self._set_busy(False)
            conflict = data.get("conflict")
            message = conflict or data.get("message", "")
            style = self.app.current_theme.warning if conflict else self.app.current_theme.success
            self._status.update(Text(terminal_literal(message), style=style, overflow="fold"))
        if data == self._data:
            return
        old, self._data = self._data, data
        if any(data[key] != old.get(key) for key in ("title", "input", "led")):
            ports = Text(overflow="fold")
            ports.append(terminal_literal(data["title"]), style=f"bold {self.app.current_theme.accent}")
            _append_port(ports, "Input", **data["input"])
            if data["led"] is not None:
                _append_port(ports, "LED output", **data["led"])
            self._ports.update(ports)
        if data["description"] != old.get("description"):
            self._description.update(Text(terminal_literal(data["description"]), overflow="fold"))
        self._show_rows(old.get("rows", []), data["rows"])

    def _show_rows(self, previous: list[list[str]], rows: list[list[str]]) -> None:
        index = self._bindings_list.highlighted
        if len(previous) != len(rows) or any(a[0] != b[0] for a, b in zip(previous, rows)):
            # Keep the physical control selected even when a focus change reorders the map.
            control = previous[index][0] if index is not None else None
            with self._bindings_list.prevent(OptionList.OptionHighlighted):
                self._bindings_list.clear_options().add_options(
                    Text(terminal_literal(row[0]), no_wrap=True, overflow="ellipsis") for row in rows
                )
                if rows:
                    self._bindings_list.highlighted = next((i for i, row in enumerate(rows) if row[0] == control), 0)
        elif index is not None and previous[index] == rows[index]:
            return
        self._show_detail()

    def _show_detail(self) -> None:
        index = self._bindings_list.highlighted
        if index is None:
            self._detail.update("No bindings.")
            return
        control, message, target, value, state = self._data["rows"][index]
        text = Text(overflow="fold")
        text.append(terminal_literal(control), style=f"bold {self.app.current_theme.accent}")
        text.append("\nMIDI: ", style="bold").append(terminal_literal(message))
        text.append("\nTarget: ", style="bold").append(terminal_literal(target))
        text.append("\nCached value: ", style="bold").append(switch_text(terminal_literal(value)))
        text.append("\nState: ", style="bold").append(terminal_literal(state))
        self._detail.update(text)
