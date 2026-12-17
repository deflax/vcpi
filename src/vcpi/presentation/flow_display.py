"""Literal-text tables for cached routing and control views."""

from __future__ import annotations

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

from vcpi.models import NUM_TRACKS
from vcpi.presentation.show_request import select_flow_sections
from vcpi.presentation.terminal_text import range_bar, switch_text, terminal_literal


def _section_id(view: str) -> str:
    return f"track{view}" if view in map(str, range(1, NUM_TRACKS + 1)) else view


_STATE_COLOURS = {
    "healthy": "green",
    "warning": "yellow",
    "error": "red",
    "neutral": "dim",
}


def _section_table(section: dict, width: int) -> Table:
    columns = [terminal_literal(column) for column in section["columns"]]
    # Stack genuinely narrow tables instead of squeezing every column to letters.
    stacked = width < len(columns) * 10
    overview = section["id"] == "overview"
    compact = overview and not stacked
    gains = section.get("gain_values") if overview else None
    gain_column = columns.index("Routes / value") if gains and "Routes / value" in columns else -1
    bar_width = 10 if width >= 80 else 5
    rows = section["rows"]
    gain_width = (bar_width + len("gain [] ") + max(map(len, gains.values()))
                  if compact and gain_column != -1 else 1)
    table = Table(
        title=Text(terminal_literal(section["title"])),
        box=None if compact else box.SIMPLE, border_style="cyan",
        padding=(0, 0 if stacked else 1), expand=not section.get("fit_width"),
    )
    states = section.get("cell_states", [])

    def cell_state(row: int, column: int) -> str | None:
        if row < len(states) and column < len(states[row]):
            return states[row][column]
        return None

    def cell_text(row: int, column: int, cell: str) -> Text:
        cell = terminal_literal(cell)
        style = _STATE_COLOURS.get(cell_state(row, column), "")
        if column == 0:
            text = Text(cell, style=style)
        elif (column == gain_column and (gain := gains.get(rows[row][0]))
              and (bar := range_bar(gain, "0 .. 1", bar_width))):
            text = Text(style=style)
            if rows[row][0] != "Master" and cell != "-":
                text.append_text(switch_text(cell, style=style))
                text.append("\n")
            text.append(f"gain {bar} {terminal_literal(gain)}")
        else:
            text = switch_text(cell, style=style)
        if compact:
            text.no_wrap = True
        return text

    if stacked:
        table.add_column(Text("Details"), overflow="fold", min_width=1)
        for row_index, row in enumerate(rows):
            text = Text()
            for index, (column, cell) in enumerate(zip(columns, row)):
                if index:
                    text.append("\n")
                text.append(column, style="bold cyan")
                text.append(": ")
                text.append_text(cell_text(row_index, index, cell))
            table.add_row(text)
    else:
        for index, column in enumerate(columns):
            table.add_column(
                Text(column, no_wrap=compact), style="cyan" if index == 0 else None,
                overflow="ellipsis" if compact else "fold",
                min_width=gain_width if index == gain_column else 1,
                max_width=max(10, width // 4) if index == 0 else None,
            )
        for row_index, row in enumerate(rows):
            table.add_row(*(
                cell_text(row_index, index, cell)
                for index, cell in enumerate(row)
            ))
    return table


def display_flow(console: Console, snapshot: dict, view: str = "overview") -> None:
    """Render an inspection view or all standard sections from a snapshot."""
    sections = select_flow_sections(snapshot, None if view == "all" else _section_id(view))
    console.print(Text(terminal_literal(snapshot["title"]), style="bold cyan"))
    for section in sections:
        if section.get("description"):
            console.print(Text(terminal_literal(section["description"]), style="dim"))
        console.print(_section_table(section, console.width))

