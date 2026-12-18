"""Browse tracks and edit their parameters on the same screen."""

from __future__ import annotations

from collections.abc import Callable
from math import isfinite
from typing import Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import Screen
from textual.widgets import Button, Input, Label, OptionList, RadioButton, RadioSet, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.tui_panels import PanelReply


class _Slider(Static, can_focus=True):
    BINDINGS = [Binding("left", "adjust(-1)", show=False),
                Binding("right", "adjust(1)", show=False),
                Binding("enter", "exact_value", show=False)]

    def __init__(self, adjust: Callable[[int], None], entry: Input):
        super().__init__(classes="parameter-slider", markup=False)
        self._adjust = adjust
        self._entry = entry

    def action_adjust(self, direction: int) -> None:
        self._adjust(direction)

    def action_exact_value(self) -> None:
        self._entry.focus()


def _display(value: object, units: str = "") -> str:
    if value is None:
        return "—"
    if type(value) is bool:
        return "On" if value else "Off"
    text = f"{value:.8g}" if isinstance(value, float) else str(value)
    return terminal_literal(f"{text} {units}" if units else text)


class _ParameterRow(Vertical):
    class Apply(Message):
        def __init__(self, row: _ParameterRow, value: object):
            super().__init__()
            self.row = row
            self.value = value

    def __init__(self, slot: int, token: int, parameter: dict[str, Any]):
        super().__init__(classes="parameter-row")
        self.key = slot, parameter["name"]
        self.token = token
        self.parameter = parameter
        self._value = parameter["value"]
        self._label = Label(markup=False)
        self._apply = Button("Apply", classes="parameter-apply", variant="primary")
        self._entry = self._slider = self._choices = self._switch = None
        self._radios: list[RadioButton] = []
        self._on = False
        kind, choices = parameter["kind"], parameter["choices"]
        if kind == "bool":
            self._switch = Button(classes="parameter-switch")
        elif choices:
            self._radios = [RadioButton(Text(_display(choice)), value=choice == self._value) for choice in choices]
            self._choices = RadioSet(*self._radios, classes="parameter-choices")
        else:
            self._entry = Input(placeholder="Exact value", classes="parameter-entry")
            if parameter["bounds"]:
                self._slider = _Slider(self._adjust, self._entry)
        self._set_widgets(self._value)
        self._update_label()

    @property
    def first_control(self):
        return next(widget for widget in (self._slider, self._entry, self._choices, self._switch)
                    if widget is not None)

    def compose(self) -> ComposeResult:
        yield self._label
        controls = (self._switch, self._choices, self._slider, self._entry, self._apply)
        yield Horizontal(*(widget for widget in controls if widget is not None), classes="parameter-controls")

    def _update_label(self) -> None:
        name, label = self.parameter["name"], self.parameter["label"]
        caption = label if label == name else f"{label} · {name}"
        self._label.update(f"{terminal_literal(caption)}  ·  Current: {_display(self._value, self.parameter['units'])}")

    def _set_widgets(self, value: Any) -> None:
        if self._switch is not None:
            self._on = bool(value)
            self._switch.label = _display(self._on)
        elif self._choices is not None:
            if value in self.parameter["choices"]:
                self._radios[self.parameter["choices"].index(value)].value = True
        else:
            assert self._entry is not None
            self._entry.value = "" if value is None else str(value)
            self._update_slider()

    def _number(self) -> float | None:
        assert self._entry is not None
        try:
            value = float(self._entry.value)
        except ValueError:
            return None
        return value if isfinite(value) else None

    def _draft(self) -> object:
        if self._switch is not None:
            return self._on
        if self._choices is not None:
            index = self._choices.pressed_index
            if index < 0:
                raise ValueError("Select a listed value first.")
            return self.parameter["choices"][index]
        if self.parameter["kind"] in ("float", "int"):
            value = self._number()
            integer = self.parameter["kind"] == "int"
            if value is None or (integer and not value.is_integer()):
                raise ValueError("Enter a whole number." if integer else "Enter a finite number.")
            return int(value) if integer else value
        assert self._entry is not None
        return self._entry.value

    def sync_value(self, value: object, *, reset: bool) -> None:
        try:
            unchanged = self._draft() == self._value
        except ValueError:
            unchanged = False
        if reset or unchanged and value != self._value:
            self._set_widgets(value)
        self._value = value
        self._update_label()

    def _update_slider(self) -> None:
        if self._slider is None:
            return
        low, high = self.parameter["bounds"]
        value = self._number()
        position = 0 if value is None else min(1, max(0, (value - low) / (high - low)))
        width = 13
        offset = round((width - 1) * position)
        self._slider.update(Text.assemble(
            f"{low:g} ", ("━" * offset + "●", "cyan"), "─" * (width - 1 - offset), f" {high:g}",
        ))

    def _adjust(self, direction: int) -> None:
        assert self._entry is not None
        low, high = self.parameter["bounds"]
        value = self._number()
        step = 1 if self.parameter["kind"] == "int" else (high - low) / 100
        adjusted = max(low, min(high, (low if value is None else value) + step * direction))
        self._entry.value = f"{adjusted:.12g}"

    def on_input_changed(self, event: Input.Changed) -> None:
        self._update_slider()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._apply.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self._switch:
            self._set_widgets(not self._on)
        elif event.button is self._apply:
            try:
                value = self._draft()
            except ValueError as exc:
                self.app.notify(str(exc), severity="warning")
            else:
                self.post_message(self.Apply(self, value))


