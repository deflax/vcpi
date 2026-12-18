"""Keyboard-driven audio routing panels for the terminal shell."""

from __future__ import annotations

import asyncio
import json
import signal
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Label, OptionList, Static

from vcpi.presentation.terminal_text import terminal_literal


_PICKER_TITLE = "Audio Setup · Choose a route"
_BUS_LABELS = {"master": "Master · speakers", "cue": "Cue · headphones"}


def _route_label(direction: str, target: str | int) -> str:
    if isinstance(target, str):
        return _BUS_LABELS[target]
    return f"Track {target:02} · {'audio input' if direction == 'input' else 'direct output'}"


class AudioSetup(Screen[None]):
    BINDINGS = [
        Binding("escape", "cancel", "Back", show=False),
        Binding("left", "move_field(-1)", show=False),
        Binding("right", "move_field(1)", show=False),
    ]
    DEFAULT_CSS = """
    AudioSetup #audio-form {
        width: 1fr;
        height: 1fr;
        padding: 1 2;
    }
    AudioSetup #audio-title { text-style: bold; color: $accent; }
    AudioSetup #audio-picker, AudioSetup #audio-hardware { height: auto; }
    AudioSetup #audio-targets { height: auto; max-height: 60vh; }
    AudioSetup #audio-current, AudioSetup #audio-note, AudioSetup #audio-status,
    AudioSetup #audio-validation { height: auto; }
    AudioSetup #audio-fields { height: auto; }
    AudioSetup #audio-fields Vertical { height: auto; width: 15; }
    AudioSetup #audio-fields #audio-device-column { width: 1fr; }
    AudioSetup #audio-fields OptionList { height: auto; max-height: 40vh; }
    AudioSetup #audio-buttons { height: auto; }
    AudioSetup #audio-buttons Button { margin-right: 1; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._devices: dict[str, dict[str, Any]] = {}
        self._selectors: list[str] = []
        self._target: tuple[str, str | int] | None = None
        self._choices: list[tuple[str, str | int]] = []
        self._ready = False
        self._selected_endpoint: str | None = None
        self._busy: str | None = None
        self._targets = OptionList(id="audio-targets")
        self._title = Label(_PICKER_TITLE, id="audio-title")
        self._endpoint = OptionList(id="audio-endpoint", disabled=True)
        self._left = OptionList(id="audio-left", disabled=True)
        self._right = OptionList(id="audio-right", disabled=True)
        self._current = Static(id="audio-current", markup=False)
        self._notes = Static(id="audio-note", markup=False)
        self._status = Static(id="audio-status", markup=False)
        self._validation = Static(id="audio-validation", markup=False)
        self._apply = Button("Apply", id="audio-apply", variant="primary", disabled=True)
        self._reload = Button("Reload", id="audio-reload")
        self._close = Button("Close", id="audio-close")

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="audio-form"):
            yield self._title
            with Vertical(id="audio-picker"):
                yield Label("↑/↓ Select · Enter Configure")
                yield self._targets
            with Vertical(id="audio-hardware"):
                yield self._current
                yield Label("↑/↓ Choose · ←/→ Move · Enter Next or Apply")
                with Horizontal(id="audio-fields"):
                    with Vertical(id="audio-device-column"):
                        yield Label("Device")
                        yield self._endpoint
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
        self._show_step()
        self._refresh_targets()

    def _refresh_targets(self) -> None:
        self._busy = "targets"
        self._targets.display = False
        self._status.update("Reading available audio routes…")
        self._request({})

    def _show_step(self) -> None:
        editing = self._target is not None
        self.query_one("#audio-picker", Vertical).display = not editing
        self.query_one("#audio-hardware", Vertical).display = editing
        self._apply.display = self._reload.display = editing
        self._close.label = "Back" if editing else "Close"

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list is not self._targets:
            self.action_move_field(1)
            return
        if self._busy is not None:
            return
        self._target = self._choices[event.option_index]
        self._ready = False
        self._current.update("")
        self._notes.update("")
        self._endpoint.clear_options()
        self._load_channels(None)
        self._title.update(f"Audio Setup · {_route_label(*self._target)}")
        self._show_step()
        self._close.focus()
        self._send()

    def action_move_field(self, step: int) -> None:
        if self._target is None:
            return
        fields = (self._endpoint, self._left, self._right, self._apply, self._reload, self._close)
        focused = self.focused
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

    def receive(self, lines: list[str]) -> None:
        action, self._busy = self._busy, None
        if self._target is None and action != "targets":
            # The user went back while discovery was in flight.
            self._refresh_targets()
            return
        try:
            response = json.loads("\n".join(lines))
        except ValueError:
            message = "\n".join(lines).strip()
            self._status.update(Text(terminal_literal(message) or "No response from the daemon.", style="red"))
            self._update_controls()
            if action == "targets":
                self._choices.clear()
                self._targets.clear_options()
                self._close.focus()
            else:
                (self._apply if action == "apply" else self._reload).focus()
            return
        if action == "targets":
            choices = [(direction, target) for direction, target in response["targets"]]
            if choices != self._choices:
                highlighted = self._targets.highlighted
                previous = self._choices[highlighted] if highlighted is not None else None
                self._choices = choices
                self._targets.clear_options().add_options(_route_label(*choice) for choice in choices)
                self._targets.highlighted = choices.index(previous) if previous in choices else 0
            self._targets.display = True
            self._status.update("")
            self._targets.focus()
            return
        if action == "scan":
            self._load_devices(response["devices"])
            self._status.update("Changes take effect only when you choose Apply.")
        else:
            assert self._target is not None
            self._status.update(Text(f"{self._target[0].capitalize()} route updated.", style="green"))
        self._ready = True
        self._load_route(response["route"])
        if action == "scan":
            self._endpoint.focus()
        else:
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
        self._reload.disabled = self._busy is not None
        self._close.disabled = self._busy == "apply"
        duplicate = editable and not self._left.disabled and self._left.highlighted == self._right.highlighted
        self._validation.update("Choose two distinct channels." if duplicate else "")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if not self._ready or self._busy is not None or event.option_list is self._targets:
            return
        index = self._endpoint.highlighted
        selected = self._selectors[index] if index is not None else None
        if selected != self._selected_endpoint:
            self._selected_endpoint = selected
            self._load_channels(selected)
            self._status.update("Changes take effect only when you choose Apply.")
        self._update_controls()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self._close:
            self.action_cancel()
        elif event.button is self._reload:
            self._send()
        elif event.button is self._apply and self._valid():
            selector = self._selected_endpoint or None
            channels = None
            if selector is not None:
                left, right = self._left.highlighted, self._right.highlighted
                assert left is not None and right is not None
                channels = [left + 1, right + 1]
            self._send({"selector": selector, "channels": channels})

    def action_cancel(self) -> None:
        if self._busy == "apply":
            return
        if self._target is None:
            self.app.exit()
            return
        self._target = None
        self._ready = False
        self._title.update(_PICKER_TITLE)
        self._show_step()
        if self._busy is None:
            self._refresh_targets()
        else:
            self._targets.display = False
            self._close.focus()


class _AudioSetupApp(App[None]):
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, request: Callable[[dict[str, object]], list[str]]):
        super().__init__()
        self._request = request
        self._panel = AudioSetup(self._send)
        self.pending: asyncio.Task[None] | None = None
        self.connection_error: OSError | None = None

    def get_default_screen(self) -> Screen:
        return self._panel

    def _send(self, data: dict[str, object]) -> None:
        self.pending = asyncio.create_task(self._exchange(data))

    async def _exchange(self, data: dict[str, object]) -> None:
        try:
            lines = await asyncio.to_thread(self._request, data)
        except OSError as exc:
            self.connection_error = exc
            self.exit()
        else:
            if self.is_running:
                self._panel.receive(lines)


async def run_audio_setup(request: Callable[[dict[str, object]], list[str]]) -> None:
    """Run the full-screen panel while prompt-toolkit has released the terminal."""
    app = _AudioSetupApp(request)
    loop = asyncio.get_running_loop()
    task_factory = loop.get_task_factory()
    handlers = {sig: signal.getsignal(sig) for sig in (
        signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT, signal.SIGTTIN, signal.SIGTTOU,
    )}
    try:
        await app.run_async()
    finally:
        # Textual installs its own terminal handlers and task factory.
        loop.set_task_factory(task_factory)
        for sig, handler in handlers.items():
            if handler is not None:
                signal.signal(sig, handler)
        # The panel borrows the REPL stream. Finish reading before the shell resumes.
        if app.pending is not None:
            await app.pending
    if app.connection_error is not None:
        raise app.connection_error
