"""Bounded multipart control frames for plugin state and resolved deck catalogs.

Ordinary RPC frames retain their existing limits. State capture/load has a
separate finite native-state allowance; deck construction validates its own
smaller catalog budget before reusing framing. Each pipe frame stays bounded.
"""

import io
import pickle
from dataclasses import replace

NATIVE_STATE_LIMIT = 128 * 1024 * 1024
NATIVE_MESSAGE_LIMIT = 512 * 1024 * 1024
_PART_LIMIT = 64 * 1024
_MULTIPART = "vcpi-native-state-v1"


def validate_native_state(state):
    if not isinstance(state, bytes):
        raise TypeError("native plugin state must be bytes")
    if not state:
        raise ValueError("native plugin state is empty")
    if len(state) > NATIVE_STATE_LIMIT:
        raise ValueError(f"native plugin state exceeds {NATIVE_STATE_LIMIT} bytes")
    return state


class NativeStateBudget:
    """Charge opaque chunks as they arrive, before capturing the next plugin."""

    def __init__(self, remaining=None):
        self.remaining = (NATIVE_MESSAGE_LIMIT if remaining is None
                          else min(remaining, NATIVE_MESSAGE_LIMIT))

    def add_state(self, state):
        self.remaining -= len(validate_native_state(state))
        # A nonempty envelope must still fit, even before counting its metadata.
        if self.remaining <= 0:
            raise ValueError(f"native state message exceeds {NATIVE_MESSAGE_LIMIT} bytes")

    def add_plugin(self, plugin):
        if plugin.native_state is not None:
            self.add_state(plugin.native_state)


class _BoundedWriter:
    """Count metadata without retaining it; bound the final pickle including framing."""

    def __init__(self, limit, label, output=None):
        self.limit = limit
        self.label = label
        self.output = output
        self.size = 0

    def write(self, data):
        self.size += len(data)
        if self.size > self.limit:
            raise ValueError(f"native state {self.label} exceeds {self.limit} bytes")
        if self.output is not None:
            self.output.write(data)


def validate_native_message(message, ordinary_limit):
    """Keep native bytes separate from the ordinary metadata safety budget."""
    budget = NativeStateBudget()
    metadata = dict(message)
    if message.get("operation") == "load_plugin_state":
        arguments = dict(message["arguments"])
        budget.add_state(arguments["state"])
        arguments["state"] = None
        metadata["arguments"] = arguments
    elif "state" in message:
        state = dict(message["state"])

        def strip(plugin):
            if plugin.native_state is None:
                return plugin
            budget.add_plugin(plugin)
            return replace(plugin, native_state=None)

        # Track-owner replies contain one track record, audio-owner replies all.
        def track_record(record):
            if record is None:
                return None
            return {**record, "plugin": strip(record["plugin"]),
                    "effects": [strip(effect) for effect in record["effects"]]}

        if "tracks" in state:
            state["tracks"] = [track_record(record) for record in state["tracks"]]
            state["master_effects"] = [strip(effect) for effect in state["master_effects"]]
        else:
            state = track_record(state)
        metadata["state"] = state
    else:
        raise ValueError("native state transfer requires an explicit capture/load envelope")
    counter = _BoundedWriter(ordinary_limit, "metadata")
    pickle.dump(metadata, counter, protocol=pickle.HIGHEST_PROTOCOL)
    if counter.size > budget.remaining:
        raise ValueError(f"native state message exceeds {NATIVE_MESSAGE_LIMIT} bytes")


def encode_native_message(message, ordinary_limit):
    validate_native_message(message, ordinary_limit)
    buffer = io.BytesIO()
    writer = _BoundedWriter(NATIVE_MESSAGE_LIMIT, "message", buffer)
    pickle.dump(message, writer, protocol=pickle.HIGHEST_PROTOCOL)
    return buffer.getvalue()


def send_frame(connection, data, ordinary_limit):
    if len(data) <= ordinary_limit:
        connection.send_bytes(data)
        return
    if len(data) > NATIVE_MESSAGE_LIMIT:
        raise ValueError(f"native state message exceeds {NATIVE_MESSAGE_LIMIT} bytes")
    connection.send_bytes(pickle.dumps((_MULTIPART, len(data))))
    view = memoryview(data)
    for start in range(0, len(data), _PART_LIMIT):
        connection.send_bytes(view[start:start + _PART_LIMIT])


def receive_frame(connection, ordinary_limit, *, native_state=False):
    data = connection.recv_bytes(ordinary_limit)
    message = pickle.loads(data)
    if not (isinstance(message, tuple) and len(message) == 2
            and message[0] == _MULTIPART):
        return message
    size = message[1]
    if not native_state:
        raise ValueError("native state multipart frame is not permitted here")
    if type(size) is not int or not ordinary_limit < size <= NATIVE_MESSAGE_LIMIT:
        raise ValueError("invalid native state multipart size")
    # Allocate once, only on a control thread, with a strict aggregate bound.
    payload = bytearray(size)
    position = 0
    while position < size:
        part = connection.recv_bytes(min(_PART_LIMIT, size - position))
        if not part:
            raise ValueError("empty native state multipart frame")
        payload[position:position + len(part)] = part
        position += len(part)
    return pickle.loads(payload)
