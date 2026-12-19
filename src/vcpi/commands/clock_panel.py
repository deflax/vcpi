"""Read and control the shared timeline from the terminal clock panel."""

import json
from math import floor, isfinite
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vcpi.host import VcpiCore
    from vcpi.timeline import TimelineSnapshot

CLOCK_PANEL_REQUEST = "\x02clock-panel"
_TRANSPORT = {"start": "start", "stop": "stop", "continue": "resume", "align": "align"}


def _view(sample: "TimelineSnapshot", beats_per_bar: int, link_requested: bool) -> dict[str, object]:
    bar = beat = None
    if isfinite(sample.beat):
        whole_bar, beat_in_bar = divmod(floor(sample.beat), beats_per_bar)
        bar, beat = whole_bar + 1, beat_in_bar + 1
    return {
        "bpm": sample.bpm, "bar": bar, "beat": beat, "beats_per_bar": beats_per_bar,
        "running": sample.running, "source": sample.source, "active": sample.active_source,
        "status": sample.status, "position_confirmed": sample.position_confirmed,
        "link_peers": sample.link_peers, "link_requested": link_requested,
    }


def clock_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    timeline = host.timeline
    if request == {}:
        return _view(timeline.cached_snapshot, int(timeline.BAR), host.link_requested)
    if not isinstance(request, dict) or request.keys() != {"action", "value"}:
        raise ValueError("Choose a tempo, clock source, Link state, or transport action.")

    action, value = request["action"], request["value"]
    if action == "bpm" and type(value) in (str, int, float):
        timeline.bpm = value
    elif action == "source" and isinstance(value, str):
        timeline.select_source(value)
    elif action == "link" and type(value) is bool:
        if value:
            host.start_link()
        else:
            host.stop_link()
    elif action == "transport" and isinstance(value, str) and value in _TRANSPORT:
        getattr(timeline, _TRANSPORT[value])()
    else:
        raise ValueError("Invalid clock or transport control.")
    return _view(timeline.snapshot(), int(timeline.BAR), host.link_requested)
