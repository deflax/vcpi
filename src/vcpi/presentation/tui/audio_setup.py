"""Audio routing and on-demand engine diagnostics for the terminal shell."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, ContentSwitcher, Label, OptionList, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.audio_diagnostics import AudioDiagnostics
from vcpi.presentation.tui.panels import PanelReply, PanelScreen


_PICKER_TITLE = "Audio Setup"
_BUS_LABELS = {"master": "Master · speakers", "cue": "Cue · headphones"}


def _route_label(direction: str, target: str | int) -> str:
    if isinstance(target, str):
        return _BUS_LABELS[target]
    return f"Track {target:02} · {'audio input' if direction == 'input' else 'direct output'}"


class AudioSetup(PanelScreen):
    BINDINGS = [
        Binding("escape", "cancel", "Back", show=False),
        Binding("enter", "configure", "Configure", show=False, priority=True),
        Binding("left", "move_field(-1)", show=False),
        Binding("right", "move_field(1)", show=False),
        Binding("ctrl+t", "toggle_diagnostics", show=False),
        Binding("ctrl+r", "refresh_diagnostics", show=False),
    ]
    DEFAULT_CSS = """
    AudioSetup #audio-header { height: 1; }
    AudioSetup #audio-header Label { width: 1fr; }
    AudioSetup #audio-toggle-view { width: 18; }
    AudioSetup #audio-views, AudioSetup #audio-routing { height: 1fr; }
    AudioSetup #audio-settings { height: 1fr; }
    AudioSetup #audio-endpoint { height: auto; max-height: 34vh; }
    AudioSetup #audio-current, AudioSetup #audio-note, AudioSetup #audio-status,
    AudioSetup #audio-validation { height: auto; }
    AudioSetup #audio-note, AudioSetup #audio-validation { color: $warning; }
    AudioSetup #audio-fields { height: auto; }
    AudioSetup #audio-fields Vertical { height: auto; width: 1fr; }
    AudioSetup #audio-right-column { margin-left: 1; }
    AudioSetup #audio-fields OptionList { height: auto; max-height: 24vh; }
    AudioSetup #audio-buttons { height: auto; }
    AudioSetup #audio-buttons Button {
        min-width: 9;
        margin-right: 1;
    }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._devices: dict[str, dict[str, Any]] = {}
        self._selectors: list[str] = []
        self._target: tuple[str, str | int] | None = None
        self._choices: list[tuple[str, str | int]] = []
        self._focus_target: tuple[str, str | int] | None = None
        self._configured_route: dict[str, Any] | None = None
        self._ready = False
        self._selected_endpoint: str | None = None
        self._busy: str | None = None
        self._targets = OptionList(id="audio-targets", classes="split-sidebar")
        self._title = Label(_PICKER_TITLE, classes="panel-heading")
        self._toggle_view = Button("Diagnostics", id="audio-toggle-view", classes="panel-action panel-view-toggle")
        self._views = ContentSwitcher(initial="audio-routing", id="audio-views")
        self._diagnostics = AudioDiagnostics(self.action_refresh_diagnostics, id="audio-diagnostics")
        self._diagnostics_pending = False
        self._endpoint = OptionList(id="audio-endpoint", disabled=True)
        self._left = OptionList(id="audio-left", disabled=True)
        self._right = OptionList(id="audio-right", disabled=True)
        self._current = Static(id="audio-current", markup=False)
        self._notes = Static(id="audio-note", markup=False)
        self._status = Static(id="audio-status", markup=False)
        self._validation = Static(id="audio-validation", markup=False)
        self._apply = Button("Apply", variant="primary", classes="panel-action", disabled=True)
        self._reload = Button("Reload", classes="panel-action")

    def compose_page(self) -> ComposeResult:
        with Vertical(classes="split-page"):
            with Horizontal(id="audio-header"):
                yield self._title
                yield self._toggle_view
            with self._views:
                with Vertical(id="audio-routing"):
                    yield Label("↑/↓ Select · Enter Configure · Tab Controls · Ctrl+T Diagnostics · Esc Back")
                    with Horizontal(classes="split-browser"):
                        yield self._targets
                        with Vertical(classes="split-detail"):
                            with VerticalScroll(id="audio-settings"):
                                yield self._current
                                yield Label("Device", classes="panel-heading")
                                yield self._endpoint
                                with Horizontal(id="audio-fields"):
                                    with Vertical():
                                        yield Label("Left channel", classes="panel-heading")
                                        yield self._left
                                    with Vertical(id="audio-right-column"):
                                        yield Label("Right channel", classes="panel-heading")
                                        yield self._right
                                yield self._notes
                                yield self._validation
                            with Horizontal(id="audio-buttons"):
                                yield self._apply
                                yield self._reload
                    yield self._status
                yield self._diagnostics

    def on_mount(self) -> None:
        self._targets.focus()
        self._busy = "targets"
        self._status.update("Reading available audio routes…")
        self._update_controls()
        self._request({})

    def action_toggle_diagnostics(self) -> None:
        if self._views.current == "audio-diagnostics":
            self._diagnostics_pending = False
            self._views.current = "audio-routing"
            self._title.update(f"{_PICKER_TITLE} · {_route_label(*self._target)}" if self._target else _PICKER_TITLE)
            self._toggle_view.label = "Diagnostics"
            self._toggle_view.focus()
            self._update_controls()
            self._select_route()
        else:
            self._views.current = "audio-diagnostics"
            self._title.update(_PICKER_TITLE)
            self._toggle_view.label = "Back to Routes"
            self.call_after_refresh(self._focus_diagnostics)
            self.action_refresh_diagnostics()

    def _focus_diagnostics(self) -> None:
        if self._views.current == "audio-diagnostics":
            self._diagnostics.activate()

    def action_refresh_diagnostics(self) -> None:
        if self._views.current != "audio-diagnostics" or self._busy == "diagnostics":
            return
        self._diagnostics.set_reading()
        self._diagnostics_pending = self._busy is not None
        if not self._diagnostics_pending:
            self._busy = "diagnostics"
            self._request({"diagnostics": True})

    def _highlighted_route(self) -> tuple[str, str | int] | None:
        index = self._targets.highlighted
        return None if index is None else self._choices[index]

    def _select_route(self) -> None:
        target = self._highlighted_route()
        if self._views.current != "audio-routing" or target is None or target == self._target or self._busy is not None:
            return
        self._target = target
        self._ready = False
        self._selected_endpoint = None
        self._configured_route = None
        self._current.update("")
        self._notes.update("")
        self._endpoint.clear_options()
        self._load_channels(None)
        self._title.update(f"Audio Setup · {_route_label(*target)}")
        self.query_one("#audio-settings", VerticalScroll).scroll_home(animate=False)
        self._send()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "configure":
            return self._targets.has_focus
        if action == "refresh_diagnostics":
            return self._views.current == "audio-diagnostics"
        return super().check_action(action, parameters)

    def action_configure(self) -> None:
        if self._ready and self._busy is None:
            self._endpoint.focus()
        else:
            self._focus_target = self._highlighted_route()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list in (self._endpoint, self._left, self._right):
            self.action_move_field(1)

    def action_move_field(self, step: int) -> None:
        if self._target is None or self._views.current != "audio-routing":
            return
        fields = (self._targets, self._endpoint, self._left, self._right, self._apply, self._reload)
        focused = self.focused
        if focused is self._targets and step > 0:
            self.action_configure()
            return
        if focused in fields:
            start = fields.index(focused) + step
            for index in range(start, len(fields) if step > 0 else -1, step):
                if not fields[index].disabled:
                    fields[index].focus()
                    break

    def _send(self, settings: dict[str, object] | None = None) -> None:
        if self._busy is not None or self._target is None:
            return
        self._busy = "scan" if settings is None else "apply"
        direction, target = self._target
        self._status.update(f"Scanning audio {direction}s…" if settings is None else f"Applying {direction} route…")
        self._update_controls()
        self._request({"direction": direction, "target": target, **(settings or {})})

    async def receive_reply(self, reply: PanelReply) -> None:
        action, self._busy = self._busy, None
        if action == "diagnostics":
            self._diagnostics.receive_diagnostics(reply)
            if self._views.current == "audio-routing":
                self._update_controls()
                self._select_route()
            return
        self._receive_routing_reply(action, reply)
        if self._diagnostics_pending:
            self.action_refresh_diagnostics()

    def _receive_routing_reply(self, action: str | None, reply: PanelReply) -> None:
        prompt_focused = self.command_prompt.has_focus or self._views.current != "audio-routing"
        if action != "targets" and self._highlighted_route() != self._target:
            self._select_route()
            return
        response = reply.data
        if response is None:
            self._status.update(Text(reply.error, style="red"))
            self._update_controls()
            if action != "targets" and not prompt_focused and not self._targets.has_focus:
                self._reload.focus()
            return
        if action == "targets":
            choices = [(direction, target) for direction, target in response["targets"]]
            self._choices = choices
            self._targets.add_options(_route_label(*choice) for choice in choices)
            self._targets.highlighted = 0 if choices else None
            self._select_route()
            return
        if action == "scan":
            self._load_devices(response["devices"])
            self._status.update("Changes take effect only when you choose Apply.")
        else:
            assert self._target is not None
            self._status.update(Text(
                f"{self._target[0].capitalize()} route updated.", style=self.app.current_theme.success,
            ))
        self._ready = True
        self._configured_route = response["route"]
        self._load_route(self._configured_route)
        if action == "scan":
            if self._focus_target == self._target and not prompt_focused:
                self._endpoint.focus()
            self._focus_target = None
        elif not prompt_focused and not self._targets.has_focus:
            self._apply.focus()

    def _load_devices(self, devices: list[dict[str, Any]]) -> None:
        self._devices.clear()
        self._selectors = [""]
        options = [Text("Off · disconnect this route")]
        unavailable = []
        for device in devices:
            selector = device["selector"]
            channels = device["channels"]
            label = terminal_literal(f"{device['name']} · {device['hostapi_name']}")
            if selector is None or channels < 2:
                reason = "ambiguous name" if selector is None else "only one channel"
                unavailable.append(f"{label} ({reason})")
            else:
                self._devices[selector] = device
                self._selectors.append(selector)
                options.append(Text(f"{label} · {channels} channels"))
        self._endpoint.clear_options().add_options(options)
        assert self._target is not None
        notes = [] if self._devices else [f"No selectable stereo {self._target[0]}s found."]
        if unavailable:
            notes.append("Unavailable: " + "; ".join(unavailable))
        self._notes.update("\n".join(notes))

    def _load_route(self, route: dict[str, Any] | None) -> None:
        selector: str | None = ""
        pair = None
        if route is None:
            self._current.update("Configured: Off")
        else:
            left, right = pair = tuple(route["channels"])
            api = route.get("hostapi_name")
            selector = (next((key for key, device in self._devices.items()
                              if device["name"] == route["name"] and device["hostapi_name"] == api), None)
                        if api else route["name"] if route["name"] in self._devices else None)
            if selector is not None and max(pair) > self._devices[selector]["channels"]:
                selector = None
            label = route["name"] + (f" · {api}" if api else "")
            detail = f"Configured: {label} · L {left} / R {right}"
            self._current.update(terminal_literal(detail) + (" (unavailable)" if selector is None else ""))
        self._endpoint.highlighted = None if selector is None else self._selectors.index(selector)
        self._selected_endpoint = selector
        self._load_channels(selector, pair)

    def _load_channels(self, selector: str | None, pair: tuple[int, int] | None = None) -> None:
        self._left.clear_options()
        self._right.clear_options()
        if selector:
            options = [str(n) for n in range(1, self._devices[selector]["channels"] + 1)]
            self._left.add_options(options)
            self._right.add_options(options)
            left, right = pair or (1, 2)
            self._left.highlighted, self._right.highlighted = left - 1, right - 1
        self._update_controls()

    def _valid(self) -> bool:
        return self._selected_endpoint == "" or (
            self._selected_endpoint is not None
            and self._left.highlighted is not None
            and self._right.highlighted is not None
            and self._left.highlighted != self._right.highlighted
        )

    def _update_controls(self) -> None:
        editable = self._ready and self._busy is None
        self._endpoint.disabled = not editable
        self._left.disabled = self._right.disabled = not editable or not self._selected_endpoint
        self._apply.disabled = not editable or not self._valid()
        self._reload.disabled = self._target is None or self._busy is not None
        duplicate = editable and not self._left.disabled and self._left.highlighted == self._right.highlighted
        self._validation.update("Choose two distinct channels." if duplicate else "")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list not in (self._targets, self._endpoint, self._left, self._right):
            return
        if event.option_list is self._targets:
            if self._focus_target != self._highlighted_route():
                self._focus_target = None
            self._select_route()
            return
        if not self._ready or self._busy is not None:
            return
        index = self._endpoint.highlighted
        selected = self._selectors[index] if index is not None else None
        if selected != self._selected_endpoint:
            self._selected_endpoint = selected
            self._load_channels(selected)
            self._status.update("Changes take effect only when you choose Apply.")
        self._update_controls()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self._toggle_view:
            self.action_toggle_diagnostics()
        elif event.button is self._reload:
            self._send()
        elif event.button is self._apply and self._target == self._highlighted_route() and self._valid():
            selector = self._selected_endpoint or None
            channels = None
            if selector is not None:
                left, right = self._left.highlighted, self._right.highlighted
                assert left is not None and right is not None
                channels = [left + 1, right + 1]
            self._send({"selector": selector, "channels": channels})

    def action_cancel(self) -> None:
        if self._views.current == "audio-diagnostics":
            self.action_toggle_diagnostics()
            return
        if self._targets.has_focus or self._busy == "apply":
            self.return_to_prompt()
            return
        self._focus_target = None
        if self._ready and self._busy is None:
            self._load_route(self._configured_route)
            self._status.update("")
        self._targets.focus()
