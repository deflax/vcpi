"""BeatStep Pro input, without changing the device's stored controller map.

The sequencers use Arturia's default MIDI channels. CONTROL uses channel 16
to stay separate from SEQ1. In CONTROL mode, hold CHAN and press step 16;
the mapped controls must follow the USER channel.
Step buttons and pads must send Gate messages, not Scenes.
Default CONTROL assignments match MIDI captured from a BeatStep Pro.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import islice
import logging
import math
from threading import RLock

from vcpi.deps import HAS_MIDO, mido
from vcpi.midi import MidiInPort
from vcpi.models import MIXER_TRIM_MAX_DB, ScreenPages, is_deck_track, is_empty_loop
from vcpi.controllers.bindings import (
    ControlBinding, cached_value, deck_loop_bars_from_cc,
    input_availability, parameter_range, parameter_value, supported_parameter,
)
from vcpi.controllers.encoder import EncoderRequests
from vcpi.controllers.held_midi import DeckTarget, HeldMidi, HeldNudges
from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL, DECK_LOOP_SIZES, deck_loop_bars_label, playlist_by_bpm


logger = logging.getLogger(__name__)
PROFILE_NOTE = "Expected vcpi profile; device template not verified."
SEQUENCE_TRACKS = (4, 5, 6)  # Zero-based indexes for SEQ1, SEQ2, and DRUM.
FIRST_SLICE_PAD = 8
PAD_ACTIONS = (
    "play_toggle", "cue_jump", "cue_set", "sync_toggle", "nudge_down", "nudge_up",
    "phase_reset", "loop_toggle",
    *(("slice",) * 6),
)

# Zero-based physical rotary indexes.
GAIN, TRIM, PHASE, PITCH, COARSE, FINE, LOOP, SELECT = range(8)
FIRST_FX = SELECT + 1
SOURCE_BANK_SIZE = 13


@dataclass(frozen=True)
class BeatStepProProfile:
    """Existing-template expectations; MIDI channels are zero-based.

    CONTROL defaults reflect the captured template, not every device's settings.
    Relative modes describe wire encodings, not Arturia mode IDs:
    twos_complement: 1/+1, 127/-1; offset: 65/+1, 63/-1;
    sign_magnitude: 1/+1, 65/-1.
    """

    control_channel: int = 15
    sequence_channels: tuple[int, int, int] = (0, 1, 9)
    button_numbers: tuple[int, ...] = (*range(20, 32), *range(52, 56))
    button_type: str = "cc"
    pad_numbers: tuple[int, ...] = (36, 44, 45, 47, 51, 43, 46, 50, *range(37, 43))  # PAD_ACTIONS order
    pad_type: str = "note"
    rotary_ccs: tuple[int, ...] = (10, 74, 71, 76, 77, 93, 73, 75, 114, 18, 19, 16, 17, 91, 79, 72)
    rotary_modes: tuple[str, ...] = ("absolute",) * 16
    fine_seek_seconds: float = 0.1
    coarse_seek_seconds: float = 5.0

    def __post_init__(self):
        channels = (self.control_channel, *self.sequence_channels)
        if (len(self.sequence_channels) != 3 or len(set(channels)) != 4
                or any(not 0 <= channel <= 15 for channel in channels)):
            raise ValueError("CONTROL, SEQ1, SEQ2 and DRUM need distinct MIDI channels")
        for numbers in (self.button_numbers, self.rotary_ccs):
            if (len(numbers) != 16 or len(set(numbers)) != 16
                    or any(not 0 <= number <= 127 for number in numbers)):
                raise ValueError("each control bank needs 16 distinct MIDI numbers")
        if self.button_type not in ("cc", "note"):
            raise ValueError("button_type must be cc or note")
        if self.button_type == "cc" and set(self.button_numbers) & set(self.rotary_ccs):
            raise ValueError("button and rotary CC numbers must not overlap")
        if (self.pad_type not in ("cc", "note") or len(self.pad_numbers) not in (FIRST_SLICE_PAD, len(PAD_ACTIONS))
                or len(set(self.pad_numbers)) != len(self.pad_numbers)
                or any(not 0 <= number <= 127 for number in self.pad_numbers)):
            raise ValueError("supply 8 performance pads, optionally followed by 6 slice pads")
        if self.pad_type == self.button_type and set(self.pad_numbers) & set(self.button_numbers):
            raise ValueError("pad and step messages must not overlap")
        if self.pad_type == "cc" and set(self.pad_numbers) & set(self.rotary_ccs):
            raise ValueError("pad and rotary CC numbers must not overlap")
        modes = {"absolute", "twos_complement", "offset", "sign_magnitude"}
        if len(self.rotary_modes) != 16 or any(mode not in modes for mode in self.rotary_modes):
            raise ValueError("supply 16 supported rotary wire encodings")


DEFAULT_PROFILE = BeatStepProProfile()


def _parameter_items(plugin):
    return ((name, parameter) for name, parameter in plugin.parameter_items("controls")
            if not (name == "volume"
                    and plugin.manufacturer_name.casefold() == "plugdata"
                    and plugin.name.casefold().replace(" ", "") in {"plugdata", "plugdata-fx"}))


def _effect_binding(track, ordinal):
    candidates = ((fx_index, effect, name, parameter)
                  for fx_index, effect in enumerate(track.effects)
                  for name, parameter in _parameter_items(effect))
    return next(islice(candidates, ordinal, ordinal + 1), None)


class BeatStepProController:
    def __init__(self, engine, timeline, track_focus, screen_pages: ScreenPages, *,
                 profile: BeatStepProProfile = DEFAULT_PROFILE, nudges=None, on_record=None):
        self._engine = engine
        self._timeline = timeline
        self._on_record = on_record
        self.profile = profile
        self._port = MidiInPort(receive_clock=True, receive_sysex=True)
        self._lock = RLock()
        self._routes = dict(zip(profile.sequence_channels, SEQUENCE_TRACKS))
        self._buttons = {number: index for index, number in enumerate(profile.button_numbers)}
        self._rotaries = {number: index for index, number in enumerate(profile.rotary_ccs)}
        self._pads = {number: index for index, number in enumerate(profile.pad_numbers)}
        self._screen_pages = screen_pages
        self._page_pads = {
            note: (label, offset)
            for note, label, offset in ((48, "G#/Mixolydian", -1), (49, "A#", 1))
            if not (profile.pad_type == "note" and note in self._pads
                    or profile.button_type == "note" and note in self._buttons)
        }
        self._held_page_pads = set()
        self._held_step = None  # (index, focus revision) of the last pressed step
        self._track_focus = track_focus
        self._focus_revision = -1
        self._banks = {}  # track index -> (generation, bank)
        self._pad_targets: dict[int, DeckTarget] = {}
        self._instruments = HeldMidi(engine)
        self._nudges = nudges if nudges is not None else HeldNudges(engine)
        self._pending = EncoderRequests()
        self._last_rotary = {}  # (index, generation, rotary) -> absolute value
        self._trim_pickup = None  # (track index, generation, last CC, engaged)

    @property
    def input_port_name(self):
        return self._port.name

    @property
    def port_name(self):
        return self.input_port_name

    def _source_bank(self, index, track, *, remember=True):
        parameters = list(_parameter_items(track.plugin))
        generation, bank = self._banks.get(index, (track.generation, 0))
        if generation != track.generation:
            bank = 0
        last = max(0, (len(parameters) - 1) // SOURCE_BANK_SIZE)
        bank = min(bank, last)
        if remember:
            self._banks[index] = (track.generation, bank)
        return parameters, bank, last

    def _binding(self, index, track, rotary, source_bank=None):
        if is_deck_track(track):
            return _effect_binding(track, rotary - FIRST_FX) if rotary >= FIRST_FX else None
        parameters, bank, _ = source_bank or self._source_bank(index, track)
        ordinal = rotary - (2 if rotary < SELECT else 3)
        ordinal += bank * SOURCE_BANK_SIZE
        if 0 <= ordinal < len(parameters):
            name, parameter = parameters[ordinal]
            return None, track.plugin, name, parameter
        return None

    def _focused_index(self):
        index, revision = self._track_focus.snapshot()
        if revision != self._focus_revision:
            self._last_rotary.clear()
            self._trim_pickup = None
            self._focus_revision = revision
        return index

    def control_bindings(self) -> list[ControlBinding]:
        """Describe focused controls using cached snapshots, never live DSP."""
        with self._lock:
            return self._control_bindings()

    def _control_bindings(self):
        bindings = []
        channel = self.profile.control_channel + 1
        connected = input_availability(self.input_port_name)
        # Only incoming controls should reset pickup or change the remembered parameter bank.
        index, _ = self._track_focus.snapshot()
        track = self._engine.tracks[index]
        base = connected if track is not None else ("unavailable", "empty track")
        is_deck = is_deck_track(track)
        deck_state = base if track is None or is_deck else ("unsupported", "deck-only performance control")
        if is_empty_loop(track):
            deck_state = ("unavailable", "no loop recorded")
        phrase_state = deck_state
        if is_deck:
            if not track.deck.get("bpm"):
                phrase_state = ("unavailable", "requires beat grid")
            elif track.deck.get("loop_state", "off") != "off":
                phrase_state = ("unavailable", "exit loop first")
        step = f"Step {index + 1}"
        step_message = f"{self.profile.button_type.upper()} {self.profile.button_numbers[index]}"

        def shifted(pad, message, action, state):
            bindings.append(ControlBinding(
                "beatstep", f"{step} + {pad}", f"ch {channel} {step_message} + {message}",
                f"Track {index + 1}: {action}", "", *state, index + 1, mode="Hold step, press pad",
            ))

        for button, number in enumerate(self.profile.button_numbers):
            bindings.append(ControlBinding(
                "beatstep", f"Button {button + 1}",
                f"ch {channel} {self.profile.button_type.upper()} {number}",
                f"Focus track {button + 1}", cached_value(button == index),
                *connected, button + 1, mode="Gate: press",
            ))
        for pad, number in enumerate(self.profile.pad_numbers):
            action = PAD_ACTIONS[pad]
            slice_number = pad - FIRST_SLICE_PAD + 1
            if action == "slice":
                action = f"Slice {slice_number}"
            value = ""
            state = deck_state
            if is_deck:
                if action == "loop_toggle":
                    value = track.deck.get("loop_state", "off")
                elif pad >= FIRST_SLICE_PAD:
                    value = "ready" if slice_number <= track.deck.get("slice_count", 0) else "empty"
            bindings.append(ControlBinding(
                "beatstep", f"Pad {pad + 1}",
                f"ch {channel} {self.profile.pad_type.upper()} {number}",
                f"Track {index + 1}: {action}", value, *state,
                index + 1, mode="Gate: press/release" if pad in (4, 5) or pad >= FIRST_SLICE_PAD else "Gate: press",
            ))
            if action == "cue_jump":
                shifted(f"Pad {pad + 1}", f"{self.profile.pad_type.upper()} {number}", "rewind to start", deck_state)
        page = self._screen_pages.page
        for note, (label, offset) in self._page_pads.items():
            bindings.append(ControlBinding(
                "beatstep", f"Pad {label}", f"ch {channel} NOTE {note}",
                "Previous screen page" if offset < 0 else "Next screen page",
                page, *connected, mode="Gate: press",
            ))
            shifted(f"Pad {label}", f"NOTE {note}", "previous phrase" if offset < 0 else "next phrase", phrase_state)
        source_bank = self._source_bank(index, track, remember=False) if track is not None and not is_deck else None
        for rotary, number in enumerate(self.profile.rotary_ccs):
            state, value, bounds = base, "", ""
            target = "unassigned"
            mode = self.profile.rotary_modes[rotary]
            if track is not None:
                deck = is_deck
                if rotary == GAIN:
                    target, value, bounds = "gain", cached_value(track.gain), "0 .. 1"
                elif rotary == TRIM:
                    target, value, bounds = "trim", f"{track.trim_db:+.2f} dB", f"0 .. +{MIXER_TRIM_MAX_DB:g} dB"
                    if mode == "absolute":
                        mode = "absolute; pickup"
                elif rotary == SELECT:
                    if deck:
                        target = "index"
                        count = len(track.deck.get("tracks", ()))
                        value = cached_value(track.plugin.values.get("index", 1)) if count else ""
                        bounds = f"1 .. {count}" if count else ""
                    elif source_bank is not None:
                        _, bank, last = source_bank
                        target, value, bounds = "parameter bank", str(bank + 1), f"1 .. {last + 1}"
                elif deck and PHASE <= rotary <= FINE:
                    target = ("phase_offset", "pitch", "coarse seek", "fine seek")[rotary - PHASE]
                    field = "position" if rotary in (COARSE, FINE) else target
                    value = cached_value(track.deck.get(field, 0))
                    bounds = ("-16 .. 16" if rotary == PITCH else "-0.5 .. 0.5"
                              if rotary == PHASE else f"0 .. {track.deck.get('duration', 0)} s")
                    if rotary == PHASE and mode == "absolute":
                        mode = "absolute; CC 63-64 = zero"
                elif deck and rotary == LOOP:
                    target = "loop_bars"
                    value = f"{deck_loop_bars_label(track.deck.get(target, 16))} bars"
                    bounds = " / ".join(DECK_LOOP_BARS_BY_LABEL)
                else:
                    binding = self._binding(index, track, rotary, source_bank)
                    if binding is None:
                        state = ("unbound", "no control assigned")
                    else:
                        fx_index, plugin, name, parameter = binding
                        target = f"FX {fx_index + 1}: {name}" if fx_index is not None else name
                        value, bounds = parameter_value(plugin, name, parameter), parameter_range(parameter)
                        if not supported_parameter(parameter):
                            state = ("unsupported", "unsupported parameter range")
                        elif parameter.kind not in ("bool", "enum"):
                            observed = plugin.values.get(name, parameter.range[0])
                            if not isinstance(observed, (int, float)) or not math.isfinite(observed):
                                state = ("unavailable", "cached parameter value is not finite")
                if deck and PHASE <= rotary <= SELECT:
                    state = deck_state
            bindings.append(ControlBinding(
                "beatstep", f"Rotary {rotary + 1}", f"ch {channel} CC {number}",
                f"Track {index + 1}: {target}", value, *state, index + 1,
                bounds, mode,
            ))
        return bindings

    def open_input(self, port_name: str) -> str:
        self.close()
        return self._port.open_input_port(port_name, self.on_midi)

    def close(self):
        try:
            self._port.close()
        finally:
            self.release_input_holds()
            self._timeline.disconnect_midi()

    def release_input_holds(self):
        with self._lock:
            self.clear_deck_holds()
            self._held_page_pads.clear()
            self._held_step = None

    def clear_deck_holds(self, track_index=None, channel=None, *, generation=None, bank_id=None):
        """Release held controls and notes for the selected route or instance."""
        with self._lock:
            control_channel = self.profile.control_channel

            def matches(ch, index, held_generation):
                return ((track_index is None or track_index == index)
                        and (channel is None or channel == ch)
                        and (generation is None or generation == held_generation))

            released_nudge = None
            for pad, target in list(self._pad_targets.items()):
                if (matches(control_channel, target.index, target.generation)
                        and (bank_id is None or target.bank_id == bank_id)):
                    self._pad_targets.pop(pad)
                    if pad in (4, 5) and target != released_nudge:
                        self._nudges.update(self, control_channel, target)
                        released_nudge = target
                    elif pad >= FIRST_SLICE_PAD:
                        target.command(self._engine, "slice_release", pad - FIRST_SLICE_PAD + 1)
            for index, (held_generation, _) in list(self._banks.items()):
                if matches(control_channel, index, held_generation):
                    self._banks.pop(index)
            self._instruments.clear(track_index, channel, generation=generation)
            for mapping in (self._pending, self._last_rotary):
                for key in list(mapping):
                    if matches(control_channel, *key[:2]):
                        mapping.pop(key)
            if self._trim_pickup is not None and matches(control_channel, *self._trim_pickup[:2]):
                self._trim_pickup = None

    def on_midi(self, event, timestamp=None):
        raw, _delta = event
        if not raw:
            return
        if raw[0] == 0xF0:
            logger.debug("MIDI SysEx raw=%s", raw)
            # Universal realtime MMC: device ID may be specific or all-call.
            if (len(raw) == 6 and raw[1] == 0x7F and 0 <= raw[2] <= 0x7F
                    and raw[3] == 0x06 and raw[5] == 0xF7):
                command = raw[4]
                if command in (0x01, 0x09):  # Stop / Pause
                    self._timeline.midi_message([0xFC], timestamp)
                elif command in (0x02, 0x03):  # Play / Deferred Play
                    self._timeline.mmc_play(timestamp)
                elif command == 0x06 and self._on_record is not None:  # Record Strobe
                    self._on_record()
            return
        if raw[0] in (0xFA, 0xFB, 0xFC):
            logger.debug("MIDI transport raw=%s", raw)
            self._timeline.midi_message(raw, timestamp)
            return
        if raw[0] in (0xF8, 0xF2):
            if raw[0] == 0xF2:
                logger.debug("MIDI song position raw=%s", raw)
            self._timeline.midi_message(raw, timestamp)
            return
        if raw[0] >= 0xF0 or not HAS_MIDO:
            return
        try:
            message = mido.Message.from_bytes(raw)
        except (ValueError, TypeError) as error:
            logger.debug("BeatStep Pro malformed MIDI %s: %s", raw, error)
            return
        if logger.isEnabledFor(logging.DEBUG):
            channel = message.channel + 1
            if message.type == "control_change":
                logger.debug("MIDI ch %d CC %d value=%d", channel, message.control, message.value)
            elif message.type in ("note_on", "note_off"):
                logger.debug("MIDI ch %d %s note=%d velocity=%d",
                             channel, message.type, message.note, message.velocity)
            else:
                logger.debug("MIDI ch %d %s raw=%s", channel, message.type, raw)
        with self._lock:
            if message.channel == self.profile.control_channel:
                self._control(message)
            else:
                self._sequence(message)

    def _sequence(self, message):
        index = self._routes.get(message.channel)
        if index is None:
            return
        self._instruments.dispatch(message, index, self._engine.tracks[index])

    @staticmethod
    def _gate(message, kind):
        if kind == "cc" and message.type == "control_change":
            return message.control, message.value > 0
        if kind == "note" and message.type in ("note_on", "note_off"):
            return message.note, message.type == "note_on" and message.velocity > 0
        return None, False

    def _control(self, message):
        number, pressed = self._gate(message, self.profile.button_type)
        button = self._buttons.get(number)
        if button is not None:
            if pressed:
                self._track_focus.select(button, reselect=True)
                index = self._focused_index()
                self._held_step = (button, self._focus_revision) if index == button else None
            elif self._held_step is not None and self._held_step[0] == button:
                self._held_step = None
            return
        number, pressed = self._gate(message, self.profile.pad_type)
        pad = self._pads.get(number)
        if pad is not None:
            self._pad(pad, pressed)
        elif message.type == "control_change":
            rotary = self._rotaries.get(message.control)
            if rotary is not None:
                self._rotary(rotary, message.value)
        elif message.type in ("note_on", "note_off") and message.note in self._page_pads:
            note = message.note
            if message.type == "note_off" or message.velocity == 0:
                self._held_page_pads.discard(note)
            elif note not in self._held_page_pads:
                self._held_page_pads.add(note)
                index = self._focused_index()
                track = self._engine.tracks[index]
                offset = self._page_pads[note][1]
                if (self._held_step == (index, self._focus_revision)
                        and is_deck_track(track) and not is_empty_loop(track)):
                    DeckTarget.capture(index, track).command(
                        self._engine, "phrase_previous" if offset < 0 else "phrase_next")
                else:
                    self._screen_pages.step(offset)

    def _track(self, index):
        track = self._engine.tracks[index]
        if track is None:
            return None
        for mapping in (self._pending, self._last_rotary):
            for key in list(mapping):
                if key[0] == index and key[1] != track.generation:
                    mapping.pop(key)
        return track

    def _current(self, index, track, field, observed):
        return self._pending.current((index, track.generation, field), observed)

    def _set(self, index, track, field, value, observed):
        receipt = self._engine.enqueue_param_change(index, field, value, generation=track.generation)
        self._pending.remember((index, track.generation, field), observed, value, receipt=receipt)

    def _pad(self, pad, pressed):
        original = self._pad_targets.get(pad)
        track = None
        if pressed:
            if original is not None:
                return
            index = self._focused_index()
            track = self._track(index)
            if not is_deck_track(track) or is_empty_loop(track):
                return
            target = self._pad_targets[pad] = DeckTarget.capture(index, track)
        else:
            if original is None:
                return
            target = self._pad_targets.pop(pad)
        if pad >= FIRST_SLICE_PAD:
            target.command(self._engine, "slice_press" if pressed else "slice_release",
                           pad - FIRST_SLICE_PAD + 1)
        elif pad in (4, 5):
            self._nudges.update(self, self.profile.control_channel, target,
                                self._pad_targets.get(4) == target, self._pad_targets.get(5) == target)
        elif pressed:
            action = PAD_ACTIONS[pad]
            if action == "cue_jump" and self._held_step == (index, self._focus_revision):
                target.command(self._engine, "rewind")
                return
            receipt = self._engine.enqueue_deck_command(index, action, generation=target.generation)
            if action == "phase_reset":
                observed = float(track.deck.get("phase_offset", 0))
                self._pending.remember((index, target.generation, "phase_offset"), observed, 0.0, receipt=receipt)

    @staticmethod
    def _delta(mode, value):
        if mode == "offset":
            return value - 64
        if mode == "sign_magnitude":
            return -(value - 64) if value >= 64 else value
        return value - 128 if value >= 64 else value

    def _absolute_delta(self, index, track, rotary, value):
        key = (index, track.generation, rotary)
        previous = self._last_rotary.get(key)
        self._last_rotary[key] = value
        return None if previous is None else value - previous

    def _trim(self, index, track, value, delta):
        observed = track.trim_db
        current = self._current(index, track, "trim_db", observed)
        if delta is None:
            key = (index, track.generation)
            pickup = self._trim_pickup
            previous, engaged = pickup[2:] if pickup is not None and pickup[:2] == key else (value, False)
            if not engaged:
                target = round(current * 127 / MIXER_TRIM_MAX_DB)
                engaged = min(previous, value) <= target <= max(previous, value)
            self._trim_pickup = (*key, value, engaged)
            if not engaged:
                return
            trim = value * MIXER_TRIM_MAX_DB / 127
        else:
            trim = max(0.0, min(MIXER_TRIM_MAX_DB, current + delta * MIXER_TRIM_MAX_DB / 127))
        if trim != current:
            self._engine.enqueue_track_change(index, trim_db=trim, generation=track.generation)
            self._pending.remember((index, track.generation, "trim_db"), observed, trim)

    def _rotary(self, rotary, value):
        mode = self.profile.rotary_modes[rotary]
        delta = self._delta(mode, value) if mode != "absolute" else None
        if delta == 0:
            return
        index = self._focused_index()
        track = self._track(index)
        if track is None:
            return
        if PHASE <= rotary <= SELECT and is_empty_loop(track):
            return
        if delta is None and (rotary == SELECT or (rotary == FINE and is_deck_track(track))):
            delta = self._absolute_delta(index, track, rotary, value)
            if not delta:
                return
        if rotary == SELECT:
            if is_deck_track(track):
                deck = track.deck
                songs = playlist_by_bpm(deck, selectable_only=True)
                if songs:
                    # A successful receipt can precede the render commit.
                    requested = deck.get("requested_track_id") if deck.get("loading") else None
                    observed = requested or deck["track_id"]
                    current = self._current(index, track, "index", observed)
                    # If the current slot isn't selectable, start at the BPM
                    # end the encoder is turning away from.
                    start = -1 if delta > 0 else len(songs)
                    position = next((pos for pos, (_, entry, _) in enumerate(songs)
                                     if entry["id"] == current), start)
                    slot, entry, _ = songs[max(0, min(len(songs) - 1, position + delta))]
                    if entry["id"] != current:
                        receipt = self._engine.enqueue_deck_selection(
                            index, slot, entry["id"], generation=track.generation)
                        self._pending.remember((index, track.generation, "index"), observed,
                                               entry["id"], receipt=receipt)
            else:
                _, bank, last = self._source_bank(index, track)
                selected = max(0, min(last, bank + delta))
                if selected != bank:
                    self._banks[index] = (track.generation, selected)
                    self._last_rotary.clear()
                    if mode == "absolute":
                        self._last_rotary[(index, track.generation, rotary)] = value
            return
        if rotary == GAIN:
            observed = track.gain
            current = self._current(index, track, "gain", observed)
            gain = value / 127.0 if delta is None else max(0.0, min(1.0, current + delta / 127.0))
            self._engine.enqueue_track_change(index, gain=gain, generation=track.generation)
            self._pending.remember((index, track.generation, "gain"), observed, gain)
        elif rotary == TRIM:
            self._trim(index, track, value, delta)
        elif not is_deck_track(track) or rotary >= FIRST_FX:
            self._parameter(index, track, rotary, value, delta)
        elif rotary in (PHASE, PITCH):
            field = "pitch" if rotary == PITCH else "phase_offset"
            low, high = (-16.0, 16.0) if rotary == PITCH else (-0.5, 0.5)
            observed = float(track.deck.get(field, 0))
            current = self._current(index, track, field, observed)
            if delta is not None:
                target = max(low, min(high, current + delta * (high - low) / 127.0))
            elif rotary == PHASE:
                # Both midpoint codes are neutral on an absolute encoder.
                target = low * (63 - value) / 63 if value < 63 else high * max(0, value - 64) / 63
            else:
                target = low + (high - low) * value / 127.0
            self._set(index, track, field, target, observed)
        elif rotary == LOOP:
            observed = track.deck.get("loop_bars", 16)
            if delta is None:
                self._set(index, track, "loop_bars", deck_loop_bars_from_cc(value), observed)
            else:
                current = self._current(index, track, "loop_bars", observed)
                step = DECK_LOOP_SIZES.index(current)
                target = DECK_LOOP_SIZES[max(0, min(len(DECK_LOOP_SIZES) - 1, step + delta))]
                if target != current:
                    self._set(index, track, "loop_bars", target, observed)
                elif track.worker_failure is None:
                    self._screen_pages.activity("session", index)
        elif rotary in (COARSE, FINE):
            deck = track.deck
            song = deck["track_id"]
            pending = deck.get("requested_seek")
            position = float(deck.get("position", 0)) if pending is None else pending
            # While a seek is still in the input queue, ordinary playback
            # advances the playhead without changing the native request ID.
            observed = ((song, "playing", deck["request_id"]) if pending is None and deck.get("play")
                        else (song, position))
            key = index, track.generation, "seek"
            duration = float(deck.get("duration", 0))
            if delta is None:
                target = duration * value / 127.0
            else:
                current = self._pending.current(key, observed, position)
                step = self.profile.fine_seek_seconds if rotary == FINE else self.profile.coarse_seek_seconds
                target = max(0.0, min(duration, current + delta * step))
            receipt = self._engine.enqueue_param_change(index, "seek", target, generation=track.generation)
            self._pending.remember(key, observed, target, echo=(song, target), receipt=receipt)

    def _parameter(self, index, track, rotary, value, delta):
        binding = self._binding(index, track, rotary)
        if binding is None:
            return
        fx_index, effect, name, parameter = binding
        if not supported_parameter(parameter):
            return
        if parameter.kind == "bool":
            observed = bool(effect.values.get(name, False))
            normalized = float(observed)
        elif parameter.kind == "enum":
            observed = effect.values.get(name, parameter.valid_values[0])
            if observed not in parameter.valid_values:
                return
            normalized = (parameter.valid_values.index(observed)
                          / max(1, len(parameter.valid_values) - 1))
        else:
            # Infinite display bounds do not define a usable linear range.
            low, high = parameter.range
            observed = effect.values.get(name, low)
            if not isinstance(observed, (int, float)) or not math.isfinite(observed):
                return
            normalized = (observed - low) / (high - low) if high != low else 0.0
        key = (index, track.generation, ("effect", effect.token, name))
        current = self._pending.current(key, observed, normalized)
        fraction = value / 127.0 if delta is None else max(0.0, min(1.0, current + delta / 127.0))
        if parameter.kind == "bool":
            mapped = fraction >= 0.5
        elif parameter.kind == "enum":
            mapped = parameter.valid_values[round(fraction * (len(parameter.valid_values) - 1))]
        else:
            mapped = low + fraction * (high - low)
            if parameter.kind == "int":
                mapped = round(mapped)
        receipt = self._engine.enqueue_param_change(
            index, name, mapped, fx_index=fx_index,
            fx_token=effect.token if fx_index is not None else None, generation=track.generation)
        self._pending.remember(key, observed, fraction, echo=mapped, receipt=receipt)
