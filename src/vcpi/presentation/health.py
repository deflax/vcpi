"""One read-only projection of published output and track health for all displays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from vcpi.audio.cue import CueStatus
from vcpi.audio.routes import AudioRoute


@dataclass(frozen=True, slots=True)
class OutputHealth:
    running: bool  # Primary callback; may clock only the headphone mix.
    failure: str | None
    render_tracks: int
    master: AudioRoute | None  # Active master, never the cue-only primary.
    cue: CueStatus
    cue_state: Literal["failed", "waiting", "closed", "on", "off"]


def output_health(host) -> OutputHealth:
    # The public running/failure getters can detect process exit and mutate
    # state. Only the owner's shared counters and control-side caches belong here.
    engine = host.engine
    failure = engine._failure
    running = not engine._closed and failure is None and bool(engine._health[0])
    master = host.outputs.master_route if running else None
    cue = host.outputs.cue.snapshot()
    if cue.error:
        state = "failed"
    elif running and cue.route:
        state = "on" if cue.armed else "off"
    elif cue.preferred_route or cue.route:
        state = "waiting"
    else:
        state = "closed"
    return OutputHealth(running, failure, int(engine._health[1]) if running else 0, master, cue, state)


def first_solo(tracks) -> tuple[int, str] | None:
    return next(((number, track.name) for number, track in enumerate(tracks, 1)
                 if track is not None and track.solo), None)


def track_blockers(track, solo, health: OutputHealth, master_gain, *, detailed=False):
    """Yield known blockers in display priority order (errors before warnings)."""
    if failure := health.failure:
        yield (f"audio owner failed: {failure}" if detailed else "audio owner failed"), "error"
    if track is not None and track.worker_failure:
        yield f"worker failed: {track.worker_failure}", "error"
    if track is not None and track.source_type == "deck" and track.deck.get("error"):
        yield f"deck error: {track.deck['error']}", "error"
    if health.master is None and not failure:
        yield ("master output closed" if health.running else "audio stopped"), "warning"
    if track is None:
        yield "empty track", "warning"
        return
    if not track.enabled:
        yield "disabled", "warning"
    if track.source_type != "deck" and track.plugin is None:
        yield "no instrument", "warning"
    if track.muted:
        yield "muted", "warning"
    if solo is not None and not track.solo:
        yield (f"solo on track {solo[0]:02d}: {solo[1]}" if detailed else "solo-excluded"), "warning"
    if track.gain == 0:
        yield "track gain zero", "warning"
    if track.source_type == "deck" and not track.deck.get("play", False):
        yield "deck paused", "warning"
    if master_gain == 0:
        yield "master gain zero", "warning"
