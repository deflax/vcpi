"""Per-client MIDI Monitor requests within MIDI Setup."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vcpi.controllers.midi_monitor import MidiMonitor


def midi_monitor_request(monitor: "MidiMonitor", payload_dict: dict, client_id: str) -> dict[str, object]:
    if not isinstance(payload_dict, dict):
        raise ValueError("expected a MIDI Monitor request")
    action = payload_dict.get("monitor")
    if action == "read" and payload_dict.keys() == {"monitor", "cursor"}:
        cursor = payload_dict["cursor"]
        if type(cursor) is not int or cursor < 0:
            raise ValueError("expected a nonnegative MIDI Monitor cursor")
        return monitor.read(client_id, cursor)
    if payload_dict.keys() != {"monitor"}:
        raise ValueError("expected a MIDI Monitor action")
    if action == "open":
        cursor = monitor.open(client_id)
    elif action == "clear":
        cursor = monitor.clear(client_id)
    elif action == "close":
        cursor = monitor.close(client_id)
    else:
        raise ValueError("expected MIDI Monitor open, read, clear or close")
    return {"cursor": cursor, "events": [], "lost": 0}
