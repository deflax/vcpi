"""Live channel meters and track, master, and cue mixer controls."""

from bisect import bisect_right
from typing import Any, NamedTuple

from rich.text import Text

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui.controls import ControlPanel

# Six cells in 10 dB steps from -60 dBFS. Clip indication is separate.
_METER_THRESHOLDS = tuple(10 ** (db / 20) for db in range(-60, 0, 10))


class _Strip(NamedTuple):
    name: str | None
    bars: int
    clipping: bool
    flags: str
    cue_closed: bool



class MixerPanel(ControlPanel):
    heading = "Mixer"
    target_field = "target"
    options_field = "strips"
    refresh_interval = 0.25
    DEFAULT_CSS = """
    MixerPanel #parameter-tracks { width: 32; }
    """

    def _target_options(self, source: list[Any]) -> dict[int | str, Any]:
        options = {}
        for strip in source:
            target, peak = strip["target"], strip["peak"]
            if target == "cue":
                flags = "On" if strip["armed"] else "Off" if strip["ready"] else "--"
            else:
                flags = f"{'M' if strip.get('muted') else '·'}{'S' if strip.get('solo') else '·'}"
            options[target] = _Strip(strip["name"], bisect_right(_METER_THRESHOLDS, peak), peak >= 1, flags,
                                     target == "cue" and not strip["ready"])
        return options

    def _option_prompt(self, target: int | str, option: _Strip) -> Text:
        name, bars, clipping, flags, _ = option
        number = f"{target:02}" if isinstance(target, int) else "  "
        return Text.assemble(
            f"{number} ", ("█" * bars, self.app.current_theme.error if clipping else self.app.current_theme.success),
            ("·" * (6 - bars) + " ", "dim"), (flags + " ", "bold"),
            terminal_literal(name if name is not None else "Empty"),
            no_wrap=True, overflow="ellipsis",
        )

    def _target_heading(self, target: int | str, option: _Strip) -> str:
        name = terminal_literal(option.name if option.name is not None else "Empty track")
        channel = f"Track {target:02} · {name}" if isinstance(target, int) else name
        return f"Mixer · {channel}"

    def _empty_controls(self, option: _Strip) -> str:
        if option.cue_closed:
            return "Open a cue output in Audio Setup (F2) before adjusting Cue."
        return "Load a source to mix this track."
