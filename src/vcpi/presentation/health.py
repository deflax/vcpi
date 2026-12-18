"""One read-only projection of published output and track health for all displays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, NamedTuple, Sequence

from vcpi.audio.cue import CueStatus
from vcpi.audio.protocol import MASTER_PEAK_INDEX, TRACK_PEAKS_OFFSET
from vcpi.audio.routes import AudioRoute
from vcpi.models import is_deck_track, is_empty_loop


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


@dataclass(frozen=True, slots=True)
class OutputHealth:
    stream: StreamHealth  # A running primary may clock only the headphone mix.
    master: AudioRoute | None  # Active master, never the cue-only primary.
    cue: CueStatus
    cue_state: Literal["failed", "waiting", "closed", "on", "off"]
    direct: dict[int, AudioRoute]


def output_health(host) -> OutputHealth:
    stream = stream_health(host.engine)
    outputs = host.outputs
    master = outputs.master_route
    if master is not None and not outputs.route_is_active(master, running=stream.running):
        master = None
    cue = outputs.cue.snapshot()
    if cue.error:
        state = "failed"
    elif stream.running and cue.route:
        state = "on" if cue.armed else "off"
    elif cue.preferred_route or cue.route:
        state = "waiting"
    else:
        state = "closed"
    direct = {index: route for index, route in getattr(outputs, "direct_routes", {}).copy().items()
              if outputs.route_is_active(route, running=stream.running)}
    return OutputHealth(stream, master, cue, state, direct)


def first_solo(tracks) -> tuple[int, str] | None:
    return next(((number, track.name) for number, track in enumerate(tracks, 1)
                 if track is not None and track.enabled and track.solo), None)


def deck_selection_failed(deck: dict) -> bool:
    """A rejected request can leave a different song ready for playback."""
    return bool(deck.get("error") and deck.get("ready") and deck.get("track_id")
                and deck.get("requested_track_id") and deck["requested_track_id"] != deck["track_id"])


def track_source_blocker(track, health: OutputHealth, *, detailed=False):
    """Return the first known blocker common to all taps on a track."""
    if failure := health.stream.failure:
        return (f"audio owner failed: {failure}" if detailed else "audio owner failed"), "error"
    if track is None:
        return "empty track", "warning"
    if track.worker_failure:
        return f"worker failed: {track.worker_failure}", "error"
    deck = is_deck_track(track)
    if deck and track.deck.get("error") and not deck_selection_failed(track.deck):
        return f"{track.source_type} error: {track.deck['error']}", "error"
    if not track.enabled:
        return "disabled", "warning"
    if not deck and track.plugin is None:
        return "no instrument", "warning"
    if is_empty_loop(track):
        return "no loop recorded", "warning"
    if deck and not track.deck.get("play", False):
        return f"{track.source_type} paused", "warning"
    return None


def master_mix_blocker(track, solo, master_gain, *, detailed=False):
    """Return the first mixer control preventing this track from reaching the finished master mix."""
    if track.muted:
        return "muted"
    if solo is not None and not track.solo:
        return f"solo on track {solo[0]:02d}: {solo[1]}" if detailed else "solo-excluded"
    if track.gain == 0:
        return "track gain zero"
    if master_gain == 0:
        return "master gain zero"
    return None


def track_path_blocker(track, solo, health: OutputHealth, master_gain, *, index):
    """Describe the direct or master route selected by the focused screen."""
    source = track_source_blocker(track, health, detailed=True)
    if source and source[1] == "error":
        return source
    if index in health.direct:
        return source
    if health.master is None:
        return ("master output closed" if health.stream.running else "audio stopped"), "warning"
    if source:
        return source
    if reason := master_mix_blocker(track, solo, master_gain, detailed=True):
        return reason, "warning"
    return None
