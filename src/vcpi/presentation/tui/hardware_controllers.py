"""Browse expected hardware maps and cached bindings inside MIDI Setup."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Label, OptionList, Static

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


class HardwareControllers(Vertical):
    DEFAULT_CSS = """
    HardwareControllers .split-sidebar { width: 25; }
    HardwareControllers OptionList { border-top: none !important; border-bottom: none !important; }
    HardwareControllers #controller-bindings { height: 1fr; }
    HardwareControllers #controller-devices { height: 3; }
    HardwareControllers #controller-inspector:focus { background: $boost; }
    HardwareControllers #controller-detail { margin: 1 0; }
    """

    def __init__(self, request: Callable[[str], None], *, id: str | None = None):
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

    def compose(self) -> ComposeResult:
        yield Label("Hardware Controllers · Expected map, not verified · Read only", classes="panel-heading")
        yield Label("↑/↓ Browse · Tab Bindings / scroll details · Ctrl+R Reload · Esc Back")
        with Horizontal(classes="split-browser"):
            with Vertical(classes="split-sidebar"):
                yield self._devices
                yield Label("Bindings", classes="panel-heading")
                yield self._bindings_list
            yield self._inspector

    def activate(self) -> None:
        self._devices.focus()
        self.refresh_controller()

    def refresh_controller(self) -> None:
        self._request(self._controller)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if event.option_list is self._devices:
            controller = _DEVICES[self._devices.highlighted or 0][0]
            if controller != self._controller:
                self._controller = controller
                self._clear(Text("Reading controller map…"))
                self.refresh_controller()
        else:
            self._show_detail()
            self._inspector.scroll_home(animate=False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_list is self._devices:
            self._bindings_list.focus()

    def _clear(self, message: Text) -> None:
        self._data = {}
        self._bindings_list.clear_options()
        self._ports.update(message)
        self._detail.update("")
        self._description.update("")
        self._inspector.scroll_home(animate=False)

    def receive_controller(self, controller: str, reply: PanelReply) -> None:
        if controller != self._controller:
            self.refresh_controller()
            return
        data = reply.data
        if data is None:
            self._clear(Text(reply.error, style=self.app.current_theme.error, overflow="fold"))
            return
        if data["controller"] != controller or data == self._data:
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
