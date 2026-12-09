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
from vcpi.models import MIXER_TRIM_MAX_DB, ScreenPages
from vcpi.controllers.bindings import (
    ControlBinding, cached_value, deck_loop_bars_from_cc,
    input_availability, parameter_range, parameter_value, supported_parameter,
)
from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL, DECK_LOOP_SIZES, deck_loop_bars_label, playlist_by_bpm


logger = logging.getLogger(__name__)
PROFILE_NOTE = "Expected vcpi profile; device template not verified."
SEQUENCE_TRACKS = (4, 5, 6)  # Zero-based indexes for SEQ1, SEQ2, and DRUM.
FIRST_SLICE_PAD = 8
PAD_ACTIONS = (
    "play_toggle", "cue_jump", "cue_set", "sync", "nudge_down", "nudge_up",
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
                 profile: BeatStepProProfile = DEFAULT_PROFILE):
        self._engine = engine
        self._timeline = timeline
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
        self._track_focus = track_focus
        self._focus_revision = -1
        self._banks = {}  # track index -> (generation, bank)
        self._pad_targets = {}  # pad ordinal -> original (track, generation)
        self._holds = {}  # (channel, index, generation) -> pressed pad ordinals
        self._notes = {}  # (channel, note) -> (index, generation)
        self._sustain = {}  # channel -> (index, generation)
        self._pending = {}  # (index, generation, field) -> (observed, requested)
        self._last_rotary = {}  # (index, generation, rotary) -> absolute value
        self._trim_pickup = None  # (track index, generation, last CC, engaged)
        self._last_transport = None

    @property
    def input_port_name(self):
        return self._port.name

    @property
    def port_name(self):
        return self.input_port_name

    def _source_bank(self, index, track):
        parameters = list(_parameter_items(track.plugin))
        generation, bank = self._banks.get(index, (track.generation, 0))
        if generation != track.generation:
            bank = 0
        last = max(0, (len(parameters) - 1) // SOURCE_BANK_SIZE)
        bank = min(bank, last)
        self._banks[index] = (track.generation, bank)
        return parameters, bank, last

    def _binding(self, index, track, rotary):
        if track.source_type == "deck":
            return _effect_binding(track, rotary - FIRST_FX) if rotary >= FIRST_FX else None
        parameters, bank, _ = self._source_bank(index, track)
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
        index = self._focused_index()
        track = self._engine.tracks[index]
        base = connected if track is not None else ("unavailable", "empty track")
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
            state = base
            if track is not None and track.source_type != "deck":
                state = ("unsupported", "deck-only performance control")
            elif track is not None and action == "loop_toggle":
                value = track.deck.get("loop_state", "off")
            elif track is not None and pad >= FIRST_SLICE_PAD:
                value = "ready" if slice_number <= track.deck.get("slice_count", 0) else "empty"
            bindings.append(ControlBinding(
                "beatstep", f"Pad {pad + 1}",
                f"ch {channel} {self.profile.pad_type.upper()} {number}",
                f"Track {index + 1}: {action}", value, *state,
                index + 1, mode="Gate: press/release" if pad in (4, 5) or pad >= FIRST_SLICE_PAD else "Gate: press",
            ))
        page = self._screen_pages.page
        for note, (label, offset) in self._page_pads.items():
            bindings.append(ControlBinding(
                "beatstep", f"Pad {label}", f"ch {channel} NOTE {note}",
                "Previous screen page" if offset < 0 else "Next screen page",
                page, *connected, mode="Gate: press",
            ))
        for rotary, number in enumerate(self.profile.rotary_ccs):
            state, value, bounds = base, "", ""
            target = "unassigned"
            mode = self.profile.rotary_modes[rotary]
            if track is not None:
                deck = track.source_type == "deck"
                if rotary == GAIN:
                    target, value, bounds = "gain", cached_value(track.gain), "0 .. 1"
                elif rotary == TRIM:
                    target, value, bounds = "trim", f"{track.trim_db:+.2f} dB", f"0 .. +{MIXER_TRIM_MAX_DB:g} dB"
                    if mode == "absolute":
                        mode = "absolute; pickup"
                elif rotary == SELECT:
                    if deck:
                        target = "index"
                        value = cached_value(track.plugin.values.get("index", 1))
                        bounds = f"1 .. {len(track.deck.get('tracks', ()))}"
                    else:
                        _, bank, last = self._source_bank(index, track)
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
                    binding = self._binding(index, track, rotary)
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
        self._port.close()
        self.clear_deck_holds()
        self._held_page_pads.clear()
        self._last_transport = None
        self._timeline.disconnect_midi()

    def clear_deck_holds(self, track_index=None, channel=None):
        """Release held controls AND sequence notes before source replacement.

        Every release carries the original generation, never the replacement's.
        Host lifecycle hooks call this before removing/replacing a track.
        """
        with self._lock:
            def matches(ch, index):
                return ((track_index is None or track_index == index)
                        and (channel is None or channel == ch))

            for key in list(self._holds):
                ch, index, generation = key
                if matches(ch, index):
                    held = self._holds.pop(key)
                    if held & {4, 5}:
                        self._engine.enqueue_param_change(index, "nudge", 0.0, generation=generation)
            for pad, (index, generation) in list(self._pad_targets.items()):
                if matches(self.profile.control_channel, index):
                    self._pad_targets.pop(pad)
                    if pad >= FIRST_SLICE_PAD:
                        self._engine.enqueue_deck_command(
                            index, "slice_release", pad - FIRST_SLICE_PAD + 1, generation=generation)
            for index in list(self._banks):
                if matches(self.profile.control_channel, index):
                    self._banks.pop(index)
            for key, (index, generation) in list(self._notes.items()):
                ch, note = key
                if matches(ch, index):
                    self._notes.pop(key)
                    self._engine.enqueue_midi(index, mido.Message(
                        "note_off", channel=ch, note=note), generation=generation)
            for ch, (index, generation) in list(self._sustain.items()):
                if matches(ch, index):
                    self._sustain.pop(ch)
                    self._engine.enqueue_midi(index, mido.Message(
                        "control_change", channel=ch, control=64, value=0), generation=generation)
            for mapping in (self._pending, self._last_rotary):
                for key in list(mapping):
                    index = key[0]
                    ch = self.profile.control_channel
                    if matches(ch, index):
                        mapping.pop(key)
            if self._trim_pickup is not None and matches(self.profile.control_channel, self._trim_pickup[0]):
                self._trim_pickup = None

    def on_midi(self, event, data=None):
        del data
        raw, _delta = event
        if not raw:
            return
        # rtmidi delta is NOT a monotonic timestamp. Timeline samples its clock.
        if raw[0] == 0xF0:
            logger.debug("MIDI SysEx raw=%s", raw)
            # Universal realtime MMC: device ID may be specific or all-call.
            if (len(raw) == 6 and raw[1] == 0x7F and 0 <= raw[2] <= 0x7F
                    and raw[3] == 0x06 and raw[5] == 0xF7):
                command = raw[4]
                if command in (0x01, 0x09):  # Stop / Pause
                    self._transport([0xFC])
                elif command in (0x02, 0x03):  # Play / Deferred Play
                    # MMC Play contains no position. Never fabricate bar zero.
                    if self._last_transport not in (0xFA, 0xFB):
                        self._transport([0xFB])
            return
        if raw[0] in (0xFA, 0xFB, 0xFC):
            logger.debug("MIDI transport raw=%s", raw)
            self._transport(raw)
            return
        if raw[0] in (0xF8, 0xF2):
            if raw[0] == 0xF2:
                logger.debug("MIDI song position raw=%s", raw)
            self._timeline.midi_message(raw)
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

    def _transport(self, raw):
        # Real MIDI Start is an explicit restart, even if Start was the last
        # transport message. Only the redundant MMC Play is filtered above.
        with self._lock:
            self._last_transport = raw[0]
            self._timeline.midi_message(raw)

    def _sequence(self, message):
        index = self._routes.get(message.channel)
        if index is None:
            return
        key = (message.channel, getattr(message, "note", None))
        released = (message.type == "note_off"
                    or message.type == "note_on" and message.velocity == 0)
        if released:
            original = self._notes.pop(key, None)
            if original is not None:
                index, generation = original
                self._engine.enqueue_midi(index, mido.Message(
                    "note_off", channel=message.channel, note=message.note,
                    velocity=message.velocity), generation=generation)
            return
        track = self._engine.tracks[index]
        if track is None or track.source_type == "deck":
            return
        generation = track.generation
        if message.type == "note_on":
            self._notes[key] = (index, generation)
        elif message.type == "control_change" and message.control == 64:
            if message.value >= 64:
                self._sustain[message.channel] = (index, generation)
            else:
                original = self._sustain.pop(message.channel, None)
                if original is not None:
                    index, generation = original
        self._engine.enqueue_midi(index, message, generation=generation)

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
                self._focused_index()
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
                self._screen_pages.step(self._page_pads[note][1])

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
        key = (index, track.generation, field)
        pending = self._pending.get(key)
        if pending is None:
            return observed
        before, requested = pending
        if observed != before or observed == requested:
            self._pending.pop(key)
            return observed
        return requested

    def _set(self, index, track, field, value, observed):
        self._pending[(index, track.generation, field)] = (observed, value)
        self._engine.enqueue_param_change(index, field, value, generation=track.generation)

    def _pad(self, pad, pressed):
        original = self._pad_targets.get(pad)
        if pressed:
            if original is not None:
                return
            index = self._focused_index()
            track = self._track(index)
            if track is None or track.source_type != "deck":
                return
            generation = track.generation
            self._pad_targets[pad] = (index, generation)
        else:
            if original is None:
                return
            index, generation = self._pad_targets.pop(pad)
        if pad >= FIRST_SLICE_PAD:
            self._engine.enqueue_deck_command(
                index, "slice_press" if pressed else "slice_release",
                pad - FIRST_SLICE_PAD + 1, generation=generation)
            return
        key = (self.profile.control_channel, index, generation)
        held = self._holds.setdefault(key, set())
        if pressed:
            held.add(pad)
        else:
            held.discard(pad)
        action = PAD_ACTIONS[pad]
        if pad in (4, 5):
            value = float((5 in held) - (4 in held))
            self._engine.enqueue_param_change(index, "nudge", value, generation=generation)
        elif pressed:
            if action == "sync":
                observed = bool(track.deck.get("sync", False))
                self._set(index, track, "sync", not self._current(index, track, "sync", observed), observed)
            elif action == "phase_reset":
                observed = float(track.deck.get("phase_offset", 0))
                self._pending[(index, track.generation, "phase_offset")] = (observed, 0.0)
                self._engine.enqueue_deck_command(index, action, generation=generation)
            else:
                self._engine.enqueue_deck_command(index, action, generation=generation)
        if not held:
            self._holds.pop(key, None)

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
            self._pending[(index, track.generation, "trim_db")] = (observed, trim)
            self._engine.enqueue_track_change(index, trim_db=trim, generation=track.generation)

    def _rotary(self, rotary, value):
        index = self._focused_index()
        track = self._track(index)
        if track is None:
            return
        mode = self.profile.rotary_modes[rotary]
        delta = self._delta(mode, value) if mode != "absolute" else None
        if rotary == SELECT:
            if delta is None:
                delta = self._absolute_delta(index, track, rotary, value)
            if not delta:
                return
            if track.source_type == "deck":
                deck = track.deck
                songs = playlist_by_bpm(deck, selectable_only=True)
                if songs:
                    observed = deck["track_id"]
                    current = self._current(index, track, "index", observed)
                    # If the current slot isn't selectable, start at the BPM
                    # end the encoder is turning away from.
                    start = -1 if delta > 0 else len(songs)
                    position = next((pos for pos, (_, entry, _) in enumerate(songs)
                                     if entry["id"] == current), start)
                    slot, entry, _ = songs[max(0, min(len(songs) - 1, position + delta))]
                    if entry["id"] != current:
                        self._pending[(index, track.generation, "index")] = (observed, entry["id"])
                        self._engine.enqueue_deck_selection(index, slot, entry["id"],
                                                            generation=track.generation)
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
            self._pending[(index, track.generation, "gain")] = (observed, gain)
            self._engine.enqueue_track_change(index, gain=gain, generation=track.generation)
        elif rotary == TRIM:
            self._trim(index, track, value, delta)
        elif track.source_type != "deck" or rotary >= FIRST_FX:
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
            elif delta:
                current = self._current(index, track, "loop_bars", observed)
                step = DECK_LOOP_SIZES.index(current)
                target = DECK_LOOP_SIZES[max(0, min(len(DECK_LOOP_SIZES) - 1, step + delta))]
                if target != current:
                    self._set(index, track, "loop_bars", target, observed)
                elif track.worker_failure is None:
                    self._screen_pages.activity("session", index)
        elif rotary in (COARSE, FINE):
            observed = float(track.deck.get("position", 0))
            current = self._current(index, track, "seek", observed)
            duration = float(track.deck.get("duration", 0))
            if rotary == COARSE and delta is None:
                target = duration * value / 127.0
            else:
                if delta is None:
                    delta = self._absolute_delta(index, track, rotary, value)
                    if delta is None:
                        return
                step = self.profile.fine_seek_seconds if rotary == FINE else self.profile.coarse_seek_seconds
                target = max(0.0, min(duration, current + delta * step))
            self._set(index, track, "seek", target, observed)

    def _parameter(self, index, track, rotary, value, delta):
        binding = self._binding(index, track, rotary)
        if binding is None:
            return
        fx_index, effect, name, parameter = binding
        if not supported_parameter(parameter):
            return
        if parameter.kind == "bool":
            normalized = float(bool(effect.values.get(name, False)))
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
        field = ("effect", effect.token, name)
        current = self._current(index, track, field, normalized)
        fraction = value / 127.0 if delta is None else max(0.0, min(1.0, current + delta / 127.0))
        if parameter.kind == "bool":
            mapped = fraction >= 0.5
        elif parameter.kind == "enum":
            mapped = parameter.valid_values[round(fraction * (len(parameter.valid_values) - 1))]
        else:
            mapped = low + fraction * (high - low)
            if parameter.kind == "int":
                mapped = round(mapped)
        self._pending[(index, track.generation, field)] = (normalized, fraction)
        self._engine.enqueue_param_change(index, name, mapped, fx_index=fx_index,
                                         fx_token=effect.token if fx_index is not None else None,
                                         generation=track.generation)
