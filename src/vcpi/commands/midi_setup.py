"""Generic MIDI setup, controller routing and per-client input monitoring."""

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
_CONTROLLER_EDIT = {"controller", "direction", "port", "expected"}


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


def _controller_view(host: "VcpiCore", key: str) -> dict[str, object]:
    view = build_controller_snapshot(host, key)
    ports, errors = {}, {}
    for role in (("input",) if view["led"] is None else ("input", "output")):
        ports[role], errors[role] = host.midi.controller_port_options(key, role)
    view["ports"], view["discovery_errors"] = ports, errors
    return view


def _controller_request(host: "VcpiCore", request: dict) -> dict[str, object]:
    key = request["controller"]
    if request.keys() == {"controller"}:
        return build_controller_snapshot(host, key)
    if request.keys() == {"controller", "scan"} and request["scan"] is True:
        return _controller_view(host, key)
    if request.keys() != _CONTROLLER_EDIT:
        raise ValueError("expected a controller port scan or edit")
    direction, port, expected = request["direction"], request["port"], request["expected"]
    if direction not in ("input", "output"):
        raise ValueError("choose a MIDI input or LED output")
    if port is not None and (not isinstance(port, str) or not port):
        raise ValueError("choose a MIDI port or Off")
    if (not isinstance(expected, dict) or expected.keys() != {"port", "preferred"}
            or any(value is not None and not isinstance(value, str) for value in expected.values())
            or expected["port"] == "" or (expected["preferred"] == "" and key != "beatstep")):
        raise ValueError("expected the previous controller port and saved selection")

    applied = host.midi.set_controller_port(key, direction, port, expected)
    view = _controller_view(host, key)
    label = f"{view['title']} " + ("input" if direction == "input" else "LED output")
    if not applied:
        view["conflict"] = f"{label} changed. Review its current assignment before applying."
    else:
        view["message"] = f"{label} off." if port is None else f"{label} connected to {port}."
    return view


def midi_setup_request(host: "VcpiCore", payload: str, client_id: str) -> dict[str, object]:
    request = json.loads(payload)
    if request == {}:
        return _view(host, scan_ports=True)
    if not isinstance(request, dict):
        raise ValueError("expected a MIDI port or channel edit")
    if "monitor" in request:
        return midi_monitor_request(host.midi.monitor, request, client_id)
    if "controller" in request:
        return _controller_request(host, request)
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
