"""Xone:K2 All Controls latching, red layer (AP8509, pp. 14–18)."""

import logging
from dataclasses import dataclass
from threading import RLock
from time import monotonic
from typing import Literal

from vcpi.controllers.bindings import ControlBinding, cached_value, input_availability, mixer_eq_from_cc
from vcpi.deck_bank import DECK_LOOP_SIZES, deck_loop_bars_label, playlist_by_bpm
from vcpi.midi import MidiInPort, MidiOutPort
from vcpi.models import MIXER_EQ_BANDS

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
PLAY, CUE_JUMP, CUE_SET = 36, 37, 38
NUDGE_DOWN, PHASE_CYCLE, NUDGE_UP = 24, 25, 26
PAD_ACTIONS = {PLAY: "play_toggle", CUE_JUMP: "cue_jump", CUE_SET: "cue_set", 39: "sync",
               NUDGE_DOWN: "nudge_down", PHASE_CYCLE: "phase_cycle", NUDGE_UP: "nudge_up"}
ENCODER_SHIFT = 32  # Grid E: left encoder for deck pitch, right for shared tempo.
PITCH_STEP = 0.1  # Percentage points per detent.
TEMPO_STEP = 0.1  # BPM per detent.
MASTER_CLIP = 33  # Grid F LED, red layer.
SONG_CANCEL = 35
CUE_CLEAR_DELAY = 0.6
JUMP_BARS = {28: -4, 29: -1, 30: 1, 31: 4}
JUMP_NOTES = {bars * 4: note for note, bars in JUMP_BARS.items()}
JUMP_FLASH_PERIOD = 0.25
JUMP_REPEAT_DELAY = 0.35
JUMP_REPEAT_INTERVALS = (0.26, 0.20, 0.16)
PHONES_SHIFT = 27
HANDLED_NOTES = {*LOOP_NOTES, *FOCUS_NOTES, *PAD_ACTIONS, *JUMP_BARS,
                 PHASE_RESET, SONG_LOAD, SONG_CANCEL, ENCODER_SHIFT, PHONES_SHIFT, EXIT_SETUP}
FEEDBACK_NOTES = (*LOOP_NOTES, PLAY, CUE_JUMP, 39, PHONES_SHIFT, ENCODER_SHIFT)


@dataclass(slots=True)
class _Flash:
    sampled_at: float
    first_on: bool
    phase: float = 0.0


@dataclass(slots=True)
class _DeckHold:
    index: int
    revision: int
    generation: int
    song_id: str | None
    due_at: float

    def matches(self, index, revision, track, deck):
        return (index == self.index and revision == self.revision and deck is not None
                and track.generation == self.generation and track.worker_failure is None
                and deck.get("track_id") == self.song_id)


@dataclass(slots=True)
class _JumpHold(_DeckHold):
    note: int
    speed: int = 0


def _clamp_step(position, delta, count):
    return max(0, min(count - 1, position + delta))


def _deck(track):
    return track.deck if track is not None and track.source_type == "deck" else None