def _same_layout(old, new) -> bool:
    """Keep the live widgets if only parameter values changed."""
    if len(old) != len(new):
        return False
    for before, after in zip(old, new):
        if any(before[key] != after[key] for key in ("fx", "label", "token")):
            return False
        left, right = before["parameters"], after["parameters"]
        if len(left) != len(right):
            return False
        if any(p[key] != q[key] for p, q in zip(left, right) for key in p if key != "value"):
            return False
    return True


class ParameterPanel(Screen[None]):
    BINDINGS = [Binding("escape", "close", "Close", show=False),
                Binding("r", "reload", "Reload", show=False)]
    DEFAULT_CSS = """
    ParameterPanel #parameter-title { color: $accent; text-style: bold; }
    ParameterPanel #parameter-screen { height: 1fr; padding: 1 2; }
    ParameterPanel #parameter-browser { height: 1fr; }
    ParameterPanel #parameter-tracks { width: 24; height: 1fr; }
    ParameterPanel #parameter-controls { width: 1fr; height: 1fr; padding: 0 1; }
    ParameterPanel .parameter-group { color: $accent; text-style: bold; }
    ParameterPanel .parameter-row, ParameterPanel .parameter-controls { height: auto; }
    ParameterPanel .parameter-row { margin-bottom: 1; }
    ParameterPanel .parameter-slider { width: 1fr; min-width: 13; height: 3; border: tall $border-blurred; }
    ParameterPanel .parameter-slider:focus { border: tall $border; }
    ParameterPanel .parameter-entry { width: 13; }
    ParameterPanel .parameter-choices { width: 1fr; height: auto; max-height: 12; }
    ParameterPanel .parameter-apply, ParameterPanel .parameter-switch { min-width: 8; }
    ParameterPanel .parameter-apply { margin-left: 1; }
    ParameterPanel #parameter-status { height: auto; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._state: dict[str, Any] | None = None
        self._busy: str | None = None
        self._applying: _ParameterRow | None = None
        self._rows: dict[tuple[int, str], _ParameterRow] = {}
        self._title = Label("Track Parameters", id="parameter-title", markup=False)
        self._tracks = OptionList(id="parameter-tracks")
        self._controls = VerticalScroll(id="parameter-controls")
        self._controls.can_focus = False
        self._status = Static(id="parameter-status", markup=False)

    def compose(self) -> ComposeResult:
        with Vertical(id="parameter-screen"):
            yield self._title
            yield Label("↑/↓ Tracks · Tab Controls · R Reload · Esc Close")
            yield Horizontal(self._tracks, self._controls, id="parameter-browser")
            yield self._status

    def on_mount(self) -> None:
        self._tracks.focus()
        self._read(None)

    def _selected(self) -> int | None:
        row = self._tracks.highlighted
        return None if row is None else row + 1

    def _read(self, track: int | None) -> None:
        self._busy = "read"
        self._controls.disabled = True
        self._status.update("Reading track parameters…")
        self._request({} if track is None else {"track": track})

    def action_reload(self) -> None:
        if self._busy is None and self._tracks.has_focus:
            self._read(self._selected())

    def action_close(self) -> None:
        if self._busy != "apply":
            self.app.exit()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if self._busy is None and self._state is not None and self._selected() != self._state["track"]:
            self._read(self._selected())

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self._busy is None and self._rows and not self._controls.disabled:
            next(iter(self._rows.values())).first_control.focus()

    async def on_panel_reply(self, reply: PanelReply) -> None:
        action = self._busy
        state = reply.data
        if state is None:
            self._busy = None
            if self._state is not None and self._selected() != self._state["track"] and action == "apply":
                self._read(self._selected())
                return
            self._applying = None
            self._status.update(Text(reply.error, style="red"))
            return
        previous = self._state
        wanted = self._selected() or state["track"]
        if previous is None or previous["tracks"] != state["tracks"]:
            self._tracks.clear_options().add_options(
                Text(terminal_literal(f"{number:02} · {name if name is not None else 'Empty'}"))
                for number, name in enumerate(state["tracks"], 1)
            )
            self._tracks.highlighted = wanted - 1
        self._state = state
        if wanted != state["track"]:
            self._applying = None
            self._read(wanted)
            return
        name = state["tracks"][state["track"] - 1]
        description = name if name is not None else "Empty track"
        self._title.update(f"Track {state['track']:02} Parameters · {terminal_literal(description)}")
        groups = state["groups"]
        if (action == "apply" and previous is not None and previous["generation"] == state["generation"]
                and _same_layout(previous["groups"], groups)):
            for group in groups:
                for parameter in group["parameters"]:
                    row = self._rows[group["fx"], parameter["name"]]
                    row.sync_value(parameter["value"], reset=row is self._applying)
        else:
            await self._replace_controls(groups, name is None)
        self._applying = None
        self._busy = None
        if self._selected() != state["track"]:
            self._read(self._selected())
            return
        self._controls.disabled = False
        self._status.update(Text(state.get("message", ""), style="green" if action == "apply" else ""))

    async def _replace_controls(self, groups, empty: bool) -> None:
        await self._controls.remove_children()
        self._rows.clear()
        widgets = []
        for group in groups:
            if not group["parameters"]:
                continue
            widgets.append(Label(terminal_literal(group["label"]), classes="parameter-group", markup=False))
            for parameter in group["parameters"]:
                row = _ParameterRow(group["fx"], group["token"], parameter)
                self._rows[row.key] = row
                widgets.append(row)
        if not widgets:
            widgets.append(Static("Load a source to edit its parameters." if empty else "No editable parameters."))
        await self._controls.mount(*widgets)
        self._controls.scroll_home(animate=False)

    @on(_ParameterRow.Apply)
    def _apply_parameter(self, event: _ParameterRow.Apply) -> None:
        state = self._state
        if self._busy is not None or state is None or state["track"] != self._selected() or self._controls.disabled:
            return
        self._busy = "apply"
        self._applying = event.row
        slot, name = event.row.key
        self._status.update("Applying parameter…")
        self._request({"track": state["track"], "fx": slot, "generation": state["generation"],
                       "token": event.row.token, "name": name, "value": event.value})
