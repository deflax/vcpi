"""Output-owner track facade with cached snapshots and deadline-bound RPCs."""

from __future__ import annotations

import multiprocessing as mp
import os
import tempfile
import threading
import time
from collections import deque
from contextlib import ExitStack

from vcpi.audio_state import apply_deck_status
from vcpi.deck_bank import encode_deck_message
from vcpi.models import InstrumentTrack, NUM_TRACKS
from vcpi.state_transport import encode_native_message, receive_frame

from .protocol import FrameExchange, FrameTransferError, SLOW_OPERATIONS, _SpawnFd
from .track_owner import _track_owner
from .track_protocol import (
    CONTROL_LIMIT, PARAMETER_TIMEOUT, RENDER_TIMEOUT, REQUEST_TIMEOUT,
    SHUTDOWN_TIMEOUT, STARTUP_TIMEOUT, STATE_LIMIT, TrackProcessError,
    _LOAD_OPERATIONS, _REMOTE_ERRORS, _encode,
)


class TrackWorker:
    """Cached track facade; RPC/cleanup are owner-main-thread operations only."""

    def __init__(self, sample_rate, buffer_size, track_index, operation, arguments,
                 *, wait_hook=None):
        if sample_rate <= 0 or buffer_size <= 0:
            raise ValueError("sample rate and buffer size must be positive")
        if not isinstance(track_index, int) or not 0 <= track_index < NUM_TRACKS:
            raise ValueError("track index out of range")
        if operation not in _LOAD_OPERATIONS:
            raise ValueError(f"unknown track load operation: {operation}")
        arguments = dict(arguments)
        if arguments.pop("track_index", track_index) != track_index:
            raise ValueError("load targets a different track")
        # Check message size before spawning or allocating process resources.
        startup = {"operation": operation, "arguments": arguments}
        initial_data = (encode_deck_message(startup, CONTROL_LIMIT)
                        if operation == "load_deck" else None)
        if initial_data is None:
            _encode(startup, CONTROL_LIMIT)
        self.sample_rate = sample_rate
        self.buffer_size = buffer_size
        self.track_index = track_index
        self.track = None
        self.result = None
        self.misses = 0
        self.failure = None
        self.realtime = {}
        self._main_thread = threading.get_ident()
        self._wait_hook = wait_hook
        self._progress = 0
        self._progress_time = None
        self._latest_status = deque(maxlen=1)
        self._closed = False
        self._rpc_active = False
        context = mp.get_context("spawn")
        from .backend import require_native

        with ExitStack() as setup:
            descriptor, self.transport_path = tempfile.mkstemp(prefix="vcpi-track-", suffix=".mmap")
            self.transport = None
            self._transport_linked = True
            setup.callback(self._release_transport)
            os.close(descriptor)
            self.transport = require_native().Transport(self.transport_path, buffer_size, True)

            def pipe(duplex):
                ends = context.Pipe(duplex=duplex)
                for connection in ends:
                    setup.callback(connection.close)
                return ends

            self._control, child_control = pipe(True)
            child_lifeline, self._lifeline = pipe(False)
            self._status, child_status = pipe(False) if operation == "load_deck" else (None, None)
            self._process = context.Process(
                target=_track_owner,
                args=(sample_rate, buffer_size, track_index, operation,
                      {} if operation == "load_deck" else arguments,
                      self.transport_path, child_control, child_lifeline,
                      _SpawnFd(), child_status),
                name=f"vcpi-track-{track_index + 1}", daemon=False,
            )
            self._io_thread = FrameExchange(self._control, CONTROL_LIMIT, STATE_LIMIT,
                                            f"vcpi-track-io-{track_index + 1}")
            self._status_thread = None
            self._process.start()
            setup.pop_all()  # From here, shutdown must reap the child before unmapping.
        try:
            child_control.close()
            child_lifeline.close()
            self._io_thread.start()
            if child_status is not None:
                child_status.close()  # A dead writer must produce EOF even mid-frame.
                self._status_thread = threading.Thread(target=self._read_status,
                                                       name=f"vcpi-track-status-{track_index + 1}",
                                                       daemon=True)
                self._status_thread.start()
            reply = self._exchange(initial_data, STARTUP_TIMEOUT, wait_hook)
            self._accept(reply)
            # Startup acknowledges that the child mapped the file. Neither
            # owner needs its name again, even if a worker fails mid-session.
            os.unlink(self.transport_path)
            self._transport_linked = False
            self.result = reply.get("result")
        except BaseException:
            child_control.close()
            child_lifeline.close()
            if child_status is not None:
                child_status.close()
            self.shutdown()
            raise

    @property
    def pid(self):
        return self._process.pid

    def _assert_main(self):
        if threading.get_ident() != self._main_thread:
            raise RuntimeError("track RPC/cleanup must run on the owner main thread")

    def _exchange(self, data, timeout, wait_hook):
        try:
            return self._io_thread.exchange(data, time.monotonic() + timeout,
                                            native_state=True, wait_hook=wait_hook)
        except FrameTransferError as error:
            self.failure = self.failure or f"track control failed: {error}"
            self._stop_process()
            raise TrackProcessError(self.failure) from error
        except BaseException:
            self.failure = self.failure or "track control interrupted"
            self._stop_process()
            raise

    def _accept(self, reply):
        if not reply.get("ok"):
            message = reply.get("error", "track operation failed")
            if reply.get("fatal"):
                self.failure = self.failure or message
                self._stop_process()
                raise TrackProcessError(message)
            raise _REMOTE_ERRORS.get(reply.get("error_type"), RuntimeError)(message)
        state = reply.get("state")
        if state is not None:
            if self.track is None:
                self.track = InstrumentTrack(**state)
                self.track.render_owner = self
            else:
                # Gain, routing, generation and mute/solo are mixer-owned.
                self.track.plugin = state["plugin"]
                if "effects" in state:
                    self.track.effects = state["effects"]
                self.track.name = state["name"]
                self.track.path = state["path"]
                self.track.deck = state.get("deck", {})
        for update in reply.get("updates", ()):
            if update[0] != "parameter":
                continue
            _, index, fx_index, name, value, raw, display = update
            if index != self.track_index or self.track is None:
                continue
            plugin = (self.track.plugin if fx_index is None
                      else self.track.effects[fx_index])
            if plugin is not None:
                plugin.values[name] = value
                descriptor = plugin.parameters.get(name)
                if descriptor is not None:
                    if raw is not None:
                        descriptor.raw_value = raw
                    descriptor.string_value = str(value) if display is None else display
        if reply.get("deck") is not None:
            apply_deck_status(self.track, reply["deck"])

    def request(self, operation, *, wait_hook=None, admit_plugin=None, **arguments):
        self._assert_main()
        if self._closed or self.failure is not None:
            raise TrackProcessError(self.failure or "track process is shut down")
        if self._rpc_active:
            raise RuntimeError("track requests cannot be nested")
        message = {"operation": operation, "arguments": arguments}
        if admit_plugin is not None:
            message["stage_plugin"] = True
        data = (encode_native_message(message, CONTROL_LIMIT)
                if operation == "load_plugin_state" else
                encode_deck_message(message, CONTROL_LIMIT)
                if operation == "update_deck_catalog" else _encode(message, CONTROL_LIMIT))
        timeout = REQUEST_TIMEOUT if operation in SLOW_OPERATIONS else PARAMETER_TIMEOUT
        self._rpc_active = True
        try:
            reply = self._exchange(data, timeout,
                                   self._wait_hook if wait_hook is None else wait_hook)
            if "proposed_plugin" in reply:
                proposal = reply["proposed_plugin"]
                commit = False
                try:
                    admit_plugin(proposal)
                    commit = True
                finally:
                    # Rejection must finish rollback before the next request.
                    # No updates can overtake the exact snapshot just admitted.
                    rollback = not commit and operation == "load_plugin_state"
                    reply = self._exchange(_encode(commit, CONTROL_LIMIT),
                                           timeout if rollback else PARAMETER_TIMEOUT, None)
                    self._accept(reply)
                if operation == "load_effect":
                    self.track.effects.append(proposal)
                elif (fx_index := arguments.get("fx_index")) is None:
                    self.track.plugin = proposal
                else:
                    self.track.effects[fx_index] = proposal
                return reply
            self._accept(reply)
            return reply
        finally:
            self._rpc_active = False
            self._progress_time = None

    def _read_status(self):
        # A readable pipe may contain only a header. Publish complete, decoded
        # snapshots to the dispatcher; never make it wait on this child's I/O.
        with self._status:
            try:
                while True:
                    self._latest_status.append(receive_frame(
                        self._status, CONTROL_LIMIT, native_state=True))
            except Exception as error:
                self._latest_status.append(error)

    def poll_deck_status(self):
        """Drain the bounded latest-status channel without a control RPC."""
        try:
            latest = self._latest_status.pop()
        except IndexError:
            return None
        if isinstance(latest, Exception):
            self.failure = self.failure or f"track status channel failed: {latest}"
            self._stop_process()
            return None
        if latest.get("status_time", 0) > self.track.deck.get("status_time", 0):
            apply_deck_status(self.track, latest)
        else:
            latest = None
        return latest

    def poll_failure(self):
        """Detect local exit/stall and reap failed children outside the callback."""
        self._assert_main()
        if self._closed:
            return self.failure
        if self.failure is None and self._process.exitcode is not None:
            self.failure = f"track process exited (code {self._process.exitcode})"
        now = time.monotonic()
        stats = self.transport.stats()
        progress = int(stats["progress"])
        self.misses = int(stats["misses"])
        self.realtime = stats["realtime"]
        if stats.get("failure"):
            self.failure = self.failure or str(stats["failure"])
        # Startup, idle time and control RPCs aren't render stalls. Start
        # timing only once we actually observe an unanswered block.
        if self._rpc_active or int(stats["sequence"]) <= int(stats["submitted"]):
            self._progress_time = None
        elif self._progress_time is None or progress != self._progress:
            self._progress = progress
            self._progress_time = now
        elif self.failure is None and now - self._progress_time > RENDER_TIMEOUT:
            self.failure = "track rendering stalled"
        if self.failure is not None:
            self._stop_process()
        return self.failure

    def _stop_process(self):
        if self.failure is not None and not self._closed:
            # Silence even a ready previous block before waiting for cleanup.
            # Keep the strip attached for solo; the transport keeps the first
            # failure (including a native render or MIDI admission failure).
            self.transport.set_failure(self.failure)
        process = self._process
        if process.pid is None:
            return
        if process.is_alive():
            process.terminate()
        process.join(SHUTDOWN_TIMEOUT)
        if process.is_alive():
            process.kill()
            process.join(SHUTDOWN_TIMEOUT)

    def shutdown(self):
        """Bounded idempotent cleanup, never callable from the audio callback."""
        self._assert_main()
        if self._closed:
            return
        self._closed = True  # Caller must detach from native Engine first.
        if (self._process.pid is not None and self._process.is_alive()
                and self.failure is None and not self._rpc_active):
            try:
                data = _encode({"operation": "shutdown", "arguments": {}}, CONTROL_LIMIT)
                self._exchange(data, SHUTDOWN_TIMEOUT, None)
            except TrackProcessError:
                pass
            self._process.join(SHUTDOWN_TIMEOUT)
        self._stop_process()
        self._lifeline.close()
        self._io_thread.stop()
        self._control.close()
        if self._status_thread is not None and self._status_thread.is_alive():
            self._status_thread.join(SHUTDOWN_TIMEOUT)
        if self._status is not None:
            self._status.close()
        if self._io_thread.is_alive():
            self._io_thread.join(SHUTDOWN_TIMEOUT)
        self._release_transport()
        if self.track is not None and self.track.render_owner is self:
            # Retired tracks must not retain a worker/track reference cycle.
            self.track.render_owner = None

    def _release_transport(self):
        if hasattr(self.transport, "close"):
            self.transport.close()
        self.transport = None
        if self._transport_linked:
            try:
                os.unlink(self.transport_path)
            except FileNotFoundError:
                pass
