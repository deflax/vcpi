"""Short-lived history of parsed generic MIDI input and its route at receipt."""

from collections import deque
from itertools import islice
from threading import Lock
from typing import NamedTuple


class _Event(NamedTuple):
    id: int
    port: str
    channel: int
    kind: str
    number: int | None
    value: int
    track: int | None
    empty: bool


class MidiMonitor:
    """Share one ring across readers, with an independent start point per viewer."""

    def __init__(self):
        self._lock = Lock()
        self._events: deque[_Event] = deque(maxlen=128)
        self._cursor = 0
        self._floors: dict[str, int] = {}

    @property
    def active(self) -> bool:
        # Callback fast path only. Recheck under the lock before appending.
        return bool(self._floors)

    def open(self, client_id: str) -> int:
        with self._lock:
            self._floors[client_id] = self._cursor
            return self._cursor

    def clear(self, client_id: str) -> int:
        with self._lock:
            if client_id in self._floors:
                self._floors[client_id] = self._cursor
            return self._cursor

    def close(self, client_id: str) -> int:
        with self._lock:
            self._floors.pop(client_id, None)
            if not self._floors:
                self._events.clear()
            return self._cursor

    def record(self, port: str, msg, track_index: int | None, *, empty: bool) -> None:
        kind = msg.type
        if kind in ("note_on", "note_off"):
            number, value = msg.note, msg.velocity
        elif kind == "control_change":
            number, value = msg.control, msg.value
        elif kind == "pitchwheel":
            number, value = None, msg.pitch
        elif kind == "aftertouch":
            number, value = None, msg.value
        else:
            return

        channel = msg.channel + 1
        track = track_index + 1 if track_index is not None else None
        with self._lock:
            if not self._floors:
                return
            self._cursor += 1
            self._events.append(_Event(self._cursor, port, channel, kind, number, value, track, empty))

    def read(self, client_id: str, cursor: int) -> dict[str, object]:
        with self._lock:
            if client_id not in self._floors:
                raise ValueError("MIDI Monitor is not open")
            current = self._cursor
            if cursor > current:
                raise ValueError("MIDI Monitor cursor is ahead of the latest event")
            pending = current - max(cursor, self._floors[client_id])
            # Take only the new tail; the ring may have wrapped since the last poll.
            batch = list(islice(reversed(self._events), pending)) if pending else ()
        return {"cursor": current, "events": [event._asdict() for event in reversed(batch)],
                "lost": pending - len(batch)}
