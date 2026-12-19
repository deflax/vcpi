"""Generic MIDI setup, cached controller views, and per-client input monitoring."""

import json
from typing import TYPE_CHECKING

from vcpi.presentation.signal_flow import build_controller_snapshot

from .context import channel_index, track_index
from .midi_monitor import midi_monitor_request

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

MIDI_SETUP_REQUEST = "\x02midi-setup"
_PORT_EDIT = {"action", "port"}
_ROUTE_EDIT = {"channel", "track", "expected"}


def _view(host: "VcpiCore", *, scan_ports: bool) -> dict[str, object]:
    routes = host.channel_map
    result: dict[str, object] = {
        "routes": [routes[i] + 1 if i in routes else None for i in range(16)],
        "tracks": [track.name if track is not None else None for track in host.engine.tracks],
    }
    if scan_ports:
        result["ports"], result["discovery_error"] = host.midi.generic_input_options()
    return result


def _target(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError("choose a numbered track or Unassigned")
    return track_index(value)


def midi_setup_request(host: "VcpiCore", payload: str, client_id: str) -> dict[str, object]:
    request = json.loads(payload)
    if request == {}:
        return _view(host, scan_ports=True)
    if not isinstance(request, dict):
        raise ValueError("expected a MIDI port or channel edit")
    if "monitor" in request:
        return midi_monitor_request(host.midi.monitor, request, client_id)
    if request.keys() == {"controller"}:
        return build_controller_snapshot(host, request["controller"])
    if request.keys() == _PORT_EDIT:
        action, port = request["action"], request["port"]
        if not isinstance(port, str) or not port:
            raise ValueError("choose a MIDI input port")
        if action == "connect":
            host.midi.connect_generic_input(port)
        elif action == "disconnect":
            host.midi.close_input(port)
        else:
            raise ValueError("choose Connect or Disconnect")
        view = _view(host, scan_ports=True)
        view["message"] = "Generic input connected." if action == "connect" else "Generic input removed."
        return view
    if request.keys() != _ROUTE_EDIT or type(request["channel"]) is not int:
        raise ValueError("expected a MIDI channel, destination, and previous assignment")

    channel = channel_index(request["channel"])
    target, expected = _target(request["track"]), _target(request["expected"])
    # The daemon serializes client commands. Check the owner before changing it;
    # route() releases held notes and replaces the owner without an unrouted gap.
    current = host.channel_map.get(channel)
    if current != expected:
        view = _view(host, scan_ports=False)
        view["conflict"] = f"Channel {channel + 1} changed. Review its current assignment before applying."
        return view
    if target != current:
        if target is None:
            host.unroute(channel)
        else:
            host.route(channel, target)
    view = _view(host, scan_ports=False)
    view["message"] = f"Channel {channel + 1} " + (f"assigned to Track {target + 1}." if target is not None
                                                     else "unassigned.")
    return view
