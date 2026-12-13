"""Literal terminal fields and Rich styling for switches and numeric values."""

from math import isfinite
import re

from rich.text import Text


# C0, DEL, C1, Unicode line and direction controls, and lone surrogates.
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")


def _escape_control(match: re.Match[str]) -> str:
    return repr(match[0])[1:-1]


def terminal_literal(value: str) -> str:
    """Make control characters visible before adding layout or terminal styles."""
    return _CONTROLS.sub(_escape_control, value)


_SWITCH_COLOURS = {
    "true": "green", "on": "green", "1": "green",
    "false": "red", "off": "red", "0": "red",
}
# Keep identifiers, paths and MIDI note-on/off literal. For on/off, look for a
# value or choice boundary so ordinary prose like "on track 1" stays neutral.
_SWITCH_WORDS = re.compile(
    r"""(?<![\w./\\-])
    (?:
        (true|false|on|off)/(true|false|on|off)
        | (true|false|(?:on|off)(?=\s*(?:$|[()\[\]{}<>,;|.:"']|or\s+off\b)))
    )
    (?![\w/\\-]|\.\w)""",
    re.IGNORECASE | re.VERBOSE,
)
_BINARY_VALUES = re.compile(r"\s*[01](?:\s*,\s*[01])*\s*")
_BINDING_SWITCH = re.compile(
    r"(?<!\S)([01]); range: (?:false / true|indices 0-1: ([01]), ([01]))(?=;|$)"
)


def range_bar(value: str, bounds: str, width: int) -> str:
    """Draw the position of a displayed number (optionally with units) in its range."""
    low, _, high = bounds.partition(" .. ")
    try:
        number = float(value.partition(" ")[0])
        lower, upper = float(low), float(high)
    except ValueError:
        return ""
    span = upper - lower
    if not isfinite(number) or not isfinite(span) or span <= 0:
        return ""
    position = (min(max(number, lower), upper) - lower) / span
    filled = round(position * width)
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def is_binary_values(value: str) -> bool:
    return _BINARY_VALUES.fullmatch(value) is not None


def switch_text(value: str, *, style: str = "", binary: bool = False) -> Text:
    """Highlight words and, in scalar value/choice contexts, bare 0 and 1."""
    text = Text(value, style=style)
    for pattern in (_SWITCH_WORDS, _BINDING_SWITCH):
        for match in pattern.finditer(text.plain):
            for index, token in enumerate(match.groups(), 1):
                if token is not None:
                    text.stylize(_SWITCH_COLOURS[token.lower()], *match.span(index))
    if binary and is_binary_values(text.plain):
        for match in re.finditer(r"[01]", text.plain):
            text.stylize(_SWITCH_COLOURS[match[0]], *match.span())
    return text
