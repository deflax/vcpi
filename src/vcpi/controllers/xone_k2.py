"""Xone:K2 All Controls latching, red layer (AP8509, pp. 14–18)."""

import logging
from dataclasses import dataclass
from threading import RLock
from time import monotonic
from typing import Literal

from vcpi.controllers.bindings import ControlBinding, cached_value, input_availability, mixer_eq_from_cc
from vcpi.controllers.encoder import EncoderRequests
from vcpi.controllers.held_midi import DeckTarget
from vcpi.deck_bank import DECK_LOOP_SIZES, deck_loop_bars_label, playlist_by_bpm
from vcpi.midi import MidiInPort, MidiOutPort
from vcpi.models import MIXER_EQ_BANDS, is_deck_track, is_empty_loop

logger = logging.getLogger(__name__)

CHANNEL = 15
STRIPS = 4
GAIN_CCS = range(16, 20)
EQ_ROWS = tuple(zip((4, 8, 12), reversed(MIXER_EQ_BANDS)))
LOOP_NOTES = range(52, 56)
FOCUS_NOTES = range(40, 44)
PHASE_CC, SONG_CC, SONG_LOAD = 20, 21, 14
PHASE_RESET = 13
EXIT_SETUP = 15  # Bottom-right switch, red note D#0.
CLIP_HZ = 4.0
JOG_FAST_INTERVAL = 0.040
JOG_MEDIUM_INTERVAL = 0.080
PLAY, CUE_JUMP, CUE_SET, SYNC = 36, 37, 38, 39
NUDGE_DOWN, PHASE_CYCLE, NUDGE_UP = 24, 25, 26
PAD_ACTIONS = {PLAY: "play_toggle", CUE_JUMP: "cue_jump", CUE_SET: "cue_set", SYNC: "sync",
               NUDGE_DOWN: "nudge_down", PHASE_CYCLE: "phase_cycle", NUDGE_UP: "nudge_up"}
ENCODER_SHIFT = 31  # Grid L
PITCH_STEP = 0.1  # Percentage points per detent.
TEMPO_STEP = 0.1  # BPM per detent.
PAD_HOLD_DELAY = 0.6
SHIFT_TAP_TIME = 0.3
REWIND, JUMP_BACK, JUMP_FORWARD = 28, 29, 30
JUMP_BARS = {JUMP_BACK: -1, JUMP_FORWARD: 1}
PHRASE_ACTIONS = {33: "phrase_previous", 34: "phrase_next"}  # Grid F / G
JUMP_FLASH_PERIOD = 0.25
JUMP_REPEAT_DELAY = 0.35
JUMP_REPEAT_INTERVALS = (0.26, 0.20, 0.16)
PHONES_SHIFT = 27
HANDLED_NOTES = {*LOOP_NOTES, *FOCUS_NOTES, *PAD_ACTIONS, *JUMP_BARS, *PHRASE_ACTIONS,
                 REWIND, PHASE_RESET, SONG_LOAD, ENCODER_SHIFT, PHONES_SHIFT, EXIT_SETUP}
FEEDBACK_NOTES = (*LOOP_NOTES, PLAY, CUE_JUMP, SYNC, PHONES_SHIFT, ENCODER_SHIFT)


@dataclass(slots=True)
class _Flash:
    sampled_at: float
    first_on: bool
    phase: float = 0.0


@dataclass(slots=True)
class _DeckHold:
    target: DeckTarget
    revision: int

    def matches(self, index, revision, track, deck):
        return (index == self.target.index and revision == self.revision and deck is not None
                and track.worker_failure is None and self.target.matches(track))


@dataclass(slots=True)
class _PadHold(_DeckHold):
    due_at: float
    event_due_at: float

    def expired(self, now, released):
        # A queued release measures the physical hold. Polling, however, must
        # not fire between a backdated press and its still-queued release.
        return now >= (self.event_due_at if released else self.due_at)


@dataclass(slots=True)
class _JumpHold(_DeckHold):
    due_at: float
    note: int
    beats: int
    speed: int = 0


def _clamp_step(position, delta, count):
    return max(0, min(count - 1, position + delta))


