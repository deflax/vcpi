"""Decode and render the CLI's read-only signal snapshot."""

from dataclasses import dataclass
from functools import lru_cache
import json
from math import isfinite, log10
from typing import cast

from prompt_toolkit.formatted_text import FormattedText, fragment_list_width
from prompt_toolkit.utils import get_cwidth

from vcpi.models import NUM_TRACKS
from vcpi.presentation.terminal_text import terminal_literal


_FLOOR = 0.001  # −60 dBFS: don't light a strip for inaudible residual signal.
_DESTINATIONS = ("M", "CUE", "OUT")
_GREEN = "ansigreen"
_AMBER = "ansiyellow"
_RED = "ansired"


@dataclass(frozen=True, slots=True)
class TrackSignal:
    number: int
    name: str
    peaks: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class SignalSnapshot:
    running: bool
    fault: bool
    master_routed: bool
    master_peak: float
    tracks: tuple[TrackSignal, ...]


def _peak(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError("invalid signal peak")
    peak = float(value)
    if not isfinite(peak) or peak < 0:
        raise ValueError("invalid signal peak")
    return peak


def read_signal_snapshot(lines: list[str] | None) -> SignalSnapshot | None:
    if lines is None or len(lines) != 1:
        return None
    try:
        data = json.loads(lines[0])
        if not isinstance(data, dict):
            return None
        data = cast(dict[str, object], data)
        running, fault, master_routed = (data.get(key) for key in ("running", "fault", "master_routed"))
        if not isinstance(running, bool) or not isinstance(fault, bool) or not isinstance(master_routed, bool):
            return None
        rows = data.get("tracks")
        if not isinstance(rows, list) or len(rows) > NUM_TRACKS:
            return None
        tracks: list[TrackSignal] = []
        last = 0
        for row in cast(list[object], rows):
            if not isinstance(row, list) or len(row) != 5:
                return None
            number, name, master, cue, direct = cast(list[object], row)
            if type(number) is not int or not last < number <= NUM_TRACKS or not isinstance(name, str):
                return None
            last = number
            peaks = (_peak(master), _peak(cue), _peak(direct))
            if max(peaks) >= _FLOOR:
                tracks.append(TrackSignal(number, terminal_literal(name), peaks))
        return SignalSnapshot(running, fault, master_routed, _peak(data.get("master_peak")), tuple(tracks))
    except (ValueError, OverflowError, RecursionError):
        return None


def _peak_style(peak: float) -> str:
    return _RED if peak >= 1.0 else _AMBER if peak >= 0.708 else _GREEN  # Amber from −3 dBFS.


def _label(name: str, width: int) -> str:
    used = 0
    for i, char in enumerate(name):
        used += get_cwidth(char)
        if used > width:
            return name[:i].rstrip()
    return name.rstrip()


def _track_fragments(track: TrackSignal, width: int) -> FormattedText:
    peak = max(track.peaks)
    dbfs = 20 * log10(peak)
    filled = max(1, min(4, int((dbfs + 60) / 15) + 1))
    suffix = FormattedText([("", " → ")])
    for destination, level in zip(_DESTINATIONS, track.peaks):
        if level >= _FLOOR:
            if len(suffix) > 1:
                suffix.append(("", "+"))
            suffix.append((_peak_style(level), destination))
    prefix = f"{track.number:02d}"
    compact = FormattedText([("bold", prefix), *suffix])
    room = width - fragment_list_width(compact) - 5
    if room < 0:
        return compact
    name = _label(track.name, min(12, room - 1)) if room > 1 else ""
    return FormattedText([
        ("bold", f"{prefix} {name} " if name else f"{prefix} "),
        (_peak_style(peak), "▰" * filled),
        ("dim", "▱" * (4 - filled)),
        *suffix,
    ])


@lru_cache(maxsize=1)
def signal_prompt(snapshot: SignalSnapshot, columns: int) -> FormattedText:
    """Keep track groups intact when wrapping above the editable input."""
    if snapshot.fault:
        return FormattedText([(_RED, "AUDIO fault\n"), ("", "vcpi> ")])
    if not snapshot.running:
        return FormattedText([("dim", "AUDIO stopped\n"), ("", "vcpi> ")])

    width = max(1, columns - 1)  # Avoid the terminal's last-column autowrap.
    fragments = FormattedText([])
    used = 0
    divider = "  ·  "

    def append(group: FormattedText):
        nonlocal used
        size = fragment_list_width(group)
        if used:
            if used + len(divider) + size > width:
                fragments.append(("", "\n"))
                used = 0
            else:
                fragments.append(("dim", divider))
                used += len(divider)
        fragments.extend(group)
        used += size

    for track in snapshot.tracks:
        append(_track_fragments(track, width))
    if not snapshot.tracks:
        append(FormattedText([("dim", "SIGNAL quiet")]))
    if not snapshot.master_routed:
        append(FormattedText([(_AMBER, "MASTER unrouted")]))
    else:
        peak = snapshot.master_peak
        level = f"{20 * log10(peak):.0f} dBFS" if peak >= _FLOOR else "quiet"
        append(FormattedText([("bold", "MASTER "), (_peak_style(peak) if peak >= _FLOOR else "dim", level)]))
    fragments.extend([("", "\n"), ("", "vcpi> ")])
    return fragments
