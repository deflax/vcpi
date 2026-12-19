"""Generic MIDI routing, hardware controller setup, and live input monitoring."""

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.widgets import Button, ContentSwitcher, DataTable, Label, OptionList, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.hardware_controllers import HardwareControllers
from vcpi.presentation.tui.midi_monitor import MidiMonitorView
from vcpi.presentation.tui.panels import PanelReply, PanelScreen

_GRID_WIDTH = 4


def _line(text: str, style: str = "") -> Text:
    return Text(terminal_literal(text), style=style, no_wrap=True, overflow="ellipsis")


class MidiSetup(PanelScreen):
    BINDINGS = [
        Binding("escape", "close", show=False),
        Binding("ctrl+r", "reload", show=False),
        Binding("ctrl+t", "toggle_view", show=False),
        Binding("ctrl+g", "toggle_monitor", show=False),
    ]
    DEFAULT_CSS = """
    MidiSetup #midi-heading { height: 1; }
    MidiSetup #midi-heading Label { width: 1fr; }
    MidiSetup #midi-toggle-view { width: 24; }
    MidiSetup #midi-monitor-view { width: 18; }
    MidiSetup #midi-subpages, MidiSetup #midi-routing { height: 1fr; }
    MidiSetup #midi-routing OptionList { height: 1fr; }
    MidiSetup .midi-buttons { height: 1; }
    MidiSetup .midi-buttons Button { width: 10; min-width: 0; margin-right: 1; }
    MidiSetup #midi-disconnect { width: 12; }
    MidiSetup #midi-reload { width: 8; margin-right: 0; }
    MidiSetup #midi-grid { height: 4; }
    MidiSetup .midi-line { height: 1; }
    MidiSetup #midi-discovery { height: auto; color: $warning; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._busy: str | None = None
        self._controller_inflight: dict[str, Any] | None = None
        self._controller_pending: dict[str, object] | None = None
        self._routing_dirty = False
        self._subpages = ContentSwitcher(initial="midi-routing", id="midi-subpages")
        self._toggle_view = Button("Hardware Controllers", id="midi-toggle-view",
                                   classes="panel-action panel-view-toggle")
        self._controllers = HardwareControllers(self._request_controller, id="midi-controllers")
        self._toggle_monitor = Button("MIDI Monitor", id="midi-monitor-view",
                                      classes="panel-action panel-view-toggle")
        self._monitor = MidiMonitorView(self._pause_monitor, self._clear_monitor, id="midi-monitor")
        self._monitor_open = False
        self._monitor_paused = False
        self._monitor_cursor = 0
        self._monitor_clear_pending = False
        self._monitor_close_pending = False
        self._ports: list[dict[str, Any]] = []
        self._routes: list[int | None] = []
        self._tracks: list[str | None] = []
        self._channel: int | None = None
        self._port_list = OptionList(id="midi-ports")
        self._connect = Button("Connect", classes="panel-action", disabled=True)
        self._disconnect = Button("Disconnect", id="midi-disconnect", classes="panel-action", disabled=True)
        self._reload = Button("Reload", id="midi-reload", classes="panel-action")
        self._discovery = Static(classes="midi-line", id="midi-discovery", markup=False)
        self._grid = DataTable(id="midi-grid", show_header=False, disabled=True)
        self._destinations = OptionList(id="midi-destinations", disabled=True)
        self._change = Static("Select a channel to edit its route.", classes="midi-line", markup=False)
        self._apply = Button("Apply", classes="panel-action", variant="primary", disabled=True)
        self._status = Static("Reading MIDI setup…", classes="midi-line", markup=False)

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            with Horizontal(id="midi-heading"):
                yield Label("MIDI Setup", classes="panel-heading")
                yield self._toggle_view
                yield self._toggle_monitor
            with self._subpages:
                with Vertical(id="midi-routing"):
                    yield Label("Enter Select · Ctrl+T Controllers · Ctrl+G Monitor · Ctrl+R Reload")
                    with Horizontal(classes="split-browser"):
                        with Vertical(classes="split-sidebar"):
                            yield Label("Generic MIDI inputs", classes="panel-heading")
                            yield self._discovery
                            yield self._port_list
                            yield Horizontal(self._connect, self._disconnect, self._reload, classes="midi-buttons")
                        with Vertical(classes="split-detail"):
                            yield Label("Channel → Track · shared by all generic inputs", classes="panel-heading")
                            yield self._grid
                            yield self._change
                            yield self._destinations
                            yield Horizontal(self._apply, classes="midi-buttons")
                    yield self._status
                yield self._controllers
                yield self._monitor

    def on_mount(self) -> None:
        for _ in range(_GRID_WIDTH):
            self._grid.add_column("", width=8)
        for i in range(0, 16, _GRID_WIDTH):
            self._grid.add_row(*(f"{j + 1:02} → —" for j in range(i, i + _GRID_WIDTH)))
        self._port_list.focus()
        self.action_reload()
        self.set_interval(0.75, self._refresh_controllers)
        self.set_interval(0.35, self._poll_monitor)

    def action_close(self) -> None:
        if self._subpages.current != "midi-routing":
            self._show_view("midi-routing")
        else:
            self.return_to_prompt()

    def action_toggle_view(self) -> None:
        self._show_view("midi-routing" if self._subpages.current == "midi-controllers" else "midi-controllers")

    def action_toggle_monitor(self) -> None:
        self._show_view("midi-routing" if self._subpages.current == "midi-monitor" else "midi-monitor")

    def _show_view(self, view: str) -> None:
        if self.departing:
            return
        previous = self._subpages.current
        if previous == "midi-monitor":
            # Finish stopping the old observation window even if the user
            # reopens the view before its last poll comes back.
            self._monitor_close_pending = True
        elif previous == "midi-controllers":
            self._controller_pending = None
            # Controller inputs and generic inputs share ownership of physical ports.
            self._routing_dirty = True
        self._subpages.current = view
        self._toggle_view.label = "Back to MIDI Routing" if view == "midi-controllers" else "Hardware Controllers"
        self._toggle_monitor.label = "Back to Routing" if view == "midi-monitor" else "MIDI Monitor"
        if view == "midi-monitor":
            self._monitor_paused = False
            self._monitor.reset_view()
            self._monitor.set_paused(False)
        else:
            self._monitor_clear_pending = False
        self._sync_requests()
        if view == "midi-controllers":
            self._controllers.refresh_controller(scan=True)
        if view == "midi-routing":
            (self._toggle_monitor if previous == "midi-monitor" else self._toggle_view).focus()
        else:
            self.call_after_refresh(self._focus_view, view)

    def _focus_view(self, view: str) -> None:
        if not self.departing and self._subpages.current == view:
            (self._monitor if view == "midi-monitor" else self._controllers).activate()

    def prepare_departure(self) -> bool:
        if self._monitor_open:
            self._send_monitor("close")
            return True
        return False

    def _send_monitor(self, operation: str) -> None:
        self._busy = f"monitor:{operation}"
        payload: dict[str, object] = {"monitor": operation}
        if operation == "read":
            payload["cursor"] = self._monitor_cursor
        elif operation == "close":
            self._monitor_open = False
        self._request(payload)

    def _sync_monitor(self, *, sample: bool = False) -> None:
        if self._busy is not None or self._controller_inflight is not None:
            return
        if self._monitor_close_pending:
            self._monitor_close_pending = False
            if self._monitor_open:
                self._send_monitor("close")
                return
        live = self._subpages.current == "midi-monitor" and not self._monitor_paused and not self.departing
        if live != self._monitor_open:
            self._send_monitor("open" if live else "close")
        elif live and self._monitor_clear_pending:
            self._monitor_clear_pending = False
            self._send_monitor("clear")
        elif live and sample:
            self._send_monitor("read")

    def _poll_monitor(self) -> None:
        if self._subpages.current == "midi-monitor":
            self._sync_monitor(sample=True)

    def _pause_monitor(self, paused: bool) -> None:
        self._monitor_paused = paused
        if paused:
            self._monitor_close_pending = True
            self._monitor_clear_pending = False
        self._monitor.set_paused(paused)
        self._sync_monitor()

    def _clear_monitor(self) -> None:
        self._monitor.clear_history()
        if not self._monitor_paused:
            self._monitor_clear_pending = True
            self._sync_monitor()

    def _refresh_controllers(self) -> None:
        if self._subpages.current == "midi-controllers":
            self._controllers.refresh_controller()

    def _request_controller(self, payload: dict[str, object]) -> None:
        if self._subpages.current != "midi-controllers" or self.departing:
            return
        if self._busy is None and self._controller_inflight is None:
            self._controller_inflight = payload
            self._request(payload)
        elif "scan" in payload or "direction" in payload:
            # Keep explicit requests behind a poll or monitor close. Browsing to
            # another device replaces the pending request with that device's scan.
            self._controller_pending = payload

    def _sync_requests(self) -> None:
        self._sync_monitor()
        if self.departing or self._busy is not None or self._controller_inflight is not None:
            return
        if self._controller_pending is not None:
            payload, self._controller_pending = self._controller_pending, None
            self._request_controller(payload)
        elif self._routing_dirty and self._subpages.current == "midi-routing":
            self._routing_dirty = False
            self._send("read", {}, "Reading MIDI setup…")

    def action_reload(self) -> None:
        if self._subpages.current == "midi-controllers":
            # Edits already include a fresh scan. Don't replace a queued Apply.
            inflight = self._controller_inflight
            if self._controller_pending is None and not (inflight and "direction" in inflight):
                self._controllers.refresh_controller(scan=True)
        elif self._subpages.current == "midi-monitor":
            self._poll_monitor()
        else:
            self._send("read", {}, "Reading MIDI setup…")

    def _send(self, action: str, payload: dict[str, object], status: str) -> None:
        if not self.departing and self._busy is None and self._controller_inflight is None:
            self._busy = action
            self._status.update(status)
            self._request(payload)

    def _port(self) -> dict[str, Any] | None:
        index = self._port_list.highlighted
        return None if index is None else self._ports[index]

    def _port_controls(self) -> None:
        port = self._port()
        self._connect.disabled = not (port and port["can_connect"])
        self._disconnect.disabled = not (port and (port["connected"] or port["saved"]))
        self._disconnect.label = "Forget" if port and not port["connected"] and port["saved"] else "Disconnect"

    def _route_controls(self) -> None:
        if self._channel is None:
            return
        current, target = self._routes[self._channel], self._destinations.highlighted or None
        title = f"Channel {self._channel + 1:02}: "
        before = f"Track {current:02}" if current is not None else "Unassigned"
        after = f"Track {target:02}" if target is not None else "Unassigned"
        self._change.update(_line(title + (before if target == current else f"{before} → {after}")))
        self._apply.disabled = target == current
        self._apply.label = "Clear" if target is None else "Assign" if current is None else "Move"

    def _select_channel(self, coordinate: Coordinate) -> None:
        channel = coordinate.row * _GRID_WIDTH + coordinate.column
        if not self._routes or channel == self._channel:
            return
        self._channel = channel
        self._destinations.disabled = False
        self._destinations.highlighted = self._routes[channel] or 0
        self._route_controls()

    def on_data_table_cell_highlighted(self, event: DataTable.CellHighlighted) -> None:
        if event.data_table is self._grid:
            self._select_channel(event.coordinate)

    def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        if event.data_table is self._grid:
            self._select_channel(event.coordinate)
            self._destinations.focus()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list is self._port_list:
            self._port_controls()
        elif event.option_list is self._destinations:
            self._route_controls()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list is self._port_list:
            button = next(button for button in (self._connect, self._disconnect, self._reload) if not button.disabled)
            button.focus()
        elif event.option_list is self._destinations and not self._apply.disabled:
            self._apply.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if button is self._toggle_view:
            self.action_toggle_view()
        elif button is self._toggle_monitor:
            self.action_toggle_monitor()
        elif button is self._reload:
            self.action_reload()
        elif button is self._apply and self._channel is not None:
            self._send("route", {"channel": self._channel + 1, "track": self._destinations.highlighted or None,
                                 "expected": self._routes[self._channel]}, "Applying MIDI route…")
        elif button in (self._connect, self._disconnect) and (port := self._port()) is not None:
            action = "connect" if button is self._connect else "disconnect"
            self._send(action, {"action": action, "port": port["name"]}, "Updating MIDI input…")

    async def receive_reply(self, reply: PanelReply) -> None:
        if (payload := self._controller_inflight) is not None:
            self._controller_inflight = None
            if (not self.departing and self._subpages.current == "midi-controllers"
                    and self._controller_pending is None):
                self._controllers.receive_controller(reply, edited=payload.get("direction"))
        else:
            action, self._busy = self._busy, None
            if action and action.startswith("monitor:"):
                self._receive_monitor(action.removeprefix("monitor:"), reply)
            elif not self.departing:
                self._receive_routing(action, reply)
        self._sync_requests()

    def _receive_monitor(self, operation: str, reply: PanelReply) -> None:
        if operation == "open":
            self._monitor_open = reply.data is not None
        if reply.data is not None:
            self._monitor_cursor = reply.data["cursor"]
        if self.departing or self._subpages.current != "midi-monitor":
            return
        if operation == "read" and (self._monitor_paused or self._monitor_clear_pending or self._monitor_close_pending):
            return
        if reply.data is None:
            self._monitor_paused = True
            self._monitor_clear_pending = False
            self._monitor.set_paused(True)
        self._monitor.receive_monitor(operation, reply)

    def _receive_routing(self, action: str | None, reply: PanelReply) -> None:
        data = reply.data
        if data is None:
            self._status.update(_line(reply.error, "red"))
            return
        if "ports" in data:
            self._show_ports(data["ports"], data["discovery_error"])
        self._show_routes(data["tracks"], data["routes"])
        conflict = data.get("conflict")
        message = conflict or data.get("message", "")
        self._status.update(_line(message, "yellow" if conflict else "green"))
        if self._subpages.current != "midi-routing" or self.command_prompt.has_focus:
            return
        if action == "route" or not self._ports and self._port_list.has_focus:
            self._grid.focus()
        elif action in ("connect", "disconnect"):
            self._port_list.focus()

    def _show_ports(self, ports: list[dict[str, Any]], error: str | None) -> None:
        if ports != self._ports:
            port = self._port()
            self._ports = ports
            names = [entry["name"] for entry in ports]
            self._port_list.clear_options().add_options(
                _line(f"{entry['status']} · {entry['name']}") for entry in ports
            )
            if names:
                self._port_list.highlighted = names.index(port["name"]) if port and port["name"] in names else 0
        if error is not None:
            note = f"Discovery failed: {error}"
        else:
            note = "" if ports else "No MIDI inputs found."
        self._discovery.update(_line(note))
        self._port_controls()

    def _show_routes(self, tracks: list[str | None], routes: list[int | None]) -> None:
        previous, self._routes = self._routes, routes
        if self._tracks != tracks:
            highlighted = self._destinations.highlighted or 0
            self._tracks = tracks
            self._destinations.clear_options().add_options([
                "Unassigned",
                *(_line(f"Track {i:02} · {name if name is not None else 'Empty'}") for i, name in enumerate(tracks, 1)),
            ])
            self._destinations.highlighted = highlighted
        for index, owner in enumerate(routes):
            if not previous or previous[index] != owner:
                label = f"T{owner:02}" if owner is not None else "—"
                self._grid.update_cell_at(Coordinate(*divmod(index, _GRID_WIDTH)), f"{index + 1:02} → {label}")
        self._grid.disabled = False
        if self._channel is not None and routes[self._channel] != previous[self._channel]:
            self._destinations.highlighted = routes[self._channel] or 0
        self._route_controls()