def _deck(track):
    return track.deck if is_deck_track(track) and not is_empty_loop(track) else None


class XoneK2Controller:
    def __init__(self, engine, timeline, track_focus, screen_pages, cue=None):
        self._engine = engine
        self._timeline = timeline
        self._focus = track_focus
        self._pages = screen_pages
        self._cue = cue
        self._input = MidiInPort(timestamped=True)
        self._output = MidiOutPort()
        self._lock = RLock()
        self._leds = {}
        self._flashes: dict[int | None, _Flash] = {}
        self._jump_target: tuple[int, int, int] | None = None
        self._jump_flashes: dict[int, tuple[float, int]] = {}
        self._jump_hold: _JumpHold | None = None
        self._cue_hold: _PadHold | None = None
        self._grid_hold: _PadHold | None = None
        self._jog_target = None
        self._jog_elapsed = 0.0
        self._pressed = set()
        self._latched_shifts: set[int] = set()
        self._held_shifts: dict[int, float | None] = {}
        self._nudge_target: _DeckHold | None = None
        self._nudges: set[int] = set()
        self._faders = {}
        self._pending = EncoderRequests()
        self._browse = None

    @property
    def input_port_name(self):
        return self._input.name

    @property
    def output_port_name(self):
        return self._output.name

    def open_input(self, port_name):
        self.close_input()
        return self._input.open_input_port(port_name, self.on_midi)

    def open_output(self, port_name):
        with self._lock:
            self.close_output()
            name = self._output.open_output_port(port_name)
            self.refresh_leds()
            return name

    def close_input(self):
        # Joining the reader while holding the callback lock would deadlock.
        try:
            self._input.close()
        finally:
            self.release_input_holds()

    def release_input_holds(self):
        with self._lock:
            self._pressed.clear()
            self._timeline.reset_tap_tempo()
            self._faders.clear()
            self._jog_target = None
            self.clear_deck_holds()
            if self._latched_shifts or self._held_shifts:
                self._latched_shifts.clear()
                self._held_shifts.clear()
                self.refresh_leds()

    def close_output(self):
        with self._lock:
            try:
                for note, enabled in self._leds.items():
                    if enabled:
                        self._send_led(note, False)
            finally:
                self._leds.clear()
                self._flashes.clear()
                self._jump_flashes.clear()
                self._jump_target = None
                self._output.close()

    def _send_led(self, note, enabled):
        try:
            status = (0x90 if enabled else 0x80) | (CHANNEL - 1)
            self._output.send([status, note, 127])
        except RuntimeError:
            logger.debug("Xone:K2 LED output unavailable", exc_info=True)
            return False
        return True

    def _set_led(self, note, enabled):
        if self._leds.get(note) != enabled and self._send_led(note, enabled):
            self._leds[note] = enabled

    def _active_shift(self):
        for note in (PHONES_SHIFT, ENCODER_SHIFT):
            if note in self._held_shifts or note in self._latched_shifts:
                return note
        return None

    def _use_shift(self):
        shift = self._active_shift()
        if shift in self._held_shifts:
            self._held_shifts[shift] = None  # A chord never also latches on release.
        return shift

    def _warning_led(self, note, steady, hz, now):
        if not hz:
            self._flashes.pop(note, None)
            return steady
        flash = self._flashes.get(note)
        if flash is None:
            self._flashes[note] = _Flash(now, not steady)
            return not steady
        # Preserve phase when playback tempo or the end-warning rate changes.
        flash.phase = (flash.phase + (now - flash.sampled_at) * hz) % 1.0
        flash.sampled_at = now
        return flash.first_on == (flash.phase < 0.5)

    def _play_led(self, deck, now):
        playing = bool(deck and deck.get("play"))
        hz = 0.0
        if playing and (duration := deck.get("duration", 0)) > 0:
            position = deck.get("position", 0)
            if position >= 0.8 * duration:
                bpm = (deck.get("bpm") or 0) * deck.get("playback_speed", 1.0)
                hz = (bpm if bpm > 0 else 120.0) / 60.0
                if position >= 0.9 * duration:
                    hz *= 2.0
        return self._warning_led(PLAY, playing, hz, now)

    def _refresh_meter_leds(self, focused, tracks, now):
        clipping = self._engine.master_peak >= 1.0
        master = self._warning_led(None, False, CLIP_HZ if clipping else 0.0, now)
        for i, note in enumerate(FOCUS_NOTES):
            if clipping:
                self._set_led(note, master)
            else:
                strip_clips = tracks[i] is not None and self._engine.track_peak(i) >= 1.0
                self._set_led(note, self._warning_led(note, i == focused, CLIP_HZ if strip_clips else 0.0, now))

    def flash_jump(self, index: int, generation: int, beats: float):
        if abs(beats) not in (4, 16) or self.output_port_name is None:
            return
        with self._lock:
            focused, revision = self._focus.snapshot()
            track = self._engine.tracks[focused]
            if (self.output_port_name is None or focused != index
                    or track is None or track.generation != generation):
                return
            target = index, revision, generation
            if self._jump_target != target:
                self._jump_flashes.clear()
                self._jump_target = target
            now = monotonic()
            note = JUMP_BACK if beats < 0 else JUMP_FORWARD
            self._jump_flashes[note] = now, 1 if abs(beats) == 4 else 2
            self._refresh_jump_leds(focused, revision, track, now)

    def _refresh_jump_leds(self, focused, revision, track, now):
        if self._jump_target is not None and (
                track is None or self._jump_target != (focused, revision, track.generation)):
            self._jump_target = None
            self._jump_flashes.clear()
        for note in JUMP_BARS:
            enabled = False
            if (flash := self._jump_flashes.get(note)) is not None:
                started, pulses = flash
                elapsed = now - started
                if elapsed < pulses * JUMP_FLASH_PERIOD:
                    enabled = elapsed % JUMP_FLASH_PERIOD < JUMP_FLASH_PERIOD / 2
                else:
                    del self._jump_flashes[note]
            self._set_led(note, enabled)
        if not self._jump_flashes:
            self._jump_target = None

    def poll(self, clock_beat):
        if (self._jump_hold is None and self._cue_hold is None and self._grid_hold is None
                and self._nudge_target is None and self.output_port_name is None):
            return
        with self._lock:
            if self._input.reader_failed:
                # The port monitor may not retire this reader for seconds.
                self.release_input_holds()
            focused, revision = self._focus.snapshot()
            tracks = self._engine.tracks
            now = monotonic()
            track = tracks[focused]
            self._check_nudge(focused, revision, track)
            self._repeat_jump(focused, revision, track, now)
            self._finish_cue_hold(focused, revision, track, now)
            self._finish_grid_hold(focused, revision, track, now)
            if self.output_port_name is not None:
                self._set_led(EXIT_SETUP, clock_beat % 1.0 < 0.5)
                self._set_led(PLAY, self._play_led(_deck(track), now))
                self._refresh_meter_leds(focused, tracks, now)
                self._refresh_jump_leds(focused, revision, track, now)

    def _repeat_jump(self, focused, revision, track, now):
        hold = self._jump_hold
        if hold is None:
            return
        deck = _deck(track)
        if not hold.matches(focused, revision, track, deck):
            self._jump_hold = None
            return
        # Let the previous seek land instead of continually replacing it.
        if now < hold.due_at or deck.get("loading"):
            return
        self._jump(hold)
        hold.due_at = now + JUMP_REPEAT_INTERVALS[hold.speed]
        hold.speed = min(hold.speed + 1, len(JUMP_REPEAT_INTERVALS) - 1)

    def _jump(self, hold):
        hold.target.command(self._engine, "beat_jump", hold.beats)

    def _finish_cue_hold(self, focused, revision, track, now, *, released=False):
        hold = self._cue_hold
        if hold is None:
            return
        deck = _deck(track)
        if not hold.matches(focused, revision, track, deck) or self._switching_song(deck):
            self._cue_hold = None
            return
        clear = hold.expired(now, released)
        if clear or released:
            self._cue_hold = None
            action = "cue_clear" if clear else "cue_set"
            hold.target.command(self._engine, action)

    def _finish_grid_hold(self, focused, revision, track, now, *, released=False):
        hold = self._grid_hold
        if hold is None:
            return
        deck = _deck(track)
        if not hold.matches(focused, revision, track, deck) or self._switching_song(deck):
            self._grid_hold = None
            return
        if hold.expired(now, released):
            self._grid_hold = None
            if not deck.get("play") and not deck.get("loading") and deck.get("bpm"):
                hold.target.command(self._engine, "grid_cycle")
        elif released:
            self._grid_hold = None
            hold.target.command(self._engine, "phase_cycle")

    def refresh_leds(self, indices=None):
        if self.output_port_name is None and self._nudge_target is None:
            return
        with self._lock:
            focused, revision = self._focus.snapshot()
            tracks = self._engine.tracks
            track = tracks[focused]
            self._check_nudge(focused, revision, track)
            if self.output_port_name is None:
                return
            if indices is not None and focused not in indices and all(i >= STRIPS for i in indices):
                return
            deck = _deck(track)
            now = monotonic()
            self._refresh_meter_leds(focused, tracks, now)
            shift = self._active_shift()
            states = (*(_deck(tracks[i]) is not None and tracks[i].deck.get("loop_state", "off") != "off"
                        for i in range(STRIPS)),
                      self._play_led(deck, now), bool(deck and deck.get("cue_set")),
                      bool(deck and deck.get("sync")),
                      shift == PHONES_SHIFT, shift == ENCODER_SHIFT)
            for note, enabled in zip(FEEDBACK_NOTES, states):
                self._set_led(note, enabled)
            self._refresh_jump_leds(focused, revision, track, now)

    def on_midi(self, event, timestamp=None):
        raw, elapsed = event
        with self._lock:
            if self._jog_target is not None:
                # RtMidi supplies time since the previous message, even if we ignore it.
                self._jog_elapsed += elapsed
            if len(raw) != 3 or (raw[0] & 15) != CHANNEL - 1:
                return
            status, number, value = raw
            kind = status & 0xF0
            if kind == 0xB0:
                self._cc(number, value)
            elif kind in (0x80, 0x90) and number in HANDLED_NOTES:
                if kind == 0x90 and value:
                    if number not in self._pressed:
                        self._pressed.add(number)
                        self._press(number, timestamp)
                else:
                    self._pressed.discard(number)
                    self._release(number, timestamp)

    def _cc(self, cc, value):
        delta = value - 128 if value >= 64 else value
        if cc in (PHASE_CC, SONG_CC):
            if not delta:
                return
            shift = self._use_shift()
            if shift == PHONES_SHIFT:
                if self._cue is not None:
                    if cc == PHASE_CC:
                        self._cue.adjust("level", delta * 0.02)
                    else:
                        self._cue.adjust("mix", delta * 0.05)
                self._pages.activity("overview")
            elif shift == ENCODER_SHIFT:
                if cc == PHASE_CC:
                    self._pitch(delta)
                else:
                    self._timeline.adjust_bpm(delta * TEMPO_STEP)
            elif cc == PHASE_CC:
                self._jog(delta)
            else:
                self._song(delta)
            return
        tracks = self._engine.tracks
        if cc < STRIPS:
            track = tracks[cc]
            if delta and _deck(track) is not None:
                key = (cc, track.generation, "loop_bars")
                observed = track.deck.get("loop_bars", 16)
                current = self._pending.current(key, observed)
                step = DECK_LOOP_SIZES.index(current)
                target = DECK_LOOP_SIZES[_clamp_step(step, delta, len(DECK_LOOP_SIZES))]
                if target != current:
                    receipt = self._engine.enqueue_param_change(
                        cc, "loop_bars", target, generation=track.generation)
                    self._pending.remember(key, observed, target, receipt=receipt)
                elif track.worker_failure is None:
                    self._pages.activity("session", cc)
        elif cc in GAIN_CCS:
            index = cc - GAIN_CCS.start
            track = tracks[index]
            if track is not None:
                generation, previous, picked = self._faders.get(index, (track.generation, value, False))
                if generation != track.generation:
                    previous, picked = value, False
                picked = picked or min(previous, value) <= round(track.gain * 127) <= max(previous, value)
                self._faders[index] = (track.generation, value, picked)
                if picked:
                    self._engine.enqueue_track_change(index, generation=track.generation, gain=value / 127)
        else:
            for start, field in EQ_ROWS:
                index = cc - start
                if 0 <= index < STRIPS:
                    track = tracks[index]
                    if track is not None:
                        self._engine.enqueue_track_change(index, generation=track.generation,
                                                          **{field: mixer_eq_from_cc(value)})
                    break

    def _jog(self, delta):
        index, revision = self._focus.snapshot()
        track = self._engine.tracks[index]
        deck = _deck(track)
        if deck is None:
            return
        target = index, revision, track.generation, deck.get("track_id"), delta > 0
        scale = 1
        if self._jog_target == target:
            steps = abs(delta)
            if self._jog_elapsed < JOG_FAST_INTERVAL * steps:
                scale = 10
            elif self._jog_elapsed < JOG_MEDIUM_INTERVAL * steps:
                scale = 4
        self._jog_target, self._jog_elapsed = target, 0.0
        self._engine.enqueue_deck_command(index, "jog", (delta, scale), generation=track.generation)

    def _pitch(self, delta):
        index, _ = self._focus.snapshot()
        track = self._engine.tracks[index]
        if _deck(track) is not None:
            self._engine.enqueue_deck_command(index, "pitch_adjust", delta * PITCH_STEP,
                                              generation=track.generation)

    def _press(self, note, timestamp):
        if note == EXIT_SETUP:
            self._timeline.tap_tempo(timestamp)
            return
        if note in (PHONES_SHIFT, ENCODER_SHIFT):
            if note == ENCODER_SHIFT and self._active_shift() == PHONES_SHIFT:
                return
            if note == PHONES_SHIFT and ENCODER_SHIFT in self._held_shifts:
                self._held_shifts[ENCODER_SHIFT] = None
            self._held_shifts[note] = monotonic() if timestamp is None else timestamp
            self._jog_target = None
            self.refresh_leds()
            return
        if note in FOCUS_NOTES:
            self._focus.select(note - FOCUS_NOTES.start, reselect=True)
            return
        if note in (PHASE_RESET, SONG_LOAD):
            shift = self._use_shift()
            if shift == PHONES_SHIFT:
                return
            if shift == ENCODER_SHIFT:
                if note == PHASE_RESET:
                    self._pitch(0)
                else:
                    self._browse = None
                return
            if note == SONG_LOAD:
                self._song(0)
                return
        strip_loop = note in LOOP_NOTES
        index, revision = self._focus.snapshot()
        if strip_loop:
            index = note - LOOP_NOTES.start
        track = self._engine.tracks[index]
        deck = _deck(track)
        if deck is None:
            return
        if note in (NUDGE_DOWN, NUDGE_UP):
            self._check_nudge(index, revision, track)
            if deck.get("play") and not self._switching_song(deck):
                if self._nudge_target is None:
                    self._nudge_target = _DeckHold(DeckTarget.capture(index, track), revision)
                self._nudges.add(note)
                self._apply_nudge(self._nudge_target, "k2_nudge_start")
        elif note in (CUE_SET, PHASE_CYCLE):
            if not deck.get("track_id"):
                return
            now = monotonic()
            started = now if timestamp is None else timestamp
            hold = _PadHold(DeckTarget.capture(index, track), revision,
                            now + PAD_HOLD_DELAY, started + PAD_HOLD_DELAY)
            if note == CUE_SET:
                self._cue_hold = hold
            else:
                self._grid_hold = hold
        elif note == SYNC:
            self._engine.enqueue_deck_command(index, "sync_toggle", generation=track.generation)
        elif note == REWIND:
            DeckTarget.capture(index, track).command(self._engine, "rewind")
        elif note in PHRASE_ACTIONS:
            DeckTarget.capture(index, track).command(self._engine, PHRASE_ACTIONS[note])
        elif note in JUMP_BARS:
            beats = JUMP_BARS[note] * (16 if self._use_shift() == ENCODER_SHIFT else 4)
            jump = _JumpHold(DeckTarget.capture(index, track), revision,
                             monotonic() + JUMP_REPEAT_DELAY, note, beats)
            self._jump(jump)
            self._jump_hold = jump
        elif note == PHASE_RESET:
            self._engine.enqueue_deck_command(index, "phase_reset", generation=track.generation)
        else:
            if note == PLAY:
                self._clear_nudge()
            action = "loop_toggle" if strip_loop else PAD_ACTIONS[note]
            self._engine.enqueue_deck_command(index, action, generation=track.generation)

    @staticmethod
    def _switching_song(deck):
        return deck.get("loading") and deck.get("requested_track_id") != deck.get("track_id")

    def _check_nudge(self, index, revision, track):
        if (hold := self._nudge_target) is not None:
            deck = _deck(track)
            if not hold.matches(index, revision, track, deck) or not deck.get("play") or self._switching_song(deck):
                self._clear_nudge()

    def _apply_nudge(self, hold, action):
        value = float((NUDGE_UP in self._nudges) - (NUDGE_DOWN in self._nudges))
        hold.target.command(self._engine, action, value)

    def _clear_nudge(self):
        if (hold := self._nudge_target) is not None:
            self._nudge_target = None
            self._nudges.clear()
            # A pending switch must not prevent release of an already active nudge.
            target = hold.target
            self._engine.enqueue_deck_command(target.index, "k2_nudge_end", generation=target.generation,
                                              expected_bank_id=target.bank_id)

    def _release(self, note, timestamp):
        if note in self._held_shifts:
            started = self._held_shifts.pop(note)
            now = monotonic() if timestamp is None else timestamp
            if started is not None and now - started < SHIFT_TAP_TIME:
                self._latched_shifts.symmetric_difference_update((note,))
            self._jog_target = None
            self.refresh_leds()
            return
        if note in (CUE_SET, PHASE_CYCLE):
            if self._cue_hold is not None or self._grid_hold is not None:
                index, revision = self._focus.snapshot()
                finish = self._finish_cue_hold if note == CUE_SET else self._finish_grid_hold
                now = monotonic() if timestamp is None else timestamp
                finish(index, revision, self._engine.tracks[index], now, released=True)
            return
        if self._jump_hold is not None and self._jump_hold.note == note:
            self._jump_hold = None
        if note in self._nudges:
            self._nudges.remove(note)
            if self._nudges:
                self._apply_nudge(self._nudge_target, "k2_nudge")
            else:
                self._clear_nudge()

    def clear_deck_holds(self, track_index=None, *, generation=None, bank_id=None):
        with self._lock:
            def matches(index, held_generation):
                return track_index in (None, index) and generation in (None, held_generation)

            def retired(hold):
                return (hold is not None and matches(hold.target.index, hold.target.generation)
                        and bank_id in (None, hold.target.bank_id))

            if retired(self._jump_hold):
                self._jump_hold = None
            if retired(self._cue_hold):
                self._cue_hold = None
            if retired(self._grid_hold):
                self._grid_hold = None
            if retired(self._nudge_target):
                self._clear_nudge()
            for key in tuple(self._pending):
                if matches(*key[:2]):
                    del self._pending[key]
            if (browse := self._browse) is not None and matches(browse[0], browse[2]):
                self._browse = None

    def _song(self, delta):
        index, revision = self._focus.snapshot()
        track = self._engine.tracks[index]
        deck = _deck(track)
        if deck is None:
            return
        key = index, revision, track.generation
        browse = self._browse
        candidate = browse[3] if browse is not None and browse[:3] == key else None
        loaded = deck.get("track_id")
        requested = deck.get("requested_track_id") if deck.get("loading") else None
        observed = requested or loaded
        pending_key = index, track.generation, "index"
        selected = self._pending.current(pending_key, observed)
        if not delta:
            self._browse = None
            if candidate is not None and candidate != selected:
                for slot, song, _ in playlist_by_bpm(deck, selectable_only=True):
                    if song["id"] == candidate:
                        receipt = self._engine.enqueue_deck_selection(
                            index, slot, candidate, generation=track.generation)
                        self._pending.remember(pending_key, observed, candidate, receipt=receipt)
                        return
        else:
            songs = playlist_by_bpm(deck, selectable_only=True)
            if songs:
                source = candidate or selected
                start = next((i for i, (_, song, _) in enumerate(songs) if song["id"] == source),
                             -1 if delta > 0 else len(songs))
                selected = songs[_clamp_step(start, delta, len(songs))][1]["id"]
                self._browse = (*key, selected)
        self._pages.activity("playlist", index)

    def browsed_song_id(self, index, track):
        focus, revision = self._focus.snapshot()
        browse = self._browse
        if index == focus and browse is not None and browse[:3] == (index, revision, track.generation):
            return browse[3]
        return None

    def control_bindings(self):
        index, _ = self._focus.snapshot()
        tracks = self._engine.tracks
        available = input_availability(self.input_port_name)
        bindings = []

        def bind(label, message, target, value, track,
                 availability: tuple[Literal["mapped", "disconnected", "unavailable"], str] = available,
                 mode=""):
            bindings.append(ControlBinding("xonek2", label, f"ch {CHANNEL} {message}", target,
                                           cached_value(value), *availability, track, mode=mode))

        for i in range(STRIPS):
            track = tracks[i]
            label = f"Track {i + 1}"
            mixer = available if track is not None else ("unavailable", "empty track")
            bind(f"Strip {i + 1} fader", f"CC {GAIN_CCS[i]}", f"{label} gain",
                 track.gain if track is not None else "-", i + 1, mixer, "absolute with pickup")
            for start, field in EQ_ROWS:
                bind(f"Strip {i + 1} {field[3:]} knob", f"CC {start + i}", f"{label} {field[3:]} EQ",
                     getattr(track, field) if track is not None else "-", i + 1, mixer, "absolute dB")
            deck = _deck(track)
            bind(f"Strip {i + 1} loop encoder", f"CC {i} / Note {LOOP_NOTES[i]}", f"{label} loop",
                 f"{deck_loop_bars_label(deck.get('loop_bars', 16))} bars / {deck.get('loop_state', 'off')}"
                 if deck is not None else "-", i + 1,
                 available if deck is not None else ("unavailable", "requires deck"), "turn / press")
            bind(f"Strip {i + 1} focus", f"Note {FOCUS_NOTES[i]}", f"Focus {label}", i == index, i + 1)

        track = tracks[index]
        deck = _deck(track)
        deck_available = available if deck is not None else ("unavailable", "focus requires deck")
        label = f"Track {index + 1}"
        shift = self._active_shift()
        bind("Grid L", f"Note {ENCODER_SHIFT}", "Encoder Shift", shift == ENCODER_SHIFT, None,
             mode="tap to latch; hold to shift")
        bind("Left lower encoder", f"CC {PHASE_CC} / Note {PHASE_RESET}", f"{label} phase / seek",
             deck.get("phase_offset", 0.0) if deck is not None else "-", index + 1,
             deck_available, "turn: synced phase 1/128 beat/step; paused seek ¼–2½ beats/step "
                             "(0.1–1 s/step without grid); press: reset phase")
        pitch_available = (("unavailable", "turn Phones Shift off")
                           if deck is not None and shift == PHONES_SHIFT else deck_available)
        bind("Left lower encoder + Grid L", f"Note {ENCODER_SHIFT} + CC {PHASE_CC} / Note {PHASE_RESET}",
             f"{label} manual pitch", deck.get("pitch", 0.0) if deck is not None else "-", index + 1,
             pitch_available, f"turn: take over and trim {PITCH_STEP:g}% per step; press: reset if unsynced")
        clock = self._timeline.cached_snapshot
        tempo_available = available
        if shift == PHONES_SHIFT:
            tempo_available = ("unavailable", "turn Phones Shift off")
        elif "beatstep" in (clock.source, clock.active_source):
            tempo_available = ("unavailable", "tempo follows BeatStep Pro")
        bind("Right lower encoder + Grid L", f"Note {ENCODER_SHIFT} + CC {SONG_CC}", "Shared tempo",
             f"{clock.bpm:.1f} BPM", None, tempo_available, f"turn: {TEMPO_STEP:g} BPM per step")
        tap_available = available
        if clock.source not in ("auto", "internal") or clock.active_source != "internal":
            tap_available = ("unavailable", "requires internal clock")
        bind("Exit Setup", f"Note {EXIT_SETUP}", "Tap tempo", f"{clock.bpm:.1f} BPM", None,
             tap_available, "tap on the beat; LED follows shared clock")
        cue = self._cue.snapshot() if self._cue is not None else None
        cue_open = cue is not None and cue.route is not None
        cue_available = available if cue_open else ("unavailable", "set cue .out first")
        bind("Grid Phones Shift", f"Note {PHONES_SHIFT}", "Shift lower encoders",
             shift == PHONES_SHIFT, None, mode="tap to latch; hold to shift")
        bind("Left lower encoder + Phones Shift", f"CC {PHASE_CC}", "Headphone volume",
             cue.level if cue_open else "-", None, cue_available, "relative; 2% per step")
        bind("Right lower encoder + Phones Shift", f"CC {SONG_CC}", "Headphone cue/master mix",
             cue.mix if cue_open else "-", None, cue_available, "relative; 5% per step")
        candidate = "-"
        if deck is not None:
            song_id = self.browsed_song_id(index, track)
            if song_id is not None:
                candidate = next((f"{slot}: {song['title']}" for slot, song in enumerate(deck.get("tracks", ()), 1)
                                  if song["id"] == song_id), "-")
        bind("Right lower encoder", f"CC {SONG_CC} / Note {SONG_LOAD}", f"{label} song browse/load",
             candidate, index + 1, deck_available, "unshifted; turn to browse, press to load")
        bind("Right lower encoder + Grid L", f"Note {ENCODER_SHIFT} + Note {SONG_LOAD}",
             "Cancel staged song", candidate, index + 1,
             deck_available if shift != PHONES_SHIFT else ("unavailable", "turn Phones Shift off"), "press")
        for note, action in PAD_ACTIONS.items():
            if note == PHASE_CYCLE:
                bind("Grid N", f"Note {note}", f"{label}: cycle phase",
                     deck.get("phase_offset", 0.0) if deck is not None else "-", index + 1,
                     deck_available, "tap: 0 → +0.5 → −0.5 beats; hold paused: grid Auto → ×2 → ×½")
            elif note == CUE_SET:
                bind("Grid C", f"Note {note}", f"{label}: cue point", "-", index + 1,
                     deck_available, "tap to set; hold to clear")
            elif note in (NUDGE_DOWN, NUDGE_UP):
                bind(f"Grid {'M' if note == NUDGE_DOWN else 'O'}", f"Note {note}",
                     f"{label}: {action}", "-", index + 1, deck_available, "hold")
            else:
                bind(f"Grid {action}", f"Note {note}", f"{label}: {action}", "-", index + 1, deck_available, "press")
        bind("Grid I", f"Note {REWIND}", f"{label}: rewind to start", "-", index + 1,
             deck_available, "press")
        jump_available = deck_available
        if deck is not None and not deck.get("bpm"):
            jump_available = ("unavailable", "requires beat grid")
        elif deck is not None and deck.get("loop_state", "off") != "off":
            jump_available = ("unavailable", "exit loop first")
        for key, (note, bars) in zip("JK", JUMP_BARS.items()):
            bind(f"Grid {key}", f"Note {note}", f"{label}: jump {bars:+d} bar", "-", index + 1,
                 jump_available, "tap; hold to repeat faster; Grid L: 4 bars")
        for key, (note, action) in zip("FG", PHRASE_ACTIONS.items()):
            direction = action.removeprefix("phrase_")
            bind(f"Grid {key}", f"Note {note}", f"{label}: {direction} phrase", "-", index + 1,
                 jump_available, "press")
        return bindings
