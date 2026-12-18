"""Project the shared dashboard pages into terminal-sized rows."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcpi.deck_bank import deck_loop_bars_label
from vcpi.presentation.screen_session import SessionState
from vcpi.presentation.screen_signal_check import SignalCheckState
from vcpi.presentation.screen_state import (
    DECK_PROGRESS_STEPS, DashboardState, DecksState, PlaylistState, ScreenState,
    TrackState, terminal_screen_state,
)

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


def _time(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02}"


def _waveform(state: DecksState) -> str:
    levels = state.waveform
    if not levels:
        return "Scanning waveform…"
    count = len(levels) // 3
    width = min(count, 40)
    progress = state.waveform_progress if state.waveform_progress is not None else state.progress
    head = min(width - 1, progress * width // DECK_PROGRESS_STEPS)
    markers = {min(width - 1, int(marker * width)) for marker in state.waveform_markers}
    blocks = " ▁▂▃▄▅▆▇█"
    return "".join("│" if i == head else "┊" if i in markers else blocks[
        max(levels[(i * count // width) * 3:((i + 1) * count // width) * 3:3]) * 8 // 255
    ] for i in range(width))


def _rows(state: ScreenState) -> list[tuple[str, str]]:
    if isinstance(state, DashboardState):
        clock = state.clock + (f" · {state.clock_health.text}" if state.clock_health else "")
        transport = state.transport + (f" · Beat {state.beat}" if state.beat is not None else "")
        rows = [
            ("Tempo", f"{state.tempo} BPM"), ("Clock", clock), ("Transport", transport),
            ("Master", f"{state.master_output.status} · {state.master_output.device}"),
            ("Cue", f"{state.cue_output.status} · {state.cue_output.device}"),
            ("Headphones", f"Level {state.cue_volume_percent}% · Mix {state.cue_mix_percent}%"),
        ]
        if state.warning:
            rows.append(("Warning", state.warning.text))
        return rows
    if isinstance(state, DecksState):
        deck = state.featured
        if deck is None:
            return [("Deck", "Focus a deck to see playback")]
        loop = deck_loop_bars_label(deck.loop_bars)
        if deck.queued_loop_bars is not None:
            loop += f" → {deck_loop_bars_label(deck.queued_loop_bars)}"
        rows = [(f"Track {deck.number:02}", deck.title),
                ("Playback", f"{'Playing' if deck.playing else 'Paused'} · Sync {deck.sync}"),
                ("Loop", f"{deck.loop} · {loop} bars")]
        if state.tempo:
            tempo = state.tempo
            grid = f"{tempo.grid_bpm:.2f} BPM" if tempo.grid_bpm is not None else "—"
            playback = f"{tempo.playback:.2f} BPM" if tempo.playback is not None else "—"
            rows.extend([("Tempo", f"{playback} · Clock {tempo.clock:.2f} BPM"),
                         (tempo.grid_label, grid)])
            if tempo.pitch_percent is not None:
                rows.append(("Pitch", f"{tempo.pitch_percent:+.2f}%"))
        if state.adjustment:
            phase, nudge = state.adjustment
            rows.append(("Phase", f"{phase:+.3f} beats · Nudge {nudge:+.2f}"))
        if state.timing:
            elapsed, duration = state.timing
            rows.append(("Position", f"{_time(elapsed)} / {_time(duration)}"))
        rows.append(("Cue zoom" if state.waveform_progress is not None else "Waveform", _waveform(state)))
        return rows
    if isinstance(state, PlaylistState):
        if state.number is None:
            return [("Playlist", "Focus a deck to see its playlist")]
        rows = [(f"Track {state.number:02}", "Playlist in tempo order")]
        for item in state.rows:
            bpm = f" · {item.bpm:.1f} BPM" if item.bpm is not None else ""
            status = f" · {item.status}" if item.status else ""
            rows.append((f"Slot {item.slot:02}", item.title + bpm + status))
        return rows
    if isinstance(state, TrackState):
        rows = [(f"Track {state.number:02}", state.name), ("Source", state.source),
                ("MIDI channels", state.midi or "None")]
        if state.control:
            rows.append((state.control, state.value))
        return rows
    if isinstance(state, SessionState):
        if not state.columns:
            return [("Session", "No deck or loop tracks")]
        rows = [("Decks", f"{state.start + 1}–{state.start + len(state.columns)} of {state.total}")]
        for deck in state.columns:
            detail = " · ".join(part for part in (deck.title, deck.length, deck.status) if part)
            if deck.selected:
                detail += f" · Set {deck.selected}"
            rows.append((f"{'▸ ' if deck.focused else ''}Track {deck.number:02}", detail))
        return rows
    assert isinstance(state, SignalCheckState)  # The mixer has its own projection.
    return [(f"Track {state.number:02}", state.name), ("Signal check", state.notice), *state.stages]


def terminal_snapshot(host: VcpiCore) -> dict[str, object]:
    page, state = terminal_screen_state(host)
    recording = host.loop_recorder.progress
    notice = ""
    if recording is not None:
        detail = recording.remaining if recording.phase == "recording" else recording.phase
        notice = f"REC {recording.track:02} · {detail}"
    return {"page": page, "recording": notice,
            "mixer": state if isinstance(state, dict) else None,
            "rows": [] if isinstance(state, dict) else _rows(state)}
