"""Per-track IPC limits, message encoding, and terminal errors."""

from __future__ import annotations

import pickle

MIDI_CAPACITY = 4096
MIDI_MESSAGE_LIMIT = 1024
CONTROL_LIMIT = 64 * 1024
PARAMETER_BATCH_LIMIT = 64
STATE_LIMIT = 16 * 1024 * 1024
# Large native lifecycle work; ordinary gestures, clocks and snapshots use
# the shorter track deadline so a wedged worker is isolated before its caller.
REQUEST_TIMEOUT = 90.0
STARTUP_TIMEOUT = REQUEST_TIMEOUT
PARAMETER_TIMEOUT = 5.0
RENDER_TIMEOUT = 2.0
SHUTDOWN_TIMEOUT = 0.5
_REMOTE_ERRORS = {cls.__name__: cls for cls in (
    ValueError, TypeError, IndexError, KeyError, FileNotFoundError,
    PermissionError, RuntimeError,
)}
_LOAD_OPERATIONS = frozenset((
    "restore_patch", "load_vcv", "load_vcv_patch",
    "load_pd", "load_pd_patch", "load_deck",
))


class TrackProcessError(RuntimeError):
    """A terminal failure confined to a track, not the output device owner."""


def _encode(value, limit):
    data = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > limit:
        raise TrackProcessError(f"track protocol message exceeds {limit} bytes")
    return data
