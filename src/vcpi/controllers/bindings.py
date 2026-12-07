"""Cached controller expectations, not hardware-map verification."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Literal

from vcpi.deck_bank import DECK_LOOP_SIZES
from vcpi.models import MIXER_EQ_MAX_DB, MIXER_EQ_MIN_DB


def deck_loop_bars_from_cc(value: int) -> float:
    return DECK_LOOP_SIZES[value * len(DECK_LOOP_SIZES) // 128]


def mixer_eq_from_cc(value: int) -> float:
    """Map a 7-bit pot to the mixer range, with both middle codes at unity."""
    return (MIXER_EQ_MIN_DB * (63 - value) / 63 if value < 63
            else MIXER_EQ_MAX_DB * max(0, value - 64) / 63)


@dataclass(frozen=True)
class ControlBinding:
    controller: str
    control: str
    message: str
    target: str
    value: str
    availability: Literal["mapped", "disconnected", "unbound", "unsupported", "unavailable"]
    reason: str = ""
    track: int | None = None
    range: str = ""
    mode: str = ""
    feedback: str = ""


def cached_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def supported_parameter(parameter) -> bool:
    if parameter.kind == "bool":
        return True
    if parameter.kind == "enum":
        return bool(parameter.valid_values)
    bounds = parameter.range
    return (len(bounds) == 2
            and all(isinstance(bound, (int, float)) and math.isfinite(bound)
                    for bound in bounds)
            and bounds[0] <= bounds[1]
            and math.isfinite(bounds[1] - bounds[0]))


def parameter_value(plugin, name, parameter) -> str:
    value = cached_value(plugin.values[name]) if name in plugin.values else "(not cached)"
    if parameter.string_value and parameter.string_value != value:
        value += f" ({parameter.string_value})"
    return value + (f" {parameter.units}" if parameter.units else "")


def parameter_range(parameter) -> str:
    if parameter.kind == "bool":
        return "false / true"
    if parameter.kind == "enum":
        if not parameter.valid_values:
            return "no enum values"
        return (f"indices 0-{len(parameter.valid_values) - 1}: "
                + ", ".join(parameter.valid_values))
    return " .. ".join(cached_value(bound) for bound in parameter.range) or "unknown"


def input_availability(input_name):
    return (("mapped", "") if input_name else
            ("disconnected", "controller input disconnected"))
