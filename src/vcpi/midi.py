"""Low-level MIDI input/output port wrappers (python-rtmidi)."""

from __future__ import annotations

from contextlib import contextmanager
import logging
import math
import re
from threading import Condition, Event, Thread
from time import monotonic
from typing import Callable, Optional

from vcpi.deps import HAS_RTMIDI, rtmidi

logger = logging.getLogger(__name__)

_BATCH_LIMIT = 1024
_MAX_TIMESTAMP_LAG = 0.5  # A larger persistent lag costs BeatStep clock authority.
_RESUME_DRAIN_TIMEOUT = 0.25  # Seconds per retained input during session restore.
_DRAINING = object()


def _port_names(port):
    return (port.get_port_name(i) for i in range(port.get_port_count()))


def resolve_midi_index(names, name, direction, *, restoring=False):
    """Resolve one endpoint; only saved ALSA names may ignore a volatile client number."""
    if not isinstance(name, str) or not name:
        raise ValueError(f"Expected a MIDI {direction} port name")
    suffix = re.search(r" \d+:(\d+)\Z", name) if restoring else None
    pattern = (re.compile(re.escape(name[:suffix.start()]) + r" \d+:" + suffix[1])
               if suffix else None)
    match = None
    for index, candidate in enumerate(names):
        if (pattern.fullmatch(candidate) if pattern else candidate == name):
            if match is not None:
                raise ValueError(f"Ambiguous MIDI {direction} port {name!r}")
            match = index
    if match is None:
        raise ValueError(f"MIDI {direction} port {name!r} not found")
    return match


def _open_named_port(port, name, direction):
    # Resolve on the actual handle that will open the port. Never reuse an
    # index from discovery, another handle, a saved session, or user input.
    index = resolve_midi_index(_port_names(port), name, direction)
    port.open_port(index)
    if port.get_port_name(index) != name:
        raise RuntimeError(f"MIDI {direction} ports changed while opening {name!r}")


def list_midi_input_ports() -> list[str]:
    if not HAS_RTMIDI:
        return []
    midi_in = rtmidi.MidiIn()
    try:
        return list(_port_names(midi_in))
    finally:
        midi_in.delete()


def list_midi_output_ports() -> list[str]:
    if not HAS_RTMIDI:
        return []
    midi_out = rtmidi.MidiOut()
    try:
        return list(_port_names(midi_out))
    finally:
        midi_out.delete()


def _clock_batch(port, first, previous, opened):
    """Date a queued burst in the monotonic epoch, including non-clock events."""
    events = []
    span = 0.0
    # Bound one drain even if an endpoint is continuously flooded.
    while len(events) < _BATCH_LIMIT and (event := port.get_message()) is not None:
        delta = event[1]
        if math.isfinite(delta) and delta >= 0:
            span += delta
        events.append(event)
    now = monotonic()
    delta = first[1]
    # The first delta has no epoch. Backdate the first batch from its end;
    # thereafter follow hardware intervals, never future-date an event.
    timestamp = max(opened, now - span)
    if previous is not None:
        if math.isfinite(delta) and delta >= 0:
            # Missing events can leave the delta stream behind indefinitely.
            # Only a drained queue gives us an end time; move the whole batch
            # together so valid intervals inside a burst remain intact.
            predicted = previous + delta
            if len(events) == _BATCH_LIMIT or timestamp - predicted <= _MAX_TIMESTAMP_LAG:
                timestamp = min(timestamp, predicted)
        timestamp = max(previous, timestamp)
    yield first, timestamp
    for event in events:
        delta = event[1]
        if math.isfinite(delta) and delta >= 0:
            timestamp = min(now, timestamp + delta)
        yield event, timestamp


