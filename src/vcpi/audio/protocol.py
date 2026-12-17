"""Bounded audio-owner messages, limits, and remote errors."""

from __future__ import annotations

from multiprocessing.reduction import DupFd
import pickle
import queue
import threading
import time

from vcpi.models import NUM_TRACKS
from vcpi.native_output import output_destination
from vcpi.state_transport import receive_frame, send_frame

from .track_protocol import PARAMETER_TIMEOUT, REQUEST_TIMEOUT, SHUTDOWN_TIMEOUT

# Nine output/callback health fields, then the master and three per-track meter banks.
MASTER_PEAK_INDEX = 9
TRACK_PEAKS_OFFSET = MASTER_PEAK_INDEX + 1
CUE_PEAKS_OFFSET = TRACK_PEAKS_OFFSET + NUM_TRACKS
DIRECT_PEAKS_OFFSET = CUE_PEAKS_OFFSET + NUM_TRACKS
HEALTH_SIZE = DIRECT_PEAKS_OFFSET + NUM_TRACKS
SILENT_TRACK_PEAKS = (0.0,) * NUM_TRACKS

INPUT_CAPACITY = 4096
INPUT_BARRIER_TIMEOUT = 5.0
CONTROL_LIMIT = 64 * 1024
STATE_LIMIT = 16 * 1024 * 1024
INPUT_LIMIT = 16 * 1024
UPDATE_LIMIT = 64 * 1024
CALLBACK_STALL_TIMEOUT = 2.0
OWNER_SHUTDOWN_TIMEOUT = 10.0
LIFECYCLE_OPERATIONS = frozenset({
    "restore_patch", "remove_instrument", "load_effect",
    "remove_effect", "load_vcv", "load_vcv_patch", "load_pd", "load_pd_patch", "load_deck",
})
# Lifecycle/catalog work can call a long native operation. Every other track
# command, including queued deck gestures and clocks, has a short local deadline.
SLOW_OPERATIONS = LIFECYCLE_OPERATIONS | {
    "start_audio", "sort_deck", "update_deck_catalog", "load_plugin_state",
}
OWNER_STARTUP_TIMEOUT = REQUEST_TIMEOUT + 30


def owner_timeout(operation, block_period_ms):
    # The dispatcher yields between gestures. One may already be in flight,
    # and the last one started inside the barrier can finish past its budget.
    # Both may require terminating and then killing an unresponsive worker.
    gesture = PARAMETER_TIMEOUT + 2 * SHUTDOWN_TIMEOUT
    # Allow for callback waits during dispatch, the ordering barrier and
    # the operation itself. Native controls allow two negotiated periods.
    period = block_period_ms / 1000
    if operation == "shutdown":
        return OWNER_SHUTDOWN_TIMEOUT + (NUM_TRACKS + 8) * period
    dispatch_margin = 2 * gesture + INPUT_BARRIER_TIMEOUT + 5 + 8 * period
    if operation in {"sync_state", "set_log_level"}:
        return NUM_TRACKS * (PARAMETER_TIMEOUT + 2 * period) + dispatch_margin
    return (REQUEST_TIMEOUT if operation in SLOW_OPERATIONS else PARAMETER_TIMEOUT) + dispatch_margin


REMOTE_ERRORS = {
    cls.__name__: cls for cls in
    (ValueError, TypeError, IndexError, KeyError, FileNotFoundError,
     PermissionError, RuntimeError, BufferError, TimeoutError)
}


class AudioProcessError(RuntimeError):
    """The audio owner is unavailable; no command was silently accepted."""


def _encode(message, limit):
    data = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > limit:
        raise BufferError(f"audio protocol message exceeds {limit} bytes")
    return data


class _SpawnFd:
    """Pass the FD at spawn, not through an outstanding resource-sharer ticket.

    A driver child may be killed before Python can redeem such a ticket.
    """

    def __init__(self, fd=None):
        self.fd = fd

    def __reduce__(self):
        handle = output_destination() if self.fd is None else DupFd(self.fd)
        return _SpawnFd, (handle,)

    def detach(self):
        return self.fd.detach()


class FrameTransferError(RuntimeError):
    """Pipe or deadline failure, distinct from an exception in owner dispatch."""


class FrameExchange(threading.Thread):
    """Single-flight pipe I/O; only this helper can block on partial frames."""

    def __init__(self, connection, request_limit, reply_limit, name):
        super().__init__(name=name, daemon=True)
        self._connection = connection
        self._request_limit = request_limit
        self._reply_limit = reply_limit
        self._jobs = queue.SimpleQueue()

    def run(self):
        while (job := self._jobs.get()) is not None:
            data, native_state, done, outcome = job
            try:
                if data is not None:
                    send_frame(self._connection, data, self._request_limit)
                outcome.append(receive_frame(
                    self._connection, self._reply_limit, native_state=native_state))
            except Exception as error:
                outcome.append(error)
            finally:
                done.set()
                # Do not retain potentially large native chunks between jobs.
                del job, data, outcome

    def exchange(self, data, deadline, *, native_state=False, wait_hook=None):
        done, outcome = threading.Event(), []
        self._jobs.put((data, native_state, done, outcome))
        # A wait hook can itself wait on a long output period. Do not time
        # out a complete worker response on returning from that hook.
        while not done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FrameTransferError("control transfer timed out")
            if done.wait(remaining if wait_hook is None else min(0.001, remaining)):
                break
            if wait_hook is not None:
                wait_hook()
        result = outcome[0]
        if isinstance(result, Exception):
            raise FrameTransferError(str(result)) from result
        return result

    def stop(self):
        # If blocked in I/O, reaping the peer releases the current job first.
        self._jobs.put(None)
