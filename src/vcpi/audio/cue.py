"""Optional headphone output. Only its spawned process opens the second device."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
import multiprocessing as mp
from multiprocessing.reduction import DupFd
import os
from pathlib import Path
import re
import signal
import tempfile
import threading
from typing import Literal

from vcpi.native_output import native_output, output_destination

logger = logging.getLogger(__name__)
_START_TIMEOUT = 5.0
_STALL_TIMEOUT = 3.0
_MESSAGE_LIMIT = 500  # Below POSIX PIPE_BUF, including the multiprocessing frame header.
_CATALOG_LIMIT = 1024 * 1024
_ROUTE_ALIASES = frozenset(('default', 'sysdefault', 'dmix', 'pulse', 'pipewire', 'jack'))
_ALSA_HW = re.compile(r'\s*\(hw:(\d+(?:,\d+)*)\)\s*$', re.IGNORECASE)


def _named_endpoint(name):
    return bool(name) and name.casefold().partition(':')[0].strip() not in _ROUTE_ALIASES


def _same_endpoint(left, right):
    left, right = left.casefold().strip(), right.casefold().strip()
    a, b = _ALSA_HW.search(left), _ALSA_HW.search(right)
    if a and b and a.group(1) == b.group(1):
        return True
    return (left[:a.start()] if a else left) == (right[:b.start()] if b else right)


def _device_error(engine, device, same_catalog):
    """Validate cached identities only; opening the cue must never probe the master."""
    if not engine.running:
        return 'start master audio before opening a cue device'
    if engine.audio_output_index is None or not _named_endpoint(engine.audio_output_name):
        return 'select the physical master device, not a default or server alias'
    if not _named_endpoint(device['name']):
        return 'select the physical headphone device, not a default or server alias'
    if ((same_catalog and device['index'] == engine.audio_output_index)
            or _same_endpoint(device['name'], engine.audio_output_name)):
        return 'cue and master must use different audio devices'
    if device['max_output_channels'] < 2:
        return 'cue device needs at least two output channels'
    return None


@dataclass(frozen=True)
class CueStatus:
    index: int | None = None
    name: str | None = None
    armed: bool = False
    level: float = 0.1
    mix: float = 0.0
    error: str | None = None
    # Remember the requested route even while the master or cue is unavailable.
    preferred_device: str | None = None
    preferred_armed: bool = False


DEFAULT_CUE_STATUS = CueStatus()


def _parent_watch(path):
    # Independent of the stream: a wedged driver must not orphan the cue when
    # the daemon dies. The spawn parent sentinel also works off the main thread.
    parent = mp.parent_process()
    assert parent is not None
    parent.join()
    try:
        Path(path).unlink(missing_ok=True)
        try:
            Path(path).parent.rmdir()
        except FileNotFoundError:
            pass
    finally:
        os._exit(1)


def _cue_child(path, rate, frames, index, name, reports, stop, destination):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    threading.Thread(target=_parent_watch, args=(path,), daemon=True).start()
    try:
        with native_output("cue", destination):
            from vcpi.audio_deps import require_native

            native = require_native()
            buffer = native.CueBuffer(path, frames, False)
            # Both owners now have a mapping; even SIGKILL leaves no temp file.
            Path(path).unlink(missing_ok=True)
            output = native.CueOutput(buffer, rate, frames)
            try:
                output.start(index, name)
                previous = 0
                while True:
                    stats = output.stats()
                    if not stats['active']:
                        raise RuntimeError("cue device disconnected or stream stopped")
                    if stats['callbacks'] != previous:
                        previous = stats['callbacks']
                        reports.send_bytes(b'')  # Ready/heartbeat only on real device progress.
                    if stop.poll(0.2):
                        break
            except Exception as error:
                # Report before attempting any potentially slow native teardown.
                _report_error(reports, error)
            finally:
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
            with native_output('cue devices', destination):
                from .owner import _discover_devices

                devices = [{key: entry[key] for key in ('index', 'name', 'max_output_channels')}
                           for entry in _discover_devices()]
                data = json.dumps(devices).encode()
                if len(data) > _CATALOG_LIMIT:
                    raise ValueError('cue device catalog exceeds size limit')
        except Exception as error:
            data = json.dumps(str(error)[:_MESSAGE_LIMIT] or type(error).__name__).encode()
        result.write(data)


def _probe_devices():
    ctx = mp.get_context('spawn')
    # Anonymous: if either process dies there is no leftover result path.
    with tempfile.TemporaryFile() as result:
        process = ctx.Process(target=_probe_child, args=(_SpawnFd(result.fileno()), _SpawnFd()),
                              name='vcpi-cue-devices')
        process.start()
        try:
            process.join(_START_TIMEOUT)
            if process.exitcode is None:
                raise RuntimeError('cue device discovery timed out')
            if process.exitcode != 0:
                raise RuntimeError('cue device discovery process exited')
            result.seek(0)
            if os.fstat(result.fileno()).st_size > _CATALOG_LIMIT:
                raise ValueError('cue device catalog exceeds size limit')
            catalog = json.load(result)
            if isinstance(catalog, str):
                raise RuntimeError(catalog)
            return catalog
        finally:
            _reap(process)


class _CueProcess:
    """A lifeline and a one-way pipe carrying bounded progress/error reports."""

    def __init__(self, path, rate, frames, index, name):
        ctx = mp.get_context('spawn')
        self.reports, writer = ctx.Pipe(duplex=False)
        reader, self.stop = ctx.Pipe(duplex=False)
        self.process = ctx.Process(target=_cue_child, name='vcpi-cue-output', args=(
            path, rate, frames, index, name, writer, reader, _SpawnFd()))
        try:
            self.process.start()
        finally:
            reader.close()
            writer.close()
            if self.process.pid is None:
                self.stop.close()
                self.reports.close()
        try:
            self.heartbeat(_START_TIMEOUT, 'cue output did not start in time')
        except BaseException:
            self.close()
            self.reports.close()
            raise

    def heartbeat(self, timeout, timeout_message):
        if not self.reports.poll(timeout):
            raise RuntimeError(timeout_message)
        try:
            message = self.reports.recv_bytes(_MESSAGE_LIMIT)
        except EOFError as error:
            raise RuntimeError('cue process exited') from error
        if message:
            raise RuntimeError(message.decode('utf-8', 'replace'))

    def close(self):
        self.stop.close()  # EOF requests graceful shutdown.
        _reap(self.process)


class HeadphoneCue:
    def __init__(self, engine, focus):
        self._engine = engine
        self._focus = focus
        self._lifecycle = threading.Lock()
        self._probe_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = DEFAULT_CUE_STATUS
        self._catalog = None
        self._worker = None

    def snapshot(self) -> CueStatus:
        return self._state  # Immutable; readers never take a lifecycle or routing lock.

    def refresh_devices(self):
        if not self._probe_lock.acquire(blocking=False):
            raise RuntimeError('cue device discovery already in progress')
        try:
            self._catalog = _probe_devices()  # No master RPC, routing lock, or stream changes.
            return self._catalog
        finally:
            self._probe_lock.release()

    def device_choices(self):
        catalog = self._catalog
        devices = self._engine.audio_devices if catalog is None else catalog
        return ((dev, _device_error(self._engine, dev, catalog is None)) for dev in devices)

    def _device(self, selector: int | str, catalog=None):
        if not self._engine.running:
            raise ValueError('start master audio before opening a cue device')
        devices = self._engine.audio_devices if catalog is None else catalog
        key = 'index' if isinstance(selector, int) else 'name'
        matches = [dev for dev in devices if dev[key] == selector]
        if len(matches) != 1:
            raise ValueError(f'cue device {selector!r} is missing or ambiguous; see audio cue devices')
        device, = matches
        if reason := _device_error(self._engine, device, catalog is None):
            raise ValueError(reason)
        return device

    def start(self, selector):
        token = str(selector)
        with self._lifecycle:
            device = self._device(int(token) if token.isdecimal() else token, self._catalog)
            self._close_locked()
            self._open_locked(device, armed=True)

    def resume(self):
        """Try the saved name after a master start, using its new device catalog."""
        with self._lifecycle:
            state = self._state
            name = state.preferred_device
            if name is None:
                return
            try:
                self._open_locked(self._device(name), armed=state.preferred_armed)
            except (ValueError, RuntimeError, OSError) as exc:
                error = f"could not reopen {name!r}: {exc}"
                with self._state_lock:
                    self._state = replace(self._state, error=error)
                logger.warning('[Cue] %s', error)

    def _open_locked(self, device, *, armed):
        # The native owner exclusively creates this path; the reader
        # opens it only after attachment succeeds.
        with tempfile.TemporaryDirectory(prefix='vcpi-cue-') as directory:
            path = str(Path(directory) / 'ring')
            self._engine.attach_cue(path)
            try:
                name = device['name']
                index = device['index']
                worker = _CueProcess(path, self._engine.sample_rate, self._engine.buffer_size,
                                     index, name)
                with self._state_lock:
                    self._worker = worker
                    self._route_locked(replace(
                        self._state, index=index, name=name, armed=armed,
                        preferred_device=name, preferred_armed=armed))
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
                worker.heartbeat(_STALL_TIMEOUT, 'cue device callbacks stalled')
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
                state, index=None, name=None, armed=False, error=error,
                preferred_device=None if forget else state.preferred_device,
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

    def stop(self, *, forget=True):
        """Close the worker; only an explicit cue stop forgets the route."""
        with self._lifecycle:
            self._close_locked(forget=forget)

    def _route_locked(self, state):
        try:
            index = self._focus.snapshot()[0] if state.armed else -1
            self._engine.enqueue_cue(index, state.level, state.mix)
        except (BufferError, RuntimeError) as error:
            # A missed disarm/focus must never leave the old track audible.
            # Signal EOF; the watchdog does the blocking cleanup.
            self._state = replace(state, index=None, name=None, armed=False, error=str(error))
            self._worker.stop.close()
            return
        self._state = state

    def arm(self, enabled: bool):
        with self._state_lock:
            state = self._state
            if state.index is None:
                raise ValueError('cue output is not open')
            self._route_locked(replace(state, armed=enabled, preferred_armed=enabled))

    def set_level(self, level: float):
        self._set_knob("level", level)

    def set_mix(self, mix: float):
        self._set_knob("mix", mix)

    def restore_settings(self, *, level: float, mix: float, device: str | None, armed: bool):
        """Replace the preferred route without opening it before the master."""
        with self._lifecycle:
            self._close_locked()
            with self._state_lock:
                self._state = CueStatus(level=level, mix=mix, preferred_device=device,
                                        preferred_armed=armed)

    def adjust(self, name: Literal["level", "mix"], delta: float):
        """Adjust a relative control without opening or arming the output."""
        self._set_knob(name, delta, relative=True)

    def _set_knob(self, name, value, *, relative=False):
        if not relative and not 0 <= value <= 1:
            raise ValueError(f'cue {name} must be between 0 and 1')
        with self._state_lock:
            state = self._state
            if state.index is None:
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
