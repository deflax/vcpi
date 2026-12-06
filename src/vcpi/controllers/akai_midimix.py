"""Akai MIDI Mix controller integration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from itertools import islice
from threading import RLock
from typing import Optional

from vcpi.models import MIXER_EQ_BANDS, MIXER_EQ_MAX_DB, MIXER_EQ_MIN_DB
from vcpi.midi import MidiInPort, MidiOutPort
from vcpi.controllers.bindings import ControlBinding, cached_value, input_availability


logger = logging.getLogger(__name__)

# -- CC numbers per channel strip (1-8) -------------------------------------

FADER_CCS = [19, 23, 27, 31, 49, 53, 57, 61]

KNOB_CCS = [
    # (high, mid, low) per strip
    (16, 17, 18),
    (20, 21, 22),
    (24, 25, 26),
    (28, 29, 30),
    (46, 47, 48),
    (50, 51, 52),
    (54, 55, 56),
    (58, 59, 60),
]

MUTE_NOTES = [1, 4, 7, 10, 13, 16, 19, 22]
# The device sends a distinct note for Solo + Mute; no host-side modifier latch.
SOLO_NOTES = [2, 5, 8, 11, 14, 17, 20, 23]
REC_ARM_NOTES = [3, 6, 9, 12, 15, 18, 21, 24]
BANK_NOTES = (25, 26)
STRIPS_PER_BANK = len(FADER_CCS)
KNOB_EQ_BANDS = MIXER_EQ_BANDS[::-1]  # Physical order: high, mid, low.

MASTER_FADER_CC = 62


def build_cc_lookups() -> tuple[dict[int, int], dict[int, tuple[int, int]]]:
    """Return CC lookups for the physical fader and knob positions."""
    cc_to_fader: dict[int, int] = {}
    cc_to_knob: dict[int, tuple[int, int]] = {}
    for track_idx in range(len(FADER_CCS)):
        cc_to_fader[FADER_CCS[track_idx]] = track_idx
        for knob_idx, cc in enumerate(KNOB_CCS[track_idx]):
            cc_to_knob[cc] = (track_idx, knob_idx)
    return cc_to_fader, cc_to_knob


def midimix_bindings(engine, input_name, output_name, focused_index, bank_offset) -> list[ControlBinding]:
    """Describe the expected MIDI Mix profile without querying any device."""
    bindings = []
    for index, track in enumerate(islice(engine.tracks, bank_offset, bank_offset + STRIPS_PER_BANK),
                                  start=bank_offset):
        strip = index - bank_offset
        label = f"Track {index + 1}"
        availability, reason = (input_availability(input_name) if track is not None
                                else ("unavailable", "empty track"))
        bindings.append(ControlBinding(
            "midimix", f"{label} fader", f"CC {FADER_CCS[strip]}",
            f"{label} gain", cached_value(track.gain) if track is not None else "-",
            availability, reason, index + 1, "0 .. 1", "absolute; pickup after bank change",
        ))
        for knob, cc in enumerate(KNOB_CCS[strip]):
            if track is not None:
                field = KNOB_EQ_BANDS[knob]
                target = f"{label} {field[3:]} EQ"
                value = f"{getattr(track, field):+.1f} dB"
                bounds = f"{MIXER_EQ_MIN_DB:g} .. +{MIXER_EQ_MAX_DB:g} dB"
                mode = "absolute; CC 63-64 = 0 dB"
            else:
                target, value, bounds, mode = f"{label}: (unbound)", "-", "", "absolute"
            bindings.append(ControlBinding(
                "midimix", f"{label} knob {knob + 1}", f"CC {cc}",
                target, value, availability, reason, index + 1, bounds, mode,
            ))
        for control, field, notes, enabled in (
                ("Mute", "mute", MUTE_NOTES, bool(track is not None and track.muted)),
                ("Solo + Mute", "solo", SOLO_NOTES, bool(track is not None and track.solo))):
            feedback = (f"LED {'on' if enabled else 'off'} "
                        f"(velocity {127 if enabled else 0}); output "
                        f"{'connected' if output_name else 'disconnected'}, channel 1")
            bindings.append(ControlBinding(
                "midimix", f"{label} {control}",
                f"Note {notes[strip]}", f"{label} {field} toggle",
                cached_value(enabled) if track is not None else "-", availability,
                reason, index + 1, "false / true", "toggle; note-on velocity > 0", feedback,
            ))
        focused = index == focused_index
        focus_availability, focus_reason = input_availability(input_name)
        bindings.append(ControlBinding(
            "midimix", f"{label} Rec Arm", f"Note {REC_ARM_NOTES[strip]}",
            f"Focus {label}", cached_value(focused), focus_availability, focus_reason,
            index + 1, "false / true", "select; note-on velocity > 0",
            f"Red LED {'on' if focused else 'off'}; output "
            f"{'connected' if output_name else 'disconnected'}, channel 1",
        ))
    availability, reason = input_availability(input_name)
    for bank, (label, note) in enumerate(zip(("Bank Left", "Bank Right"), BANK_NOTES)):
        start = bank * STRIPS_PER_BANK
        selected = start == bank_offset
        bindings.append(ControlBinding(
            "midimix", label, f"Note {note}", f"Tracks {start + 1}–{start + STRIPS_PER_BANK}",
            "selected" if selected else "not selected", availability, reason,
            mode="select; note-on velocity > 0",
            feedback=f"LED {'on' if selected else 'off'}; output "
                     f"{'connected' if output_name else 'disconnected'}, channel 1",
        ))
    bindings.append(ControlBinding(
        "midimix", "Master fader", f"CC {MASTER_FADER_CC}", "Master gain",
        cached_value(engine.master_gain) if hasattr(engine, "master_gain") else "(not cached)",
        availability, reason, range="0 .. 1", mode="absolute",
    ))
    return bindings


class MidiMixController:
    """Handle Akai MIDI Mix events and apply them to the vcpi core state."""

    def __init__(self, engine, track_focus, *, on_bank_change: Callable[[], None] | None = None):
        self._engine = engine
        self._track_focus = track_focus
        self._on_bank_change = on_bank_change
        self._in_port = MidiInPort()
        self._out_port = MidiOutPort()
        self._cc_to_fader, self._cc_to_knob = build_cc_lookups()
        self._bank_offset = 0
        self._fader_values: list[Optional[int]] = [None] * STRIPS_PER_BANK
        self._pickup_pending: set[int] = set()
        self._led_lock = RLock()
        self._sent_leds: dict[int, bool] = {}
        # Optimism is controller-local; engine snapshots only contain applied state.
        self._optimistic_state: dict[int, tuple[int, dict[str, bool]]] = {}
        self._track_focus.add_listener(self._refresh_focus_leds)

    def control_bindings(self) -> list[ControlBinding]:
        """Return expected mappings and cached values, never hardware state."""
        return midimix_bindings(self._engine, self.input_port_name, self.output_port_name,
                               self._track_focus.snapshot()[0], self.bank_offset)

    @property
    def bank_offset(self) -> int:
        """Zero-based track offset for the selected bank."""
        return self._bank_offset

    @property
    def input_port_name(self) -> Optional[str]:
        return self._in_port.name

    @property
    def output_port_name(self) -> Optional[str]:
        return self._out_port.name

    @property
    def port_name(self) -> Optional[str]:
        return self.input_port_name

    def open_input(self, port_index: int) -> str:
        return self._in_port.open_input_port(port_index, self.on_midi)

    def open_output(self, port_index: int) -> str:
        with self._led_lock:
            self._sent_leds.clear()
            name = self._out_port.open_output_port(port_index)
            self.refresh_leds()
            self._refresh_focus_leds()
            self._refresh_bank_leds()
            return name

    def open_virtual_output(self, name: str = "vcpi-MIDI-Mix-LED") -> str:
        with self._led_lock:
            self._sent_leds.clear()
            port_name = self._out_port.open_virtual_output_port(name)
            self.refresh_leds()
            self._refresh_focus_leds()
            self._refresh_bank_leds()
            return port_name

    def close_input(self):
        self._in_port.close()

    def close_output(self):
        with self._led_lock:
            self._out_port.close()
            self._sent_leds.clear()

    def close(self):
        self._track_focus.remove_listener(self._refresh_focus_leds)
        self.close_input()
        self.close_output()

    def _send_led_note(self, note: int, enabled: bool):
        if not self._out_port.is_open or self._sent_leds.get(note) == enabled:
            return
        velocity = 127 if enabled else 0
        try:
            self._out_port.send([0x90, note, velocity])
            self._sent_leds[note] = enabled
        except Exception as exc:
            logger.warning("failed to send LED note=%d state=%s: %s", note, enabled, exc)

    def _refresh_focus_leds(self):
        with self._led_lock:
            focused, _ = self._track_focus.snapshot()
            for strip, note in enumerate(REC_ARM_NOTES):
                self._send_led_note(note, self._bank_offset + strip == focused)

    def _refresh_bank_leds(self):
        for bank, note in enumerate(BANK_NOTES):
            self._send_led_note(note, bank * STRIPS_PER_BANK == self._bank_offset)

    def _select_bank(self, bank: int):
        with self._led_lock:
            offset = bank * STRIPS_PER_BANK
            if offset == self._bank_offset:
                return
            self._bank_offset = offset
            self._pickup_pending = set(range(STRIPS_PER_BANK))
            for index in range(offset, offset + STRIPS_PER_BANK):
                self._set_track_leds(index)
            self._refresh_focus_leds()
            self._refresh_bank_leds()
        if self._on_bank_change is not None:
            self._on_bank_change()

    def _set_track_leds(self, track_index: int):
        with self._led_lock:
            strip = track_index - self._bank_offset
            if not 0 <= strip < STRIPS_PER_BANK:
                return
            track = self._engine.tracks[track_index]
            mute_on = bool(track and track.muted)
            solo_on = bool(track and track.solo)
            optimistic = self._optimistic_state.get(track_index)
            if track is not None and optimistic is not None:
                generation, fields = optimistic
                if generation == track.generation:
                    mute_on = fields.get("muted", mute_on)
                    solo_on = fields.get("solo", solo_on)
            self._send_led_note(MUTE_NOTES[strip], mute_on)
            self._send_led_note(SOLO_NOTES[strip], solo_on)

    def refresh_leds(self, track_indices: Optional[list[int]] = None):
        """Reconcile immediate LED feedback with actual applied track state."""
        with self._led_lock:
            if track_indices is None:
                self._optimistic_state.clear()
                track_indices = range(self._bank_offset, self._bank_offset + STRIPS_PER_BANK)
            for index in track_indices:
                self._optimistic_state.pop(index, None)
                self._set_track_leds(index)

    def on_midi(self, event, data=None):
        """rtmidi callback for incoming MIDI Mix events."""
        del data

        raw, _dt = event
        if not raw:
            return

        status = raw[0]
        msg_type = status & 0xF0

        if msg_type == 0xB0 and len(raw) >= 3:
            logger.debug("CC %d value=%d", raw[1], raw[2])
            self._handle_cc(raw[1], raw[2])
        elif msg_type == 0x90 and len(raw) >= 3 and raw[2] > 0:
            logger.debug("note %d velocity=%d", raw[1], raw[2])
            self._handle_note(raw[1])
        else:
            logger.debug("raw=%s ignored", raw)

    def _handle_cc(self, cc: int, value: int):
        if cc == MASTER_FADER_CC:
            gain = value / 127.0
            self._engine.enqueue_master_gain(gain)
            logger.debug("master gain -> %.2f", gain)
            return

        strip = self._cc_to_fader.get(cc)
        if strip is not None:
            previous = self._fader_values[strip]
            self._fader_values[strip] = value
            track_idx = self._bank_offset + strip
            track = self._engine.tracks[track_idx]
            if track:
                if strip in self._pickup_pending:
                    target = round(track.gain * 127)
                    start = value if previous is None else previous
                    if not min(start, value) <= target <= max(start, value):
                        return
                    self._pickup_pending.remove(strip)
                gain = value / 127.0
                self._engine.enqueue_track_change(track_idx, generation=track.generation, gain=gain)
                logger.debug("track %d gain -> %.2f", track_idx + 1, gain)
            else:
                logger.debug("track %d gain ignored (empty track)", track_idx + 1)
            return

        knob = self._cc_to_knob.get(cc)
        if knob is None:
            logger.debug("unmapped CC %d ignored", cc)
            return

        strip, knob_idx = knob
        track_idx = self._bank_offset + strip
        track = self._engine.tracks[track_idx]
        if track is None:
            logger.debug("knob on track %d ignored (empty track)", track_idx + 1)
            return
        field = KNOB_EQ_BANDS[knob_idx]
        db = (MIXER_EQ_MIN_DB * (63 - value) / 63 if value < 63
              else MIXER_EQ_MAX_DB * max(0, value - 64) / 63)
        self._engine.enqueue_track_change(track_idx, generation=track.generation, **{field: db})
        logger.debug("track %d %s -> %.2f dB", track_idx + 1, field, db)

    def _handle_note(self, note: int):
        if note in MUTE_NOTES:
            strip = MUTE_NOTES.index(note)
            field = "muted"
        elif note in SOLO_NOTES:
            strip = SOLO_NOTES.index(note)
            field = "solo"
        elif note in REC_ARM_NOTES:
            self._track_focus.select(self._bank_offset + REC_ARM_NOTES.index(note))
            return
        elif note in BANK_NOTES:
            self._select_bank(BANK_NOTES.index(note))
            return
        else:
            logger.debug("unmapped note %d ignored", note)
            return

        with self._led_lock:
            idx = self._bank_offset + strip
            track = self._engine.tracks[idx]
            if track is None:
                logger.debug("%s toggle ignored (track %d empty)", field, idx + 1)
                self._optimistic_state.pop(idx, None)
                self._set_track_leds(idx)
                return
            optimistic = self._optimistic_state.get(idx)
            fields = (
                dict(optimistic[1])
                if optimistic is not None and optimistic[0] == track.generation
                else {}
            )
            applied = track.muted if field == "muted" else track.solo
            enabled = not fields.get(field, applied)
            self._engine.enqueue_track_change(idx, generation=track.generation, **{field: enabled})
            fields[field] = enabled
            self._optimistic_state[idx] = (track.generation, fields)
            self._set_track_leds(idx)
