"""Structured audio route discovery and edits for the terminal setup form."""

import json
from typing import TYPE_CHECKING

from vcpi.audio.routes import AudioRoute, channel_pair
from vcpi.models import NUM_TRACKS

if TYPE_CHECKING:
    from vcpi.audio.outputs import OutputRouting
    from vcpi.host import VcpiCore


AUDIO_SETUP_REQUEST = "\x02output-setup"
_BUSES = ("master", "cue")


def _preference(outputs: "OutputRouting", target: str | int) -> dict[str, object] | None:
    route = outputs.output_preference(target)
    if isinstance(route, AudioRoute):
        return route.saved()
    if route is not None:
        # A pending startup override has a selector but no resolved device.
        return {"name": route, "channels": [1, 2]}
    return None


def audio_setup_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    outputs = host.outputs
    request = json.loads(payload)
    if not isinstance(request, dict) or set(request) not in (
            {"target"}, {"target", "selector", "channels"}):
        raise ValueError("expected an output target, with a selector and channel pair when applying")

    target = request["target"]
    if type(target) is int and 1 <= target <= NUM_TRACKS:
        target -= 1  # Track numbers are 1-based at the client boundary.
    elif target not in _BUSES:
        raise ValueError(f"choose Master, Cue or a direct output for track 1–{NUM_TRACKS}")

    if "selector" not in request:
        devices = outputs.devices("output", refresh=True)
        return {
            "devices": [{"name": device["name"], "hostapi_name": device["hostapi_name"],
                         "selector": device["selector"], "channels": device["max_output_channels"]}
                        for device in devices],
            "route": _preference(outputs, target),
        }

    selector, channels = request["selector"], request["channels"]
    if selector is None and channels is None:
        outputs.set_output(target, None)
    elif isinstance(selector, str) and selector:
        outputs.set_output(target, selector, channel_pair(channels))
    else:
        raise ValueError("choose an output device or Off")
    return {"route": _preference(outputs, target)}
