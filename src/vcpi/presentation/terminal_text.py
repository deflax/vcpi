"""Literal Rich text with consistent switch colours."""

import re

from rich.text import Text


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
