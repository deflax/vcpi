"""One read-only projection of published output and track health for all displays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NamedTuple, Sequence

from vcpi.audio.cue import CueStatus
from vcpi.audio.protocol import (
    CUE_PEAKS_OFFSET, DIRECT_PEAKS_OFFSET, MASTER_PEAK_INDEX, TRACK_PEAKS_OFFSET,
)
from vcpi.audio.routes import AudioRoute


class StreamHealth(NamedTuple):
    # The meter bank remains in shared memory; read only the strips on screen.
    counters: Sequence[float] | None
    failure: str | None

    @property
    def running(self):
        return self.counters is not None

    @property
    def render_tracks(self):
        return int(self.counters[1]) if self.counters is not None else 0

    @property
    def master_peak(self):
        return self.counters[MASTER_PEAK_INDEX] if self.counters is not None else 0.0

    def track_peak(self, index):
        return self.counters[TRACK_PEAKS_OFFSET + index] if self.counters is not None else 0.0


def stream_health(engine) -> StreamHealth:
    # Public running/failure getters can detect process exit and mutate state.
    failure = engine._failure
    active = not engine._closed and failure is None and engine._health[0]
    return StreamHealth(engine._health if active else None, failure)


def build_signal_snapshot(host) -> dict:
    """Read only published levels and labels, without entering the control path."""
    engine = host.engine
    stream = stream_health(engine)
    counters = stream.counters
    tracks = []
    if counters is not None:
        for index, track in enumerate(engine.tracks):
            if track is None:
                continue
            master = stream.track_peak(index)
            cue = counters[CUE_PEAKS_OFFSET + index]
            direct = counters[DIRECT_PEAKS_OFFSET + index]
            if master or cue or direct:
                tracks.append([index + 1, (track.name or "")[:48], master, cue, direct])
    return {
        "running": stream.running,
        "fault": stream.failure is not None,
        "master_routed": stream.running and host.outputs.master_route is not None,
        "master_peak": stream.master_peak,
        "tracks": tracks,
    }


@dataclass(frozen=True, slots=True)
class OutputHealth:
    stream: StreamHealth  # A running primary may clock only the headphone mix.
    master: AudioRoute | None  # Active master, never the cue-only primary.
    cue: CueStatus
    cue_state: Literal["failed", "waiting", "closed", "on", "off"]
    direct: dict[int, AudioRoute]


def output_health(host) -> OutputHealth:
    stream = stream_health(host.engine)
    master = host.outputs.master_route if stream.running else None
    cue = host.outputs.cue.snapshot()
    if cue.error:
        state = "failed"
    elif stream.running and cue.route:
        state = "on" if cue.armed else "off"
    elif cue.preferred_route or cue.route:
        state = "waiting"
    else:
        state = "closed"
    direct = {index: route for index, route in getattr(host.outputs, "direct_routes", {}).copy().items()
              if host.outputs.route_is_active(route, running=stream.running)}
    return OutputHealth(stream, master, cue, state, direct)


def first_solo(tracks) -> tuple[int, str] | None:
    return next(((number, track.name) for number, track in enumerate(tracks, 1)
                 if track is not None and track.enabled and track.solo), None)


def deck_selection_failed(deck: dict) -> bool:
    """A rejected request can leave a different song ready for playback."""
    return bool(deck.get("error") and deck.get("ready") and deck.get("track_id")
                and deck.get("requested_track_id") and deck["requested_track_id"] != deck["track_id"])


def track_blockers(track, solo, health: OutputHealth, master_gain, *, index, detailed=False):
    """Yield known blockers in display priority order (errors before warnings)."""
    if failure := health.stream.failure:
        yield (f"audio owner failed: {failure}" if detailed else "audio owner failed"), "error"
    if track is not None and track.worker_failure:
        yield f"worker failed: {track.worker_failure}", "error"
    if (track is not None and track.source_type == "deck" and track.deck.get("error")
            and not deck_selection_failed(track.deck)):
        yield f"deck error: {track.deck['error']}", "error"
    direct = index in health.direct
    if health.master is None and not failure and not direct:
        yield ("master output closed" if health.stream.running else "audio stopped"), "warning"
    if track is None:
        yield "empty track", "warning"
        return
    if not track.enabled:
        yield "disabled", "warning"
    if track.source_type != "deck" and track.plugin is None:
        yield "no instrument", "warning"
    if not direct:
        if track.muted:
            yield "muted", "warning"
        if solo is not None and not track.solo:
            yield (f"solo on track {solo[0]:02d}: {solo[1]}" if detailed else "solo-excluded"), "warning"
        if track.gain == 0:
            yield "track gain zero", "warning"
    if track.source_type == "deck" and not track.deck.get("play", False):
        yield "deck paused", "warning"
    if master_gain == 0 and not direct:
        yield "master gain zero", "warning"
