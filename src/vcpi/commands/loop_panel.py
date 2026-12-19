"""Preview the focused loop input and request a take from the shared recorder."""

import json
from typing import TYPE_CHECKING

from vcpi.loop_recording import valid_loop_tempo
from vcpi.models import NUM_TRACKS
from vcpi.presentation.health import stream_health
from vcpi.presentation.status import format_audio_route

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

LOOP_PANEL_REQUEST = "\x02loop"
_RECORD = {"action", "track", "revision", "generation", "capture"}


def _blocker(host: "VcpiCore", index: int, track, route, running: bool) -> str | None:
    recorder = host.loop_recorder
    if recorder.queued_track is not None:
        return "Queue full. Wait for the next take to start."
    if track is None or track.source_type != "loop":
        return f"Track {index + 1} is not a loop track. Choose a loop source in F7."
    if track.worker_failure:
        return f"Loop worker failed: {track.worker_failure}. Reload the track in F7."
    if route is None:
        return f"Assign a capture input to track {index + 1} in F2."
    if not running:
        return "Open an audio output in F2 to enable capture."
    outputs = host.outputs
    if outputs.input_routes.get(index) != route or not outputs.route_is_active(route, running=running):
        return "Capture input is not ready. Check the input in F2."
    if recorder.progress is None and not valid_loop_tempo(host.timeline.cached_snapshot.bpm):
        return "Set the clock tempo to 20–400 BPM in F9."
    return None


def _record(host: "VcpiCore", request: dict) -> str:
    index = request["track"] - 1
    # Keep route recovery and track publication out of the gap between checking
    # the displayed destination and resolving the actual capture ring in start().
    with host.outputs.transaction, host.engine.state_lock:
        track = host.engine.tracks[index]
        if track is None or track.generation != request["generation"]:
            raise ValueError("The loop track changed. Check the target before recording.")
        route = host.outputs.input_preferences.get(index)
        if format_audio_route(route) != request["capture"]:
            raise ValueError("The capture input changed. Check the input before recording.")
        if blocker := _blocker(host, index, track, route, stream_health(host.engine).running):
            raise ValueError(blocker)
        return host.loop_recorder.start(expected_focus=(index, request["revision"]))


def loop_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    message, error = None, False
    if request != {}:
        if (not isinstance(request, dict) or request.keys() != _RECORD or request["action"] != "record"
                or any(type(request[key]) is not int for key in ("track", "revision", "generation"))
                or not 1 <= request["track"] <= NUM_TRACKS or not isinstance(request["capture"], str)):
            raise ValueError("Expected the displayed loop track and capture input.")
        try:
            message = _record(host, request)
        except (ValueError, RuntimeError) as exc:
            message, error = str(exc), True

    index, revision = host.track_focus.snapshot()
    with host.engine.state_lock:
        track = host.engine.tracks[index]
        running = stream_health(host.engine).running
        route = host.outputs.input_preferences.get(index)
        target = {
            "track": index + 1, "revision": revision,
            "name": track.name if track is not None else None,
            "generation": track.generation if track is not None else None,
            "capture": format_audio_route(route),
            "capture_status": host.outputs.input_status(index, running=running) if route else "not configured",
        }
        blocker = _blocker(host, index, track, route, running)
    recorder = host.loop_recorder
    progress = recorder.progress
    return {
        "target": target,
        "progress": None if progress is None else {
            "track": progress.track, "phase": progress.phase, "bars_left": progress.bars_left,
        },
        "queued": recorder.queued_track,
        "action": None if blocker else "queue" if progress else "record",
        "blocker": blocker, "status": recorder.status, "message": message, "error": error,
    }