class MidiInPort:
    """Open one hardware or virtual MIDI input port and dispatch callbacks."""

    def __init__(self, *, receive_clock: bool = False, receive_sysex: bool = False,
                 timestamped: bool = False):
        self._port = None
        self._name: Optional[str] = None
        self._receive_clock = receive_clock
        self._receive_sysex = receive_sysex
        self._timestamped = receive_clock or timestamped
        self._stop = Event()
        self._reader: Optional[Thread] = None
        self._dispatch_lock = Condition()
        self._dispatch_epoch = object()

    @staticmethod
    def list_ports() -> list[str]:
        return list_midi_input_ports()

    def open_input_port(self, name: str, callback: Callable) -> str:
        self.close()
        if not HAS_RTMIDI:
            raise RuntimeError("python-rtmidi not installed")
        port = rtmidi.MidiIn()
        try:
            if self._receive_clock or self._receive_sysex:
                port.ignore_types(timing=not self._receive_clock, sysex=not self._receive_sysex)
            opened = monotonic()
            _open_named_port(port, name, "input")
        except Exception:
            port.delete()
            raise
        self._port, self._name = port, name
        self._start_reader(callback, opened)
        return name

    def open_virtual_input_port(self, name: str, callback: Callable) -> str:
        self.close()
        if not HAS_RTMIDI:
            raise RuntimeError("python-rtmidi not installed")
        self._port = rtmidi.MidiIn()
        if self._receive_clock or self._receive_sysex:
            self._port.ignore_types(timing=not self._receive_clock,
                                    sysex=not self._receive_sysex)
        opened = monotonic()
        self._port.open_virtual_port(name)
        self._name = name
        self._start_reader(callback, opened)
        return str(self._name)

    @contextmanager
    def suspend_dispatch(self):
        # Drain the current callback, but don't hold its lock across a close:
        # the owner may join this reader while retiring the old session.
        with self._dispatch_lock:
            resume = self._dispatch_epoch is not None
            self._dispatch_epoch = None
        try:
            yield
        finally:
            if resume:
                with self._dispatch_lock:
                    if self.is_open:
                        self._dispatch_epoch = _DRAINING
                        if not self._dispatch_lock.wait_for(
                            lambda: self._dispatch_epoch is not _DRAINING, timeout=_RESUME_DRAIN_TIMEOUT
                        ):
                            # No safe boundary between sessions. Fail this reader
                            # rather than replaying old input or blocking restore.
                            # The port owner joins it outside the dispatch lock.
                            self._stop.set()
                            logger.warning("MIDI input %r did not drain; stopping reader", self._name)
                    else:
                        self._dispatch_epoch = object()

    def _finish_drain(self):
        with self._dispatch_lock:
            if self._dispatch_epoch is _DRAINING:
                self._dispatch_epoch = object()
                self._dispatch_lock.notify_all()

    def _start_reader(self, callback: Callable, opened):
        # python-rtmidi closes a port with the GIL held. ALSA joins its
        # native reader there, so a native callback waiting for the GIL
        # can deadlock close. Poll RtMidi's queue from a Python thread instead.
        port = self._port
        self._stop.clear()

        def dispatch(epoch, *args):
            with self._dispatch_lock:
                if epoch is None or epoch is not self._dispatch_epoch:
                    return
                try:
                    callback(*args)
                except Exception:
                    logger.exception("MIDI input callback failed")

        def read():
            previous = None  # Each open starts a new RtMidi delta stream.
            while not self._stop.is_set():
                # A clock batch captured before suspension must not cross it.
                epoch = self._dispatch_epoch
                event = port.get_message()
                if event is not None and (epoch is None or epoch is _DRAINING):
                    continue
                if event is None:
                    # The empty poll must have started *after* resume was
                    # requested; an earlier poll could miss suspended input.
                    if epoch is _DRAINING:
                        previous = None
                        self._finish_drain()
                        continue
                    self._stop.wait(0.001)
                    continue
                if self._timestamped:
                    for item, previous in _clock_batch(port, event, previous, opened):
                        if self._stop.is_set():
                            break
                        dispatch(epoch, item, previous)
                else:
                    dispatch(epoch, event)

        def run():
            try:
                read()
            except Exception:
                # Only the owner can join this thread and release controller holds.
                self._stop.set()
                logger.exception("MIDI input reader failed for %r", self._name)
            finally:
                self._finish_drain()  # A close or read failure also ends a pending drain.

        self._reader = Thread(target=run, name="vcpi-midi-input", daemon=True)
        self._reader.start()

    def close(self):
        if self._reader is not None:
            self._stop.set()
            self._reader.join()
            self._reader = None
        if self._port is not None:
            port = self._port
            self._port = None
            self._name = None
            try:
                port.close_port()
            finally:
                port.delete()

    @property
    def reader_failed(self) -> bool:
        return self._port is not None and self._stop.is_set()

    @property
    def is_open(self) -> bool:
        return self._port is not None and not self._stop.is_set()

    @property
    def name(self) -> Optional[str]:
        return self._name if self.is_open else None


class MidiOutPort:
    """Open one hardware or virtual MIDI output port and send bytes."""

    def __init__(self):
        self._port = None
        self._name: Optional[str] = None

    @staticmethod
    def list_ports() -> list[str]:
        return list_midi_output_ports()

    def open_output_port(self, name: str) -> str:
        self.close()
        if not HAS_RTMIDI:
            raise RuntimeError("python-rtmidi not installed")
        port = rtmidi.MidiOut()
        try:
            _open_named_port(port, name, "output")
        except Exception:
            port.delete()
            raise
        self._port, self._name = port, name
        return name

    def open_virtual_output_port(self, name: str) -> str:
        self.close()
        if not HAS_RTMIDI:
            raise RuntimeError("python-rtmidi not installed")
        self._port = rtmidi.MidiOut()
        self._port.open_virtual_port(name)
        self._name = name
        return str(self._name)

    def send(self, data: list[int]):
        if self._port is None:
            raise RuntimeError("MIDI output port is not open")
        self._port.send_message(data)

    def close(self):
        if self._port is not None:
            port = self._port
            self._port = None
            self._name = None
            try:
                port.close_port()
            finally:
                port.delete()

    @property
    def is_open(self) -> bool:
        return self._port is not None

    @property
    def name(self) -> Optional[str]:
        return self._name
