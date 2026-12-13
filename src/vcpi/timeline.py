"""One transport and beat clock shared by sequencers, decks and controllers.

MIDI clock is 24 pulses per quarter note. A rolling, outlier-checked estimate
must settle before automatic acquisition; clock loss freewheels at the last
accepted tempo rather than masquerading as Stop. Source acquisition is deferred
to the next local bar, except explicit transport/position commands.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
import math
import statistics
import threading
import time

from vcpi.link import LinkSync, validate_bpm


@dataclass(frozen=True)
class TimelineSnapshot:
    bpm: float
    beat: float
    time: float
    running: bool
    revision: int
    position_confirmed: bool
    source: str
    active_source: str
    status: str
    reset_revision: int
    stop_revision: int
    link_peers: int | None  # None when Link is disabled.


class MusicalTimeline:
    SOURCES = ("auto", "internal", "link", "beatstep")
    BAR = 4.0
    CLOCK_WINDOW = 24
    CLOCK_MINIMUM = 12
    CLOCK_TEMPO_SMOOTH_SECONDS = 0.55
    CLOCK_TEMPO_STEP_SECONDS = 0.12
    CLOCK_PHASE_SMOOTH_SECONDS = 0.25
    CLOCK_ACTIVITY_BPM = 2.0  # Ignore filtered BeatStep jitter between meaningful tempo changes.

    def __init__(self, link: LinkSync, *, clock=None):
        self.link = link
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self.on_clock_activity: Callable[[], None] | None = None
        self._bpm = validate_bpm(link.bpm)
        self._beat = 0.0
        self._time = self._clock()
        self._phase_beat = 0.0
        self._phase_time = self._time
        self._phase_offset = 0.0
        self._running = True
        self._revision = 0
        self._reset_revision = 0
        self._stop_revision = 0
        self._confirmed = True
        self._source = "auto"
        self._active = "internal"
        self._pending = None
        self._midi_holdover = False
        self._tempo_taps = deque(maxlen=5)  # Four most recent tap intervals.
        self._intervals = deque(maxlen=self.CLOCK_WINDOW)
        self._last_pulse = None
        self._midi_bpm = self._bpm
        self._activity_midi_bpm = self._midi_bpm
        self._midi_beat = 0.0
        self._midi_time = self._time
        # Stop saves the transport cursor, not the incoming 24 PPQN phase.
        self._midi_stopped_beat: float | None = None
        self._midi_confirmed = False
        # A local anchor advances until the first tick. A MIDI position
        # identifies the first tick itself. None means count from the last tick.
        self._next_pulse: str | None = "local"
        self._stable = False
        self._link_playing = None
        self._link_offset = 0.0
        self._last_publish = -math.inf
        self._last_phase_publish = -math.inf
        self._publish_phase = False
        self._publish_transport = False
        self._link_was_enabled = link.enabled
        self._link_peers = link.num_peers if link.enabled else None
        self._cached = self._make_snapshot(self._time)

    def _position(self, now):
        return self._beat + ((now - self._time) * self._bpm / 60 if self._running else 0)

    def _phase_position(self, now):
        return self._phase_beat + (now - self._phase_time) * self._bpm / 60

    def _anchor(self, now, beat=None, bpm=None, *, phase=None):
        position = self._position(now) if beat is None else beat
        if phase is None:
            phase = beat + self._phase_offset if beat is not None and self._running else self._phase_position(now)
        elif self._running:
            self._phase_offset = phase - position
        self._phase_beat, self._phase_time = phase, now
        self._beat, self._time = position, now
        if bpm is not None:
            self._bpm = bpm

    def _midi_valid(self, now):
        return (self._stable and self._last_pulse is not None
                and now - self._last_pulse <= max(0.5, 8 * 60 / self._midi_bpm / 24))

    def _wanted(self, now):
        if self._source != "auto":
            if self._source == "beatstep" and not self._midi_valid(now):
                return "internal"
            if self._source == "link" and not self.link.enabled:
                return "internal"
            return self._source
        if self._midi_valid(now):
            return "beatstep"
        if self._link_peers:
            return "link"
        return "internal"

    def _midi_position(self, now):
        """Filtered clock phase, including pulses received during MIDI Stop."""
        return self._midi_beat + (now - self._midi_time) * self._midi_bpm / 60

    def _link_sample(self, now):
        bpm, beat, sampled = self.link.timeline()
        return bpm, beat + (now - sampled) * bpm / 60

    def _acquire(self, source, now):
        old = self._position(now)
        self._anchor(now)
        recovering = self._midi_holdover
        self._midi_holdover = (
            self._active == "beatstep" and source == "internal"
            and self._source in ("auto", "beatstep") and not self._midi_valid(now)
        )
        self._active = source
        self._tempo_taps.clear()
        self._pending = None
        if source == "beatstep":
            beat = self._midi_position(now)
            phase = beat
            # Continue may already have resumed the saved cursor. Keep deck
            # phase freewheeling until lock; Start and SPP clear the offset.
            if recovering and (not self._running or self._phase_offset):
                phase = self._phase_position(now)
                if not self._running:
                    # While stopped the pulses track phase, not the cursor.
                    self._midi_beat += phase - beat
            self._phase_offset = 0.0
            self._anchor(now, beat if self._running else old, self._midi_bpm, phase=phase)
            self._confirmed = self._midi_confirmed
            # Acquisition never implicitly starts or stops transport.
            self._publish_phase = True
            self._publish_transport = True
        elif source == "link":
            bpm, beat = self._link_sample(now)
            self._link_offset = 0.0
            self._anchor(now, beat if self._running else old, bpm, phase=beat)
            self._link_playing = self.link.playing
            self._confirmed = True
        if abs(self._beat - old) > 1e-6:
            self._revision += 1

    def _defer_acquisition(self, source, beat):
        self._pending = (source, (math.floor(beat / self.BAR) + 1) * self.BAR)

    def _set_running(self, running):
        if self._running and not running:
            self._stop_revision += 1
        self._running = running

    def _advance(self, now):
        if self.link.enabled and not self._link_was_enabled and self._active == "beatstep":
            self._publish_phase = self._publish_transport = True
        self._link_was_enabled = self.link.enabled
        self._link_peers = self.link.num_peers if self.link.enabled else None
        wanted = self._wanted(now)
        if wanted != self._active:
            lost = ((self._active == "beatstep" and not self._midi_valid(now))
                    or (self._active == "link" and not self.link.enabled))
            if wanted == "internal" or lost:
                self._acquire("internal", now)
            if wanted != self._active:
                if self._pending is None or self._pending[0] != wanted:
                    self._defer_acquisition(wanted, self._position(now))
                if not self._running or self._position(now) >= self._pending[1]:
                    self._acquire(wanted, now)
        else:
            self._pending = None
        if self._active == "beatstep" and self._midi_valid(now):
            # Follow the filtered pulse phase without running transport backward.
            expected = self._midi_position(now)
            if self._running:
                current = self._position(now)
                correction = max(-0.02, min(0.02, expected - current))
                self._anchor(now, max(self._beat, current + correction), self._midi_bpm)
            else:
                # MIDI ticks still track phase while the transport cursor is frozen.
                phase = self._phase_position(now)
                correction = max(-0.02, min(0.02, expected + self._phase_offset - phase))
                self._anchor(now, bpm=self._midi_bpm, phase=max(self._phase_beat, phase + correction))
            if self.link.enabled and (self._publish_phase or now - self._last_publish >= 0.25):
                phase = self._publish_phase
                # Re-align at most once per bar, and only for material drift.
                if not phase and now - self._last_phase_publish >= 240 / self._bpm:
                    peer_beat = self.link.timeline()[1]
                    phase = abs((peer_beat - self._phase_position(now) + 2) % 4 - 2) > 0.125
                self.link.publish(self._bpm, self._phase_position(now), self._running,
                                  phase=phase, transport=self._publish_transport)
                self._last_publish = now
                if phase:
                    self._last_phase_publish = now
                self._publish_phase = self._publish_transport = False
        elif self._active == "link":
            bpm, beat = self._link_sample(now)
            playing = self.link.playing
            transport_changed = (playing is not None and self._link_playing is not None
                                 and playing != self._link_playing)
            if transport_changed:
                self._anchor(now)
                self._set_running(playing)
                if playing:
                    self._link_offset = self._beat - beat
            self._link_playing = playing
            if self._running:
                target = beat + self._link_offset
                if abs(target - self._position(now)) > 0.25:
                    self._revision += 1
                self._anchor(now, target, bpm, phase=beat)
            else:
                self._anchor(now, bpm=bpm, phase=beat)
            return transport_changed
        return False

    def _make_snapshot(self, now):
        if self._active == "beatstep":
            status = "locked" if self._confirmed else "clock locked; position unconfirmed"
        elif self._midi_holdover:
            status = "holdover"
        elif self._source == "beatstep":
            status = "waiting for clock"
        else:
            status = self._active
        if self._pending:
            status += f"; acquiring {self._pending[0]} at bar"
        return TimelineSnapshot(self._bpm, self._position(now), now, self._running,
                                self._revision, self._confirmed, self._source,
                                self._active, status, self._reset_revision,
                                self._stop_revision, self._link_peers)

    def _cache_snapshot(self, now, *, activity=False):
        previous = self._cached
        current = self._cached = self._make_snapshot(now)
        observer = self.on_clock_activity
        if observer is None:
            self._activity_midi_bpm = self._midi_bpm  # Baseline if an observer is attached later.
        elif (
            activity or current.active_source != previous.active_source
            or (current.active_source == "link" and not math.isclose(current.bpm, previous.bpm))
            or (current.active_source == "beatstep"
                and abs(self._midi_bpm - self._activity_midi_bpm) >= self.CLOCK_ACTIVITY_BPM)
        ):
            self._activity_midi_bpm = self._midi_bpm
            observer()
        return current

    def snapshot(self):
        with self._lock:
            now = self._clock()
            transport_changed = self._advance(now)
            return self._cache_snapshot(now, activity=transport_changed)

    @property
    def cached_snapshot(self):
        return self._cached

    def timeline(self):
        sample = self.snapshot()
        return sample.bpm, sample.beat, sample.time

    def clock_timeline(self):
        """Continuous deck phase; transport Stop only freezes sequence position."""
        with self._lock:
            sample = self.snapshot()
            return sample.bpm, self._phase_position(sample.time), sample.time

    def link_seed(self) -> tuple[float, float, bool] | None:
        """Sample local timing before Link becomes eligible for acquisition."""
        with self._lock:
            sample = self.snapshot()
            if sample.active_source == "internal":
                return sample.bpm, self._phase_position(sample.time), sample.running
            return None  # BeatStep publishes its own timing once Link is enabled.

    @property
    def bpm(self):
        return self.snapshot().bpm

    @bpm.setter
    def bpm(self, value):
        value = validate_bpm(value)
        with self._lock:
            now = self._clock()
            self._advance(now)
            self._set_bpm(now, value)

    def restore_bpm(self, value):
        """Restore local timing without editing an existing Link session."""
        value = validate_bpm(value)
        with self._lock:
            now = self._clock()
            self._advance(now)
            if not self._link_peers:
                self._set_bpm(now, value)
            elif self._active == "internal":
                self._anchor(now, bpm=value)
                self._cache_snapshot(now, activity=True)

    def adjust_bpm(self, delta: float) -> None:
        """Adjust the shared tempo without overriding a BeatStep Pro clock."""
        with self._lock:
            now = self._clock()
            transport_changed = self._advance(now)
            if self._source != "beatstep" and self._active != "beatstep":
                value = max(0.1, round(self._bpm + delta, 6))
                if value != self._bpm:
                    self._set_bpm(now, value)
                    return
            self._cache_snapshot(now, activity=transport_changed)

    def tap_tempo(self, timestamp=None) -> None:
        """Set the local tempo from repeated taps without moving the beat grid."""
        with self._lock:
            now = self._clock()
            transport_changed = self._advance(now)
            if self._source in ("auto", "internal") and self._active == "internal":
                # Measure the taps at receipt, but change tempo at dispatch.
                tapped = now if timestamp is None else timestamp
                taps = self._tempo_taps
                if taps and tapped - taps[-1] > 2.0:
                    taps.clear()
                if not taps or tapped - taps[-1] >= 0.2:
                    taps.append(tapped)
                    if len(taps) > 1:
                        bpm = round(60 * (len(taps) - 1) / (tapped - taps[0]), 1)
                        if bpm != self._bpm:
                            # A local tap does not publish tempo to Link.
                            self._anchor(now, bpm=bpm)
                            self._cache_snapshot(now, activity=True)
                            return
            self._cache_snapshot(now, activity=transport_changed)

    def reset_tap_tempo(self) -> None:
        with self._lock:
            self._tempo_taps.clear()

    def _set_bpm(self, now, value):
        self._anchor(now, bpm=value)
        self.link.bpm = value
        self._cache_snapshot(now, activity=True)

    @property
    def running(self):
        return self.snapshot().running

    @property
    def revision(self):
        return self.snapshot().revision

    @property
    def position_confirmed(self):
        return self.snapshot().position_confirmed

    @property
    def source(self):
        return self._source

    @property
    def active_source(self):
        return self.snapshot().active_source

    @property
    def status(self):
        return self.snapshot().status

    def select_source(self, name):
        if name not in self.SOURCES:
            raise ValueError(f"clock source must be one of {', '.join(self.SOURCES)}")
        with self._lock:
            if name != self._source:
                self._tempo_taps.clear()
                self._midi_holdover = False
            self._source = name
            self._pending = None
            now = self._clock()
            self._advance(now)
            self._cache_snapshot(now, activity=True)

    def _transport(self, *, running=None, beat=None, midi=False, timestamp=None):
        now = self._clock() if timestamp is None else timestamp
        was_running = self._running
        self._anchor(now, beat)
        if midi and self._active == "link":
            self._active = "internal"
        if running is not None:
            self._set_running(running)
        if beat is not None:
            if self._pending is not None:
                self._defer_acquisition(self._pending[0], beat)
            self._revision += 1
            self._reset_revision += 1
            self._confirmed = True
            self._phase_beat, self._phase_time = beat, now
            self._phase_offset = 0.0
        elif running and not was_running:
            self._phase_offset = self._phase_position(now) - self._beat
        if not midi:
            self._midi_beat = self._beat
            self._phase_offset = self._phase_position(now) - self._midi_beat
            self._midi_stopped_beat = None if self._running else self._beat
            if beat is not None:
                self._midi_confirmed = True
            self._next_pulse = "local" if self._running else "position"
            self._midi_time = now
            if self._active == "link":
                self._link_offset = 0.0 if beat is not None else self._beat - self._link_sample(now)[1]
                self._link_playing = self._running
        # Link forces phase at publication, not at a queued Start/SPP's
        # hardware timestamp. Deck phase advances even while stopped.
        phase = self._phase_position(self._clock()) if beat is not None else self._beat
        self.link.publish(self._bpm, phase, self._running,
                          phase=beat is not None, transport=True)
        self._cache_snapshot(now, activity=True)

    def start(self):
        with self._lock:
            self._transport(running=True, beat=0.0)

    def stop(self):
        with self._lock:
            self._transport(running=False)

    def resume(self):
        with self._lock:
            self._transport(running=True)

    def align(self):
        """Declare the current instant to be beat one, without starting playback."""
        with self._lock:
            self._transport(beat=0.0)

    def mmc_play(self, timestamp=None):
        """MMC has no position. Resume only if a paired Start/Continue hasn't already done so."""
        with self._lock:
            if not self._running:
                self.midi_message([0xFB], timestamp)

    def midi_message(self, raw, timestamp=None):
        if not raw:
            return
        status = int(raw[0])
        if status not in (0xF8, 0xFA, 0xFB, 0xFC, 0xF2):
            return
        with self._lock:
            now = self._clock() if timestamp is None else float(timestamp)
            if not math.isfinite(now):
                return
            authority = self._source in ("auto", "beatstep")
            if status == 0xF8:
                was_stable = self._stable
                if self._last_pulse is not None:
                    interval = now - self._last_pulse
                    if interval <= 0:
                        return
                    if interval > max(0.5, 8 * 60 / self._midi_bpm / 24):
                        self._intervals.clear()
                        self._stable = False
                        # A gap can also precede the first handover. Preserve a
                        # fresh position awaiting its first tick, or the stopped
                        # cursor independently of the freewheeling pulse phase.
                        if self._next_pulse is None:
                            if self._midi_stopped_beat is not None:
                                self._midi_beat = self._phase_position(now)
                                self._next_pulse = "position"
                            else:
                                self._midi_confirmed = False
                                self._next_pulse = "local"
                    self._intervals.append(interval)
                    if len(self._intervals) >= self.CLOCK_MINIMUM:
                        median = statistics.median(self._intervals)
                        # Use a symmetric spread so a mix of old and new
                        # intervals is judged the same as the median crosses.
                        good = [x for x in self._intervals if abs(x - median) <= 0.2 * max(x, median)]
                        self._stable = len(good) >= len(self._intervals) * 0.8
                        if self._stable:
                            measured = validate_bpm(60 / (statistics.mean(good) * 24))
                            if was_stable:
                                delta = measured - self._midi_bpm
                                # A large shift in the beat-window estimate
                                # should not have to wait out the jitter filter.
                                smoothing = (self.CLOCK_TEMPO_STEP_SECONDS if abs(delta) >= 0.02 * self._midi_bpm
                                             else self.CLOCK_TEMPO_SMOOTH_SECONDS)
                                self._midi_bpm += delta * interval / (smoothing + interval)
                            else:
                                self._midi_bpm = measured
                phase_time = now
                if self._next_pulse == "local":
                    self._midi_beat = self._position(now)
                elif self._next_pulse is None:
                    self._midi_beat += 1 / 24
                    if was_stable and self._stable:
                        # Predict this tick from the last filtered arrival.
                        # Keep its beat count exact, but don't treat USB arrival
                        # jitter as a phase jump. Transport messages bypass this.
                        period = 60 / (self._midi_bpm * 24)
                        predicted = self._midi_time + period
                        weight = period / (self.CLOCK_PHASE_SMOOTH_SECONDS + period)
                        phase_time = predicted + (now - predicted) * weight
                self._next_pulse = None
                self._last_pulse = now
                self._midi_time = phase_time
                self.snapshot()
                return
            if status == 0xF2:
                if len(raw) < 3 or not 0 <= raw[1] < 128 or not 0 <= raw[2] < 128:
                    return
                self._midi_beat = (raw[1] | raw[2] << 7) / 4
                if self._midi_stopped_beat is not None:
                    self._midi_stopped_beat = self._midi_beat
                self._midi_confirmed = True
                self._next_pulse = "position"
                if authority:
                    self._transport(beat=self._midi_beat, midi=True, timestamp=now)
            elif status == 0xFA:
                self._midi_beat = 0.0
                self._midi_stopped_beat = None
                self._midi_confirmed = True
                self._next_pulse = "position"
                if authority:
                    self._transport(running=True, beat=0.0, midi=True, timestamp=now)
            elif status == 0xFC:
                if authority:
                    self._transport(running=False, midi=True, timestamp=now)
                    self._midi_stopped_beat = self._beat
                elif self._midi_stopped_beat is None:
                    self._midi_stopped_beat = self._midi_position(now)
                return  # Keep the last filtered pulse timestamp.
            else:
                # Link can stop transport without a MIDI Stop. In either case
                # an authoritative Continue resumes the cursor, not the clock
                # phase accumulated while stopped.
                if self._midi_stopped_beat is not None or (authority and not self._running):
                    self._midi_beat = self._position(now) if authority else self._midi_stopped_beat
                    self._midi_stopped_beat = None
                    self._next_pulse = "position"
                if authority:
                    self._transport(running=True, midi=True, timestamp=now)
            self._midi_time = now

    def disconnect_midi(self):
        """Lose clock authority, not transport: preserve beat and tempo."""
        with self._lock:
            self._stable = False
            self._intervals.clear()
            self._last_pulse = None
            self._midi_confirmed = False
            self._next_pulse = "local"
            self.snapshot()
