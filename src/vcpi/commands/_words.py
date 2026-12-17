"""Partial shell words shared by command completion and inline hints."""

from dataclasses import dataclass
import re
import shlex


COMMAND_HEAD = re.compile(r"\s*(\S+)(\s*)")


@dataclass(frozen=True)
class Word:
    value: str
    start: int


def shell_words(text: str) -> list[Word] | None:
    """Keep raw replacement offsets while tolerating an unfinished last quote."""
    words: list[Word] = []
    start = None
    quote = None
    escaped = False
    for i, char in enumerate(text):
        if start is None:
            if char.isspace():
                continue
            start = i
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char.isspace():
            try:
                words.append(Word(shlex.split(text[start:i])[0], start))
            except (ValueError, IndexError):
                return None
            start = None
    if start is not None:
        if escaped:
            return None
        try:
            words.append(Word(shlex.split(text[start:] + (quote or ""))[0], start))
        except (ValueError, IndexError):
            return None
        # Whitespace inside an open quote belongs to that word.
        return words
    if not words or text[-1:].isspace():
        words.append(Word("", len(text)))
    return words
