"""Headphone monitoring on the primary stream or an isolated second device."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
import multiprocessing as mp
import os
from pathlib import Path
import signal
import tempfile
import threading
from typing import Literal

from vcpi.native_output import native_output
from .protocol import _SpawnFd
from .routes import AudioRoute

logger = logging.getLogger(__name__)
_START_TIMEOUT = 5.0
_STALL_TIMEOUT = 3.0
_MESSAGE_LIMIT = 500  # Below POSIX PIPE_BUF, including the multiprocessing frame header.
_CATALOG_LIMIT = 1024 * 1024

@dataclass(frozen=True)
class CueStatus:
    route: AudioRoute | None = None
    armed: bool = False
    level: float = 0.1
    mix: float = 0.0
    error: str | None = None
    preferred_route: AudioRoute | None = None
    preferred_armed: bool = False


DEFAULT_CUE_STATUS = CueStatus()


def _parent_watch(paths):
    # Independent of the stream: a wedged driver must not orphan the cue when
    # the daemon dies. The spawn parent sentinel also works off the main thread.
    parent = mp.parent_process()
    assert parent is not None
    parent.join()
    try:
        for path in paths:
            Path(path).unlink(missing_ok=True)
        for directory in {Path(path).parent for path in paths}:
            try:
                directory.rmdir()
            except OSError:
                pass  # Another device may still own buffers in this directory.
    finally:
        os._exit(1)


def _cue_child(path, rate, frames, route, reports, stop, destination, capture=()):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    paths = (path,) if isinstance(path, str) else tuple(item[0] for item in path)
    capture_paths = tuple(item[0] for item in capture)
    threading.Thread(target=_parent_watch, args=(paths + capture_paths,), daemon=True).start()
    try:
        with native_output("cue", destination):
            from .backend import require_native

            native = require_native()
            output = None
            try:
                if isinstance(path, str):
                    output = native.CueOutput(native.CueBuffer(path, frames, False), rate, frames)
                    output.start(-1, route.name, route.channels, route.hostapi_name)
                else:
                    buses = [(native.CueBuffer(item, frames, False), pair) for item, pair in path]
                    inputs = [(native.CueBuffer(item, frames, False), pair) for item, pair in capture]
                    output = native.MultiOutput(buses, rate, frames, inputs)
                    output.start(-1, route.name, route.hostapi_name)
                for item in paths:
                    Path(item).unlink(missing_ok=True)
                previous = 0
                announced = False
                while True:
                    stats = output.stats()
                    if not stats['active']:
                        raise RuntimeError(f"{route.name}: device disconnected or stream stopped")
                    if not announced:
                        reports.send_bytes(b'\0' + str(stats['block_period_ms']).encode('ascii'))
                        announced = True
                    if stats['callbacks'] != previous:
                        previous = stats['callbacks']
                        reports.send_bytes(b'')  # Ready/heartbeat only on real device progress.
                    if stop.poll(0.2):
                        break
            except Exception as error:
                # Report before attempting any potentially slow native teardown.
                _report_error(reports, error)
            finally:
                if output is not None:
                    output.stop()
    except Exception as error:
        _report_error(reports, error)
    finally:
        reports.close()
        stop.close()


def _report_error(pipe, error):
    message = str(error) or type(error).__name__
    try:
        pipe.send_bytes(message[:_MESSAGE_LIMIT].encode('utf-8', 'replace')[:_MESSAGE_LIMIT])
    except OSError:
        pass  # Parent has closed the endpoint.


def _reap(process):
    process.join(0.5)
    if process.is_alive():
        process.kill()
        process.join(1.0)
    if not process.is_alive():
        process.close()


def _probe_child(result_fd, destination):
    # Discovery may block inside PortAudio with the GIL held. Even if the
    # requesting daemon dies, the OS deadline terminates the probe.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(int(_START_TIMEOUT) + 2)
    with os.fdopen(result_fd.detach(), 'wb') as result:
        try:
            with native_output('audio devices', destination):
                from .backend import discover_devices

                data = json.dumps(discover_devices()).encode()
                if len(data) > _CATALOG_LIMIT:
                    raise ValueError('audio device catalog exceeds size limit')
        except Exception as error:
            data = json.dumps(str(error)[:_MESSAGE_LIMIT] or type(error).__name__).encode()
        result.write(data)


def _probe_devices():
    ctx = mp.get_context('spawn')
    # Anonymous: if either process dies there is no leftover result path.
    with tempfile.TemporaryFile() as result:
        process = ctx.Process(target=_probe_child, args=(_SpawnFd(result.fileno()), _SpawnFd()),
                              name='vcpi-audio-devices')
        process.start()
        try:
            process.join(_START_TIMEOUT)
            if process.exitcode is None:
                raise RuntimeError('audio device discovery timed out')
            if process.exitcode != 0:
                raise RuntimeError('audio device discovery process exited')
            result.seek(0)
            if os.fstat(result.fileno()).st_size > _CATALOG_LIMIT:
                raise ValueError('audio device catalog exceeds size limit')
            catalog = json.load(result)
            if isinstance(catalog, str):
                raise RuntimeError(catalog)
            return catalog
        finally:
            _reap(process)


class _CueProcess:
    """A lifeline and a one-way pipe carrying bounded progress/error reports."""

    def __init__(self, path, rate, frames, route, capture=()):
        ctx = mp.get_context('spawn')
        self.reports, writer = ctx.Pipe(duplex=False)
        reader, self.stop = ctx.Pipe(duplex=False)
        args = (path, rate, frames, route, writer, reader, _SpawnFd())
        self.process = ctx.Process(target=_cue_child, name='vcpi-device-io',
                                   args=(*args, capture) if capture else args)
        try:
            self.process.start()
        finally:
            reader.close()
            writer.close()
            if self.process.pid is None:
                self.stop.close()
                self.reports.close()
        try:
            # Opening and receiving the first callback are separate deadlines.
            # A negotiated long period is not evidence that the driver hung.
            startup = 'cue output did not start in time'
            period = self._report(max(_START_TIMEOUT, 2 * frames / rate), startup)
            self.stall_timeout = max(_STALL_TIMEOUT, 2 * float(period) / 1000)
            self._report(max(_START_TIMEOUT, self.stall_timeout), startup)
        except BaseException:
            self.close()
            self.reports.close()
            raise

    def _report(self, timeout, timeout_message):
        if not self.reports.poll(timeout):
            raise RuntimeError(timeout_message)
        try:
            message = self.reports.recv_bytes(_MESSAGE_LIMIT)
        except EOFError as error:
            raise RuntimeError('cue process exited') from error
        if message.startswith(b'\0'):
            return message[1:]
        if message:
            raise RuntimeError(message.decode('utf-8', 'replace'))

    def close(self):
        self.stop.close()  # EOF requests graceful shutdown.
        _reap(self.process)


class HeadphoneCue:
    def __init__(self, engine, focus, *, on_integrated_failure=None):
        self._engine = engine
        self._focus = focus
        self._on_integrated_failure = on_integrated_failure
        self._lifecycle = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = DEFAULT_CUE_STATUS
        self._worker = None

    def snapshot(self) -> CueStatus:
        return self._state  # Immutable; readers never take a lifecycle or routing lock.

    def open(self, route, *, integrated, armed):
        with self._lifecycle:
            if self._worker is not None:
                self._close_locked()  # A failed worker may still be awaiting its watchdog.
            if integrated:
                with self._state_lock:
                    self._activate_locked(route, armed)
            else:
                self._open_worker(route, armed)

    def _activate_locked(self, route, armed):
        self._route_locked(replace(self._state, route=route, error=None, armed=armed,
                                   preferred_route=route, preferred_armed=armed))
        if self._state.error:
            raise RuntimeError(self._state.error)

    def _open_worker(self, route, armed):
        # The native owner exclusively creates this path; the reader
        # opens it only after attachment succeeds.
        with tempfile.TemporaryDirectory(prefix='vcpi-cue-') as directory:
            path = str(Path(directory) / 'ring')
            self._engine.attach_cue(path)
            try:
                worker = _CueProcess(path, self._engine.sample_rate, self._engine.buffer_size,
                                     route)
                with self._state_lock:
                    self._worker = worker
                    self._activate_locked(route, armed)
                threading.Thread(target=self._watch, args=(worker,), name='vcpi-cue-watch',
                                 daemon=True).start()
            except BaseException as error:
                if self._worker is not None:
                    self._worker.reports.close()
                    self._close_locked(str(error))
                else:
                    with self._state_lock:
                        self._state = replace(self._state, error=str(error))
                    self._engine.attach_cue(None)
                raise

    def _watch(self, worker):
        try:
            while True:
                worker._report(worker.stall_timeout, 'cue device callbacks stalled')
        except (RuntimeError, OSError) as error:
            failure = str(error)
        finally:
            worker.reports.close()
        with self._lifecycle:
            if self._worker is not worker:
                return  # A deliberate stop/replacement already retired it.
            failure = self._state.error or failure
            self._close_locked(failure)
        logger.warning('[Cue] %s', failure)

    def _close_locked(self, error=None, *, forget=False):
        with self._state_lock:
            state = self._state
            worker, self._worker = self._worker, None
            self._state = replace(
                state, route=None, armed=False, error=error,
                preferred_route=None if forget else state.preferred_route,
                preferred_armed=False if forget else state.preferred_armed)
        if worker is not None:
            try:
                if state.armed:
                    try:
                        self._engine.enqueue_cue(-1, state.level, state.mix)
                    except (BufferError, RuntimeError):
                        pass  # Closing the sink and detaching also disarms.
                worker.close()
            finally:
                # Detach clears the route and the ring. An unavailable master
                # must not prevent reaping the secondary output (or vice versa).
                try:
                    self._engine.attach_cue(None)
                except RuntimeError:
                    logger.warning('[Cue] Could not detach from output owner', exc_info=True)
        elif state.route is not None:
            self._engine.disarm_cue()

    def stop(self, *, forget=True):
        """Retire the route; an explicit stop also clears its saved preference."""
        with self._lifecycle:
            self._close_locked(forget=forget)

    def _route_locked(self, state):
        try:
            index = self._focus.snapshot()[0] if state.armed else -1
            self._engine.enqueue_cue(index, state.level, state.mix)
        except (BufferError, RuntimeError) as error:
            # A missed disarm/focus must never leave the old track audible.
            # Revoke the live route under the state lock, before any reopen.
            failed = replace(state, route=None, armed=False, error=str(error))
            self._state = failed
            if self._worker is not None:
                self._worker.stop.close()
            else:
                self._engine.disarm_cue()
                if self._on_integrated_failure is not None:
                    threading.Thread(target=self._on_integrated_failure, args=(failed,),
                                     name='vcpi-cue-retire', daemon=True).start()
            return
        self._state = state

    def arm(self, enabled: bool):
        with self._state_lock:
            state = self._state
            if state.route is None:
                raise ValueError('cue output is not open')
            self._route_locked(replace(state, armed=enabled, preferred_armed=enabled))

    def set_level(self, level: float):
        self._set_knob("level", level)

    def set_mix(self, mix: float):
        self._set_knob("mix", mix)

    def update_preference(self, route):
        """Update saved route metadata without reopening or changing focus/arm state."""
        with self._state_lock:
            state = self._state
            active = route if state.route is not None else None
            self._state = replace(state, preferred_route=route, route=active)

    def restore_settings(self, *, level, mix, route, armed, error=None):
        """Record controls and the desired route while the outputs are paused."""
        with self._state_lock:
            self._state = CueStatus(level=level, mix=mix, preferred_route=route,
                                    preferred_armed=armed, error=error)

    def adjust(self, name: Literal["level", "mix"], delta: float):
        """Adjust a relative control without opening or arming the output."""
        self._set_knob(name, delta, relative=True)

    def _set_knob(self, name, value, *, relative=False):
        if not relative and not 0 <= value <= 1:
            raise ValueError(f'cue {name} must be between 0 and 1')
        with self._state_lock:
            state = self._state
            if state.route is None:
                if relative:
                    return
                raise ValueError('cue output is not open')
            current = getattr(state, name)
            if relative:
                value = round(max(0.0, min(1.0, current + value)), 6)
            if value == current:
                return
            self._apply_settings_locked(replace(state, **{name: value}))

    def _apply_settings_locked(self, state):
        if state.armed:
            self._route_locked(state)
        else:
            self._state = state

    def follow_focus(self):
        with self._state_lock:
            if self._state.armed:
                self._route_locked(self._state)
