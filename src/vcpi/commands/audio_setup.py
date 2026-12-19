"""Audio route discovery, edits and live diagnostics for the terminal setup form."""

import json
from typing import TYPE_CHECKING

from vcpi.audio.routes import AudioRoute, channel_pair
from vcpi.models import NUM_TRACKS
from vcpi.presentation.signal_flow import build_audio_diagnostics

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


AUDIO_SETUP_REQUEST = "\x02audio-setup"
_BUSES = ("master", "cue")


def _preference(route: AudioRoute | str | None) -> dict[str, object] | None:
    if isinstance(route, AudioRoute):
        return route.saved()
    if route is not None:
        # A pending startup override has a selector but no resolved device.
        return {"name": route, "channels": [1, 2]}
    return None


def audio_setup_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    if isinstance(request, dict) and "diagnostics" in request:
        if len(request) != 1 or request["diagnostics"] is not True:
            raise ValueError("expected only diagnostics: true")
        return {"diagnostics": build_audio_diagnostics(host)}

    outputs = host.outputs
    if request == {}:
        targets = [("output", "master"), ("output", "cue")]
        for index, track in enumerate(host.engine.tracks):
            if track is not None:
                number = index + 1
                targets.append(("output", number))
                if outputs.input_blocker(index) is None:
                    targets.append(("input", number))
        return {"targets": targets}
    if not isinstance(request, dict) or request.keys() not in (
            {"direction", "target"}, {"direction", "target", "selector", "channels"}):
        raise ValueError("expected an audio direction, target and, when applying, a selector and channel pair")

    direction, target = request["direction"], request["target"]
    if direction not in ("input", "output"):
        raise ValueError("choose an input or output route")
    if type(target) is int and 1 <= target <= NUM_TRACKS:
        number = target
        target -= 1  # Track numbers are 1-based at the client boundary.
        if host.engine.tracks[target] is None:
            raise ValueError(f"Track {number} is empty")
        if direction == "input" and (reason := outputs.input_blocker(target)) is not None:
            raise ValueError(f"Track {number}: {reason}")
    elif direction != "output" or target not in _BUSES:
        raise ValueError(f"choose a loaded track from 1–{NUM_TRACKS}, or Master or Cue for output")

    if direction == "input":
        preference, assign = outputs.input_preference, outputs.set_input
    else:
        preference, assign = outputs.output_preference, outputs.set_output

    if "selector" not in request:
        devices = outputs.devices(direction, refresh=True)
        capacity = f"max_{direction}_channels"
        return {
            "devices": [{"name": device["name"], "hostapi_name": device["hostapi_name"],
                         "selector": device["selector"], "channels": device[capacity]}
                        for device in devices],
            "route": _preference(preference(target)),
        }

    selector, channels = request["selector"], request["channels"]
    if selector is None and channels is None:
        assign(target, None)
    elif isinstance(selector, str) and selector:
        assign(target, selector, channel_pair(channels))
    else:
        raise ValueError("choose a device or Off")
    return {"route": _preference(preference(target))}
