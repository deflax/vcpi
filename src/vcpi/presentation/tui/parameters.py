"""Browse tracks and edit their parameters on the same screen."""

from __future__ import annotations

from collections.abc import Callable
from math import isfinite
from typing import Any

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Button, Input, Label, OptionList, Static, Switch
from textual.widgets.input import Selection

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.panels import PanelReply


class _Slider(Widget, can_focus=True):
    BINDINGS = [Binding("left", "adjust(-1)", show=False),
                Binding("right", "adjust(1)", show=False)]

    def __init__(self, adjust: Callable[[int], None], seek: Callable[[float], None]):
        super().__init__(classes="parameter-slider")
        self._adjust = adjust
        self._seek = seek
        self._position = 0.0
        self._pointer_offset: int | None = None

    @property
    def span(self) -> int:
        return max(1, self.content_size.width - 1)

    def set_position(self, position: float) -> None:
        if self._position != position:
            self._position = position
            self.refresh()

    def render(self) -> Text:
        offset = round(self.span * self._position)
        return Text.assemble(("━" * offset + "●", "bold"), ("─" * (self.span - offset), "dim"))

    def action_adjust(self, direction: int) -> None:
        self._adjust(direction)

    def _seek_pointer(self, event: events.MouseEvent) -> None:
        span = self.span
        offset = max(0, min(span, event.screen_x - self.content_region.x))
        if offset != self._pointer_offset:
            self._pointer_offset = offset
            self._seek(offset / span)
        event.stop()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self._pointer_offset = None
            self.focus()
            self.capture_mouse()
            self._seek_pointer(event)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self.app.mouse_captured is self:
            self._seek_pointer(event)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if event.button == 1 and self.app.mouse_captured is self:
            self._seek_pointer(event)
            self.release_mouse()


def _display(value: object, units: str = "") -> str:
    if value is None:
        return "—"
    if type(value) is bool:
        return "On" if value else "Off"
    text = f"{value:.8g}" if isinstance(value, float) else str(value)
    return terminal_literal(f"{text} {units}" if units else text)


class _ChoiceStrip(HorizontalScroll):
    BINDINGS = [
        Binding("left", "choose(-1)", show=False),
        Binding("right", "choose(1)", show=False),
    ]

    def __init__(self, choices: list[Any], apply: Callable[[], None]):
        self._apply = apply
        self._buttons = [Button(Text(_display(choice)), classes="parameter-choice") for choice in choices]
        self.index: int | None = None
        super().__init__(*self._buttons, classes="parameter-choices")

    @property
    def first_control(self) -> Button:
        return self._buttons[0 if self.index is None else self.index]

    def select(self, index: int | None) -> None:
        if self.index is not None:
            self._buttons[self.index].remove_class("-selected")
        self.index = index
        if index is not None:
            self._buttons[index].add_class("-selected")

    def action_choose(self, direction: int) -> None:
        focused = self.app.focused
        current = self._buttons.index(focused) if focused in self._buttons else self.index
        index = 0 if current is None else max(0, min(len(self._buttons) - 1, current + direction))
        changed = index != self.index
        self.select(index)
        self._buttons[index].focus()
        if changed:
            self._apply()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        index = self._buttons.index(event.button)
        if index != self.index:
            self.select(index)
            self._apply()


