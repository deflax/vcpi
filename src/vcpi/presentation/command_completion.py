"""One width-bounded completion row for the interactive command prompts."""

from prompt_toolkit.buffer import CompletionState
from rich.cells import cell_len, set_cell_size

from vcpi.presentation.terminal_text import terminal_literal

MUTED_PROMPT_TEXT = "#808080"


def completion_row(state: CompletionState | None, width: int) -> list[tuple[str, str]]:
    if state is None or not state.completions or width < 1:
        return []

    index = state.complete_index
    count = len(state.completions)
    position = f"{index + 1}/{count}" if index is not None else f"{count} matches"
    fragments = [(MUTED_PROMPT_TEXT, f"Tab / Shift+Tab · {position}  ")]
    start = index if index is not None else 0
    for i in range(start, min(start + 4, count)):
        if i != start:
            fragments.append((MUTED_PROMPT_TEXT, " · "))
        fragments.append(("bold reverse" if i == index else "", terminal_literal(state.completions[i].display_text)))

    for i, (style, text) in enumerate(fragments):
        cells = cell_len(text)
        if cells > width:
            fragments[i:] = [(style, set_cell_size(text, width - 1) + "…")] if width else []
            break
        width -= cells
    return fragments
