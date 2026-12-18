"""Keyboard-driven Master and Cue output setup for the terminal dashboard."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Select, Static

from vcpi.presentation.terminal_text import terminal_literal


class AudioSetup(ModalScreen[None]):
    BINDINGS = [Binding("escape", "cancel", "Close", show=False)]
    DEFAULT_CSS = """
    AudioSetup { align: center middle; background: $background 65%; }
    AudioSetup #audio-form {
        width: 76;
        max-width: 100%;
        height: auto;
        max-height: 100%;
        background: $surface;
        border: round $primary;
        padding: 0 1;
    }
    AudioSetup #audio-current, AudioSetup #audio-note, AudioSetup #audio-status,
    AudioSetup #audio-validation { height: auto; }
    AudioSetup #audio-channels { height: auto; }
    AudioSetup #audio-channels Vertical { height: auto; width: 1fr; }
    AudioSetup #audio-buttons { height: auto; }
    AudioSetup #audio-buttons Button { margin-right: 1; }
    """

    def __init__(self, request: Callable[[dict[str, object] | None], bool]):
        super().__init__()
        self._request = request
        self._devices: dict[str, dict[str, Any]] = {}
        self._routes: dict[str, Any] | None = None
        self._editing: tuple[str, str | None] | None = None
        self._busy: str | None = None
        self._target = Select((("Master · speakers", "master"), ("Cue · headphones", "cue")),
                              value="master", allow_blank=False, id="audio-target", disabled=True)
        self._endpoint = Select([], prompt="Choose an output", id="audio-endpoint", disabled=True)
        self._left = Select([], prompt="Left channel", id="audio-left", disabled=True)
        self._right = Select([], prompt="Right channel", id="audio-right", disabled=True)
        self._current = Static(id="audio-current", markup=False)
        self._notes = Static(id="audio-note", markup=False)
        self._status = Static(id="audio-status", markup=False)
        self._validation = Static(id="audio-validation", markup=False)
        self._apply = Button("Apply", id="audio-apply", variant="primary", disabled=True)
        self._reload = Button("Reload", id="audio-reload")
        self._close = Button("Close", id="audio-close")

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="audio-form"):
            yield Label("Audio Setup", id="audio-title")
            yield Label("Output bus")
            yield self._target
            yield self._current
            yield Label("Device")
            yield self._endpoint
            with Horizontal(id="audio-channels"):
                with Vertical():
                    yield Label("Left channel")
                    yield self._left
                with Vertical():
                    yield Label("Right channel")
                    yield self._right
            yield self._notes
            yield self._validation
            yield self._status
            with Horizontal(id="audio-buttons"):
                yield self._apply
                yield self._reload
                yield self._close

    def on_mount(self) -> None:
        self._send(None)

    def _send(self, data: dict[str, object] | None) -> None:
        if self._busy is not None:
            return
        if not self._request(data):
            self._status.update("Daemon unavailable or busy. Try again when it is ready.")
            return
        self._busy = "scan" if data is None else "apply"
        self._status.update("Scanning audio outputs…" if data is None else "Applying output route…")
        self._update_controls()

    def receive(self, lines: list[str]) -> None:
        action, self._busy = self._busy, None
        try:
            response = json.loads("\n".join(lines))
        except ValueError:
            message = "\n".join(lines).strip()
            self._status.update(Text(terminal_literal(message) or "No response from the daemon.", style="red"))
            self._update_controls()
            (self._apply if action == "apply" else self._reload).focus()
            return
        self._routes = response["routes"]
        if action == "scan":
            self._load_devices(response["devices"])
            self._status.update("Changes take effect only when you choose Apply.")
        else:
            target = str(self._target.value).capitalize()
            self._status.update(Text(f"{target} output updated.", style="green"))
        self._load_target()
        if action == "scan":
            self._target.focus()
        else:
            self._apply.focus()

    def disconnected(self) -> None:
        self._busy = None
        self._routes = None
        self._current.update("")
        self._status.update(Text("Daemon disconnected. Reload the devices after it reconnects.", style="red"))
        self._update_controls()

    def _load_devices(self, devices: list[dict[str, Any]]) -> None:
        self._devices.clear()
        options: list[tuple[str | Text, str]] = [("Off · disconnect this output", "")]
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
                options.append((Text(f"{label} · {channels} channels"), selector))
        self._endpoint.set_options(options)
        notes = [] if self._devices else ["No selectable stereo outputs found."]
        if unavailable:
            notes.append("Unavailable: " + "; ".join(unavailable))
        self._notes.update("\n".join(notes))

    def _load_target(self) -> None:
        assert self._routes is not None
        target = self._target.value
        route = self._routes[target]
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
        if selector is None:
            self._endpoint.clear()
        else:
            self._endpoint.value = selector
        self._editing = target, selector
        self._load_channels(selector, pair)

    def _load_channels(self, selector: str | None, pair: tuple[int, int] | None = None) -> None:
        if selector:
            options = [(str(n), n) for n in range(1, self._devices[selector]["channels"] + 1)]
            self._left.set_options(options)
            self._right.set_options(options)
            self._left.value, self._right.value = pair or (1, 2)
        else:
            self._left.set_options([])
            self._right.set_options([])
        self._update_controls()

    def _valid(self) -> bool:
        return (not self._endpoint.is_blank() and (self._endpoint.value == "" or
                (not self._left.is_blank() and not self._right.is_blank()
                 and self._left.value != self._right.value)))

    def _update_controls(self) -> None:
        editable = self._routes is not None and self._busy is None
        self._target.disabled = self._endpoint.disabled = not editable
        self._left.disabled = self._right.disabled = not editable or self._endpoint.value not in self._devices
        self._apply.disabled = not editable or not self._valid()
        self._reload.disabled = self._busy is not None
        self._close.disabled = self._busy == "apply"
        duplicate = editable and not self._left.disabled and self._left.value == self._right.value
        self._validation.update("Choose two distinct channels." if duplicate else "")

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._busy is not None or self._editing is None or self._routes is None:
            return
        target, selector = self._editing
        if self._target.value != target:
            self._status.update("Changes take effect only when you choose Apply.")
            self._load_target()
            return
        selected = None if self._endpoint.is_blank() else self._endpoint.value
        if selected != selector:
            self._editing = target, selected
            self._load_channels(selected)
            self._status.update("Changes take effect only when you choose Apply.")
        self._update_controls()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self._close:
            self.action_cancel()
        elif event.button is self._reload:
            self._send(None)
        elif event.button is self._apply and self._valid():
            selector = self._endpoint.value or None
            self._send({"target": self._target.value, "selector": selector,
                        "channels": [self._left.value, self._right.value] if selector else None})

    def action_cancel(self) -> None:
        if self._busy != "apply":
            self.dismiss()
