"""Browse tracks and edit their plugin parameters."""

from typing import Any

from rich.text import Text

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.controls import ControlPanel


class ParameterPanel(ControlPanel):
    heading = "Track Parameters"
    target_field = "track"
    options_field = "tracks"

    def _target_options(self, source: list[Any]) -> dict[int | str, Any]:
        return {target: name for target, name in enumerate(source, 1)}

    def _option_prompt(self, target: int | str, option: str | None) -> Text:
        return Text(terminal_literal(f"{target:02} · {option if option is not None else 'Empty'}"))

    def _target_heading(self, target: int | str, option: str | None) -> str:
        return f"Track {target:02} Parameters · {terminal_literal(option if option is not None else 'Empty track')}"

    def _empty_controls(self, option: str | None) -> str:
        return "Load a source to edit its parameters." if option is None else "No editable parameters."
