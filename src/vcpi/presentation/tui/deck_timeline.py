"""Whole-song overview of the loaded deck's cached source audio and markers."""

from functools import lru_cache
from math import ceil
from typing import Any

from rich.text import Text
from textual.widgets import Static


@lru_cache(maxsize=1)
def _waveform(levels: str, width: int) -> str:
    # Keep short peaks when shrinking; repeat bins when the display is wider.
    bins = memoryview(bytes.fromhex(levels))
    bars = []
    for x in range(width):
        left = x * len(bins) // width
        right = (x + 1) * len(bins) // width
        peak = max(bins[left:right]) if right > left + 1 else bins[left]
        bars.append("·▁▂▃▄▅▆▇█"[(peak + 31) // 32])
    return "".join(bars)


def render_timeline(timeline: dict[str, Any] | None, width: int) -> Text:
    """Render the nested timeline snapshot at the given cell width."""
    if width < 1:
        return Text()
    if timeline is None:
        return Text("Timeline: no song loaded."[:width], style="dim")

    def column(fraction: float) -> int:
        return max(0, min(width - 1, int(fraction * width)))

    duration = timeline["duration"]
    levels = timeline["levels"]
    wave = _waveform(levels, width) if levels else "Waveform unavailable"[:width].center(width)
    text = Text(wave, no_wrap=True, overflow="crop")
    text.stylize("cyan" if levels else "dim")

    head = column(timeline["position"] / duration)
    pending = timeline["pending"]
    jump = column(pending / duration) if pending is not None else None
    cursors = [" "] * width
    cursors[head] = "◆" if head == jump else "▲"
    legend = Text("◆ now+pending" if head == jump else "▲ now", style="bold green")
    if jump is not None and jump != head:
        cursors[jump] = "△"
        legend.append("  △ pending", style="bold yellow")
    cursor = Text("".join(cursors))
    cursor.stylize("bold green", head, head + 1)
    if jump is not None and jump != head:
        cursor.stylize("bold yellow", jump, jump + 1)

    ruler = ["─"] * width
    loop = timeline["loop"]
    if loop is not None:
        # The held interval is half-open. Even a sub-cell loop gets a mark.
        start = column(loop[0] / duration)
        stop = max(start + 1, min(width, ceil(loop[1] / duration * width)))
        ruler[start:stop] = "━" * (stop - start)
    for phrase in timeline["phrases"]:
        ruler[column(phrase)] = "│"
    if timeline["phrases"]:
        legend.append("  │ phrase", style="cyan")
    cue = timeline["cue"]
    if cue is not None:
        mark = column(cue / duration)
        legend.append("  C cue+phrase" if ruler[mark] == "│" else "  C cue", style="bold magenta")
        ruler[mark] = "C"
    markers = Text("".join(ruler), style="cyan")
    if cue is not None:
        markers.stylize("bold magenta", mark, mark + 1)
    if loop is not None:
        # Keep the span visible even where a cue or phrase covers its glyph.
        markers.stylize("reverse", start, stop)
        legend.append("  ").append("━ loop", style="reverse cyan")
    legend.truncate(width, overflow="ellipsis")
    return text.append("\n").append(cursor).append("\n").append(markers).append("\n").append(legend)


class DeckTimeline(Static):
    _timeline: dict[str, Any] | None = None
    _loaded = False

    def show_deck(self, deck: dict[str, Any] | None) -> None:
        timeline = deck.get("timeline") if deck else None
        loaded = bool(deck and deck["loaded"])
        if timeline == self._timeline and loaded == self._loaded:
            return
        height_changed = (timeline is None) != (self._timeline is None)
        self._timeline, self._loaded = timeline, loaded
        self.refresh(layout=height_changed)

    def render(self) -> Text:
        if self._loaded and self._timeline is None:
            return Text("Timeline unavailable.", style="dim", no_wrap=True)
        return render_timeline(self._timeline, max(1, self.content_size.width))