class XoneK2Controller:
    def __init__(self, engine, timeline, track_focus, screen_pages, cue=None):
        self._engine = engine
        self._timeline = timeline
        self._focus = track_focus
        self._pages = screen_pages
        self._cue = cue
        self._input = MidiInPort()
        self._output = MidiOutPort()
        self._lock = RLock()
        self._leds = {}
        self._flashes: dict[int, _Flash] = {}
        self._jump_target: tuple[int, int, int] | None = None
        self._jump_flashes: dict[int, float] = {}
        self._jump_hold: _JumpHold | None = None
        self._cue_hold: _DeckHold | None = None
        self._jog_target = None
        self._jog_elapsed = 0.0
        self._pressed = set()
        self._phones_shift = False
        self._encoder_shift = False
        self._holds = {}
        self._faders = {}
        self._pending = {}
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
        self._input.close()
        with self._lock:
            self._pressed.clear()
            self._timeline.reset_tap_tempo()
            self._faders.clear()
            self._jog_target = None
            self.clear_deck_holds()
            if self._phones_shift or self._encoder_shift:
                self._phones_shift = self._encoder_shift = False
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
        for i, note in enumerate(FOCUS_NOTES):
            clipping = tracks[i] is not None and self._engine.track_peak(i) >= 1.0
            self._set_led(note, self._warning_led(note, i == focused, CLIP_HZ if clipping else 0.0, now))
        clipping = self._engine.master_peak >= 1.0
        self._set_led(MASTER_CLIP, self._warning_led(MASTER_CLIP, False, CLIP_HZ if clipping else 0.0, now))

    def flash_jump(self, index: int, generation: int, beats: float):
        note = JUMP_NOTES.get(beats)
        if note is None or self.output_port_name is None:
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
            self._jump_flashes[note] = now
            self._refresh_jump_leds(focused, revision, track, now)

    def _refresh_jump_leds(self, focused, revision, track, now):
        if self._jump_target is not None and (
                track is None or self._jump_target != (focused, revision, track.generation)):
            self._jump_target = None
            self._jump_flashes.clear()
        for note, bars in JUMP_BARS.items():
            enabled = False
            if (started := self._jump_flashes.get(note)) is not None:
                elapsed = now - started
                pulses = 1 if abs(bars) == 1 else 2
                if elapsed < pulses * JUMP_FLASH_PERIOD:
                    enabled = elapsed % JUMP_FLASH_PERIOD < JUMP_FLASH_PERIOD / 2
                else:
                    del self._jump_flashes[note]
            self._set_led(note, enabled)
        if not self._jump_flashes:
            self._jump_target = None

    def poll(self, clock_beat):
        if self._jump_hold is None and self._cue_hold is None and self.output_port_name is None:
            return
        with self._lock:
            focused, revision = self._focus.snapshot()
            tracks = self._engine.tracks
            now = monotonic()
            track = tracks[focused]
            self._repeat_jump(focused, revision, track, now)
            self._finish_cue_hold(focused, revision, track, now)
            if self.output_port_name is not None:
                self._set_led(EXIT_SETUP, clock_beat % 1.0 < 0.5)
                self._set_led(PLAY, self._play_led(_deck(track), now))
                self._refresh_meter_leds(focused, tracks, now)
                self._refresh_jump_leds(focused, revision, track, now)

    def _enqueue_jump(self, note, index, generation):
        self._engine.enqueue_deck_command(index, "beat_jump", JUMP_BARS[note] * 4, generation=generation)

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
        self._enqueue_jump(hold.note, hold.index, hold.generation)
        hold.due_at = now + JUMP_REPEAT_INTERVALS[hold.speed]
        hold.speed = min(hold.speed + 1, len(JUMP_REPEAT_INTERVALS) - 1)

    def _finish_cue_hold(self, focused, revision, track, now, *, released=False):
        hold = self._cue_hold
        if hold is None:
            return
        deck = _deck(track)
        if not hold.matches(focused, revision, track, deck) or (
                deck.get("loading") and deck.get("requested_track_id") != hold.song_id):
            self._cue_hold = None
            return
        clear = now >= hold.due_at
        if clear or released:
            self._cue_hold = None
            action = "cue_clear" if clear else "cue_set"
            self._engine.enqueue_deck_command(hold.index, action, generation=hold.generation)

    def refresh_leds(self, indices=None):
        if self.output_port_name is None:
            return
        with self._lock:
            if self.output_port_name is None:
                return
            focused, revision = self._focus.snapshot()
            if indices is not None and focused not in indices and all(i >= STRIPS for i in indices):
                return
            tracks = self._engine.tracks
            track = tracks[focused]
            deck = _deck(track)
            now = monotonic()
            self._refresh_meter_leds(focused, tracks, now)
            states = (*(_deck(tracks[i]) is not None and tracks[i].deck.get("loop_state", "off") != "off"
                        for i in range(STRIPS)),
                      self._play_led(deck, now), bool(deck and deck.get("cue_set")),
                      bool(deck and deck.get("sync")),
                      self._phones_shift, self._encoder_shift)
            for note, enabled in zip(FEEDBACK_NOTES, states):
                self._set_led(note, enabled)
            self._refresh_jump_leds(focused, revision, track, now)

    def on_midi(self, event):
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
                        self._press(number)
                else:
                    self._pressed.discard(number)
                    self._release(number)

    def _cc(self, cc, value):
        delta = value - 128 if value >= 64 else value
        if cc in (PHASE_CC, SONG_CC):
            if not delta:
                return
            if self._phones_shift:
                if self._cue is not None:
                    if cc == PHASE_CC:
                        self._cue.adjust("level", delta * 0.02)
                    else:
                        self._cue.adjust("mix", delta * 0.05)
                self._pages.activity("overview")
            elif self._encoder_shift:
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
                current, key, observed = self._param_state(cc, track, "loop_bars", 16)
                step = DECK_LOOP_SIZES.index(current)
                target = DECK_LOOP_SIZES[_clamp_step(step, delta, len(DECK_LOOP_SIZES))]
                if target != current:
                    self._set_param(key, observed, target)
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

    def _param_state(self, index, track, field, default):
        key = (index, track.generation, field)
        observed = track.deck.get(field, default)
        pending = self._pending.get(key)
        if pending is None:
            return observed, key, observed
        before, requested = pending
        if observed != before:
            self._pending.pop(key)
            return observed, key, observed
        return requested, key, observed

    def _set_param(self, key, observed, target):
        index, generation, field = key
        self._engine.enqueue_param_change(index, field, target, generation=generation)
        self._pending[key] = (observed, target)

    def _press(self, note):
        if note == EXIT_SETUP:
            self._timeline.tap_tempo()
            return
        if note in (PHONES_SHIFT, ENCODER_SHIFT):
            if note == PHONES_SHIFT:
                self._phones_shift = not self._phones_shift
            else:
                self._encoder_shift = not self._encoder_shift
            self._jog_target = None
            self.refresh_leds()
            return
        if note in FOCUS_NOTES:
            self._focus.select(note - FOCUS_NOTES.start, reselect=True)
            return
        if note in (PHASE_RESET, SONG_LOAD) and self._phones_shift:
            return
        if note == PHASE_RESET and self._encoder_shift:
            self._pitch(0)
            return
        if note == SONG_LOAD:
            if not self._encoder_shift:
                self._song(0)
            return
        if note == SONG_CANCEL:
            self._browse = None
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
            target = index, track.generation
            self._holds[note] = target
            self._nudge(target)
        elif note == CUE_SET:
            self._cue_hold = _DeckHold(index, revision, track.generation,
                                       deck.get("track_id"), monotonic() + CUE_CLEAR_DELAY)
        elif note == 39:
            current, key, observed = self._param_state(index, track, "sync", False)
            self._set_param(key, observed, not current)
        elif note in JUMP_BARS:
            self._enqueue_jump(note, index, track.generation)
            self._jump_hold = _JumpHold(index, revision, track.generation,
                                        deck.get("track_id"), monotonic() + JUMP_REPEAT_DELAY, note)
        elif note == PHASE_RESET:
            self._engine.enqueue_deck_command(index, "phase_reset", generation=track.generation)
        else:
            action = "loop_toggle" if strip_loop else PAD_ACTIONS[note]
            self._engine.enqueue_deck_command(index, action, generation=track.generation)

    def _nudge(self, target):
        index, generation = target
        value = float((self._holds.get(NUDGE_UP) == target) - (self._holds.get(NUDGE_DOWN) == target))
        self._engine.enqueue_param_change(index, "nudge", value, generation=generation)

    def _release(self, note):
        if note == CUE_SET:
            if self._cue_hold is not None:
                index, revision = self._focus.snapshot()
                self._finish_cue_hold(index, revision, self._engine.tracks[index], monotonic(), released=True)
            return
        if self._jump_hold is not None and self._jump_hold.note == note:
            self._jump_hold = None
        target = self._holds.pop(note, None)
        if target is not None:
            self._nudge(target)

    def clear_deck_holds(self, track_index=None):
        with self._lock:
            if self._jump_hold is not None and track_index in (None, self._jump_hold.index):
                self._jump_hold = None
            if self._cue_hold is not None and track_index in (None, self._cue_hold.index):
                self._cue_hold = None
            nudges = set()
            for note, target in tuple(self._holds.items()):
                if track_index is None or track_index == target[0]:
                    del self._holds[note]
                    nudges.add(target)
            for target in nudges:
                self._nudge(target)
            for key in tuple(self._pending):
                if track_index is None or track_index == key[0]:
                    del self._pending[key]
            if self._browse is not None and track_index in (None, self._browse[0]):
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
        selected = requested or loaded
        if not delta:
            self._browse = None
            if candidate is not None and candidate != selected:
                for slot, song, _ in playlist_by_bpm(deck, selectable_only=True):
                    if song["id"] == candidate:
                        self._engine.enqueue_deck_selection(index, slot, candidate, generation=track.generation)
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
        bind("Grid E", f"Note {ENCODER_SHIFT}", "Encoder Shift", self._encoder_shift, None, mode="toggle")
        bind("Left lower encoder", f"CC {PHASE_CC} / Note {PHASE_RESET}", f"{label} phase / seek",
             deck.get("phase_offset", 0.0) if deck is not None else "-", index + 1,
             deck_available, "turn: 1/128 beat/step playing; paused: ¼–2½ beats/step "
                             "(0.1–1 s/step without grid); press: reset phase")
        pitch_available = deck_available
        if deck is not None:
            if self._phones_shift:
                pitch_available = ("unavailable", "turn Phones Shift off")
            elif deck.get("sync"):
                pitch_available = ("unavailable", "turn deck Sync off")
        bind("Left lower encoder + Grid E", f"Note {ENCODER_SHIFT} + CC {PHASE_CC} / Note {PHASE_RESET}",
             f"{label} manual pitch", deck.get("pitch", 0.0) if deck is not None else "-", index + 1,
             pitch_available, f"Encoder Shift on; turn: {PITCH_STEP:g}% per step (±16%); press: reset to 0%")
        clock = self._timeline.cached_snapshot
        tempo_available = available
        if self._phones_shift:
            tempo_available = ("unavailable", "turn Phones Shift off")
        elif "beatstep" in (clock.source, clock.active_source):
            tempo_available = ("unavailable", "tempo follows BeatStep Pro")
        bind("Right lower encoder + Grid E", f"Note {ENCODER_SHIFT} + CC {SONG_CC}", "Shared tempo",
             f"{clock.bpm:.1f} BPM", None, tempo_available, f"Encoder Shift on; turn: {TEMPO_STEP:g} BPM per step")
        tap_available = available
        if clock.source not in ("auto", "internal") or clock.active_source != "internal":
            tap_available = ("unavailable", "requires internal clock")
        bind("Exit Setup", f"Note {EXIT_SETUP}", "Tap tempo", f"{clock.bpm:.1f} BPM", None,
             tap_available, "tap on the beat; LED follows shared clock")
        cue = self._cue.snapshot() if self._cue is not None else None
        cue_open = cue is not None and cue.route is not None
        cue_available = available if cue_open else ("unavailable", "open audio cue first")
        bind("Grid Phones Shift", f"Note {PHONES_SHIFT}", "Shift lower encoders",
             self._phones_shift, None, mode="toggle")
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
        bind("Grid H", f"Note {SONG_CANCEL}", "Cancel staged song", candidate, index + 1,
             deck_available, "press")
        for note, action in PAD_ACTIONS.items():
            if note == PHASE_CYCLE:
                bind("Grid N", f"Note {note}", f"{label}: cycle phase",
                     deck.get("phase_offset", 0.0) if deck is not None else "-", index + 1,
                     deck_available, "press; 0 → +0.5 → −0.5 beats")
            elif note == CUE_SET:
                bind("Grid C", f"Note {note}", f"{label}: cue point", "-", index + 1,
                     deck_available, "tap to set; hold to clear")
            elif note in (NUDGE_DOWN, NUDGE_UP):
                bind(f"Grid {'M' if note == NUDGE_DOWN else 'O'}", f"Note {note}",
                     f"{label}: {action}", "-", index + 1, deck_available, "hold")
            else:
                bind(f"Grid {action}", f"Note {note}", f"{label}: {action}", "-", index + 1, deck_available, "press")
        jump_available = deck_available
        if deck is not None and not deck.get("bpm"):
            jump_available = ("unavailable", "requires beat grid")
        elif deck is not None and deck.get("loop_state", "off") != "off":
            jump_available = ("unavailable", "exit loop first")
        for key, (note, bars) in zip("IJKL", JUMP_BARS.items()):
            unit = "bar" if abs(bars) == 1 else "bars"
            bind(f"Grid {key}", f"Note {note}", f"{label}: jump {bars:+d} {unit}", "-", index + 1,
                 jump_available, "tap; hold to repeat faster")
        return bindings