class _ExactValueInput(Input):
    BINDINGS = [Binding("ctrl+a", "select_all", show=False)]
    _shown_value = ""

    @property
    def has_draft(self) -> bool:
        return self.value != self._shown_value

    def mark_synced(self) -> None:
        self._shown_value = self.value

    def action_select_all(self) -> None:
        self.selection = Selection(0, len(self.value))

    def on_click(self, event: events.Click) -> None:
        if event.button == 1 and self.selection.is_empty:
            self.action_select_all()

    def show_value(self, value: str) -> None:
        if self.value != value:
            self.value = value
            if self.has_focus:
                self.action_select_all()
        self.mark_synced()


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
        self._requested = parameter.get("requested")
        self._label = Label(markup=False)
        self._entry = self._slider = self._choices = self._switch = self._set = None
        self._switch_label: Label | None = None
        kind, choices = parameter["kind"], parameter["choices"]
        if kind == "bool":
            self._switch = Switch(bool(self._value), animate=False, classes="parameter-switch")
            self._switch_label = Label(_display(self._switch.value), classes="parameter-switch-label", markup=False)
        elif choices:
            self._choices = _ChoiceStrip(choices, self._submit)
        else:
            self._entry = _ExactValueInput(placeholder="Exact value", classes="parameter-entry")
            self._set = Button("Set", classes="parameter-set", variant="primary", tooltip="Write the exact value")
            if parameter["bounds"]:
                self._slider = _Slider(self._adjust, self._seek)
        self.revert()
        self._update_label()

    @property
    def control_value(self) -> object:
        return self._value if self._requested is None else self._requested

    def revert(self) -> None:
        self._set_widgets(self.control_value)

    @property
    def first_control(self):
        if self._choices is not None:
            return self._choices.first_control
        return next(widget for widget in (self._slider, self._entry, self._switch)
                    if widget is not None)

    def compose(self) -> ComposeResult:
        yield self._label
        if self._slider is not None:
            yield self._slider
        controls = (self._switch, self._switch_label, self._choices, self._entry, self._set)
        yield Horizontal(*(widget for widget in controls if widget is not None), classes="parameter-controls")

    def _update_label(self) -> None:
        name, label = self.parameter["name"], self.parameter["label"]
        caption = label if label == name else f"{label} · {name}"
        current = _display(self._value, self.parameter["units"])
        if self._slider is not None:
            low, high = self.parameter["bounds"]
            current += f"  [{low:g}…{high:g}]"
        if self._requested is not None:
            current += f"  ·  Pending: {_display(self._requested, self.parameter['units'])}"
        self._label.update(f"{terminal_literal(caption)}  ·  Current: {current}")

    def _set_widgets(self, value: Any) -> None:
        if self._switch is not None:
            with self._switch.prevent(Switch.Changed):
                self._switch.value = bool(value)
            assert self._switch_label is not None
            self._switch_label.update(_display(self._switch.value))
        elif self._choices is not None:
            choices = self.parameter["choices"]
            self._choices.select(choices.index(value) if value in choices else None)
        else:
            assert self._entry is not None
            self._entry.show_value(self._entry_text(value))
            self._update_slider()

    @staticmethod
    def _entry_text(value: object) -> str:
        return "" if value is None else str(value)

    def _number(self) -> float | None:
        assert self._entry is not None
        try:
            value = float(self._entry.value)
        except ValueError:
            return None
        return value if isfinite(value) else None

    def _draft(self) -> object:
        if self._switch is not None:
            return self._switch.value
        if self._choices is not None:
            index = self._choices.index
            if index is None:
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

    def matches_draft(self, value: object) -> bool:
        try:
            return self._draft() == value
        except ValueError:
            return value is None and (self._entry is None or not self._entry.value)

    def sync_value(self, value: object, *, requested: object, reset: bool, preserve: bool) -> None:
        changed = value != self._value or requested != self._requested
        if not reset and not changed:
            return
        if self._entry is not None:
            replace_draft = not preserve and (reset or self._can_follow_live())
        else:
            replace_draft = not preserve and (reset or self.matches_draft(self.control_value))
        self._value = value
        self._requested = requested
        if replace_draft:
            if self._entry is not None and self._slider is not None and self.app.mouse_captured is self._slider:
                # The write was acknowledged, but don't move the thumb under the pointer.
                self._entry.mark_synced()
            else:
                self.revert()
        if changed:
            self._update_label()

    def _can_follow_live(self) -> bool:
        return self._entry is not None and not self._entry.has_draft and not self.has_focus_within

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if self._entry is not None:
            self.call_later(self._follow_live)

    def _follow_live(self) -> None:
        if self._can_follow_live():
            self.revert()

    def _update_slider(self) -> None:
        if self._slider is None:
            return
        low, high = self.parameter["bounds"]
        value = self._number()
        position = 0 if value is None else min(1, max(0, (value - low) / (high - low)))
        self._slider.set_position(position)

    def _adjust(self, direction: int) -> None:
        assert self._slider is not None
        low, high = self.parameter["bounds"]
        value = self._number()
        step = 1 if self.parameter["kind"] == "int" else (high - low) / self._slider.span
        self._submit_number((low if value is None else value) + step * direction)

    def _seek(self, position: float) -> None:
        low, high = self.parameter["bounds"]
        self._submit_number(low + position * (high - low))

    def _submit_number(self, value: float) -> None:
        assert self._entry is not None
        low, high = self.parameter["bounds"]
        if self.parameter["kind"] == "int":
            value = round(value)
        self._entry.value = f"{max(low, min(high, value)):.12g}"
        self._submit()

    def on_input_changed(self, event: Input.Changed) -> None:
        self._update_slider()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._submit()

    def on_switch_changed(self, event: Switch.Changed) -> None:
        assert self._switch_label is not None
        self._switch_label.update(_display(event.value))
        self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button is self._set:
            self._submit()

    def _submit(self) -> None:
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
        if any(p[key] != q[key] for p, q in zip(left, right) for key in p if key not in ("value", "requested")):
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
    ParameterPanel .parameter-slider { width: 1fr; height: 1; margin-right: 1; color: $success; }
    ParameterPanel .parameter-slider:focus { background: $boost; }
    ParameterPanel .parameter-entry { width: 13; padding: 0 1; }
    ParameterPanel .parameter-entry, ParameterPanel .parameter-entry:focus,
    ParameterPanel .parameter-switch, ParameterPanel .parameter-switch:focus {
        height: 1;
        border: none;
    }
    ParameterPanel .parameter-switch { padding: 0 1; }
    ParameterPanel .parameter-switch:focus { background: $boost; }
    ParameterPanel .parameter-switch .switch--slider {
        color: #A7B8CF;
        background: #506176;
    }
    ParameterPanel .parameter-switch.-on .switch--slider { color: $success; }
    ParameterPanel .parameter-switch-label { margin-left: 1; }
    ParameterPanel .parameter-choices { width: 1fr; height: auto; scrollbar-size-horizontal: 1; }
    ParameterPanel .parameter-choice, ParameterPanel .parameter-set {
        height: 1;
        border-top: none !important;
        border-bottom: none !important;
    }
    ParameterPanel .parameter-choice {
        min-width: 0;
        padding: 0 1;
        margin-right: 1;
        background: #506176;
        color: $text;
    }
    ParameterPanel .parameter-choice:hover { background: #5D7189; }
    ParameterPanel .parameter-choice.-selected { background: $primary; color: $text; text-style: bold; }
    ParameterPanel .parameter-set {
        min-width: 7;
        margin-left: 1;
    }
    ParameterPanel .parameter-choice:focus, ParameterPanel .parameter-set:focus { text-style: bold reverse; }
    ParameterPanel #parameter-status { height: auto; }
    """

    def __init__(self, request: Callable[[dict[str, object]], None]):
        super().__init__()
        self._request = request
        self._state: dict[str, Any] | None = None
        self._busy: str | None = None
        self._applying: tuple[_ParameterRow, dict[str, object]] | None = None
        self._queued_edits: dict[_ParameterRow, dict[str, object]] = {}
        self._reload_pending = False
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
        self.set_interval(0.5, self._refresh)

    def _selected(self) -> int | None:
        row = self._tracks.highlighted
        return None if row is None else row + 1

    def _read(self, track: int | None) -> None:
        self._busy = "read"
        self._controls.disabled = True
        self._status.update("Reading track parameters…")
        self._request({} if track is None else {"track": track})

    def _refresh(self) -> None:
        if self._busy is None and self._state is not None and (track := self._selected()) is not None:
            self._busy = "refresh"
            self._request({"track": track})

    def action_reload(self) -> None:
        if self._tracks.has_focus:
            if self._busy is None:
                self._read(self._selected())
            elif self._busy != "read":
                self._reload_pending = True

    def action_close(self) -> None:
        if self._busy != "apply" and not self._queued_edits:
            self.app.exit()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if self._busy is None and self._state is not None and self._selected() != self._state["track"]:
            self._read(self._selected())

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self._busy is None and self._rows and not self._controls.disabled:
            next(iter(self._rows.values())).first_control.focus()

    async def on_panel_reply(self, reply: PanelReply) -> None:
        action = self._busy
        if action != "refresh" or not self._queued_edits:
            await self._show_reply(reply, action)
        self._applying = None
        self._busy = None
        if self._queued_edits:
            row = next(iter(self._queued_edits))
            self._send_edit(row, self._queued_edits.pop(row))
        elif self._reload_pending or (
            self._state is not None and self._selected() != self._state["track"]
            and (action != "read" or reply.data is not None)
        ):
            self._reload_pending = False
            self._read(self._selected())

    def _show_applied_value(self, row: _ParameterRow) -> bool:
        return (self._applying is not None and row is self._applying[0] and row not in self._queued_edits
                and row.matches_draft(self._applying[1]["value"]))

    async def _show_reply(self, reply: PanelReply, action: str | None) -> None:
        state = reply.data
        if state is None:
            if self._applying is not None:
                row, _ = self._applying
                if self._show_applied_value(row):
                    row.revert()
            self._status.update(Text(reply.error, style="red"))
            return
        previous = self._state
        wanted = self._selected() or state["track"]
        if (action == "refresh" and previous == state and wanted == state["track"]
                and not self._controls.disabled):
            return
        if previous is None or previous["tracks"] != state["tracks"]:
            self._tracks.clear_options().add_options(
                Text(terminal_literal(f"{number:02} · {name if name is not None else 'Empty'}"))
                for number, name in enumerate(state["tracks"], 1)
            )
            self._tracks.highlighted = wanted - 1
        self._state = state
        if wanted != state["track"]:
            self._controls.disabled = True
            return
        name = state["tracks"][state["track"] - 1]
        if previous is None or previous["track"] != state["track"] or previous["tracks"] != state["tracks"]:
            description = name if name is not None else "Empty track"
            self._title.update(f"Track {state['track']:02} Parameters · {terminal_literal(description)}")
        groups = state["groups"]
        if (action in ("apply", "refresh") and previous is not None and previous["track"] == state["track"]
                and previous["generation"] == state["generation"] and _same_layout(previous["groups"], groups)):
            for group in groups:
                for parameter in group["parameters"]:
                    row = self._rows[group["fx"], parameter["name"]]
                    row.sync_value(parameter["value"], requested=parameter.get("requested"),
                                   reset=self._show_applied_value(row),
                                   preserve=row in self._queued_edits)
        else:
            await self._replace_controls(groups, name is None)
        if self._selected() != state["track"]:
            self._controls.disabled = True
            return
        self._controls.disabled = False
        if action != "refresh":
            style = self.app.current_theme.success if action == "apply" else None
            self._status.update(Text(state.get("message", ""), style=style))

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
        if (state is None or state["track"] != self._selected() or self._controls.disabled
                or self._rows.get(event.row.key) is not event.row or self._busy == "read"):
            return
        pending = self._queued_edits.get(event.row)
        if pending is None and self._applying is not None and self._applying[0] is event.row:
            pending = self._applying[1]
        if event.value == (event.row.control_value if pending is None else pending["value"]):
            return
        slot, name = event.row.key
        request = {"track": state["track"], "fx": slot, "generation": state["generation"],
                   "token": event.row.token, "name": name, "value": event.value}
        if self._busy is not None:
            self._queued_edits[event.row] = request
            if self._busy == "refresh" and pending is None:
                self._status.update("Applying parameter…")
        else:
            self._send_edit(event.row, request)

    def _send_edit(self, row: _ParameterRow, request: dict[str, object]) -> None:
        self._busy = "apply"
        self._applying = row, request
        self._status.update("Applying parameter…")
        self._request(request)
