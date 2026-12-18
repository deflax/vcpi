"""Structured audio route discovery and edits for the terminal setup form."""

import json
from typing import TYPE_CHECKING

from vcpi.audio.routes import AudioRoute, channel_pair

if TYPE_CHECKING:
    from vcpi.audio.outputs import OutputRouting
    from vcpi.host import VcpiCore


AUDIO_SETUP_REQUEST = "\x02output-setup"
_TARGETS = ("master", "cue")


def _preferences(outputs: "OutputRouting") -> dict[str, dict[str, object] | None]:
    preferences = {}
    for target in _TARGETS:
        route = outputs.output_preference(target)
        if isinstance(route, AudioRoute):
            preferences[target] = route.saved()
        elif route is not None:
            # A pending startup override has a selector but no resolved device.
            preferences[target] = {"name": route, "channels": [1, 2]}
        else:
            preferences[target] = None
    return preferences


def audio_setup_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    outputs = host.outputs
    if not payload:
        devices = outputs.devices("output", refresh=True)
        return {
            "devices": [{"name": device["name"], "hostapi_name": device["hostapi_name"],
                         "selector": device["selector"], "channels": device["max_output_channels"]}
                        for device in devices],
            "routes": _preferences(outputs),
        }

    request = json.loads(payload)
    if not isinstance(request, dict) or set(request) != {"target", "selector", "channels"}:
        raise ValueError("expected an output target, selector and channel pair")
    target, selector, channels = request["target"], request["selector"], request["channels"]
    if target not in _TARGETS:
        raise ValueError("choose Master or Cue")
    if selector is None and channels is None:
        outputs.set_output(target, None)
    elif isinstance(selector, str) and selector:
        outputs.set_output(target, selector, channel_pair(channels))
    else:
        raise ValueError("choose an output device or Off")
    return {"routes": _preferences(outputs)}
