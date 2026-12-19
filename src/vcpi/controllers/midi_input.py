"""Generic MIDI input controller.

Any MIDI input device (keyboard, sequencer, etc.) is handled identically:
parse incoming raw MIDI, look up engine.channel_map, and enqueue to the
appropriate instrument track.
"""

from __future__ import annotations

from contextlib import contextmanager
import logging
from threading import RLock
from typing import Optional

from vcpi.controllers.bindings import deck_loop_bars_from_cc
from vcpi.controllers.held_midi import DeckTarget, HeldMidi, HeldNudges
from vcpi.controllers.midi_monitor import MidiMonitor
from vcpi.deck_bank import playlist_by_bpm
from vcpi.deps import HAS_MIDO, mido
from vcpi.midi import MidiInPort
from vcpi.models import is_deck_track, is_empty_loop


logger = logging.getLogger(__name__)

# Routed generic-input bindings only. MIDI Mix mute/solo buttons stay untouched.
# Note-on velocity zero is a release, just like note-off.
DECK_NOTE_BINDINGS = {
    60: "play_toggle", 61: "cue", 62: "cue_set", 63: "nudge_down", 64: "nudge_up",
    65: "loop_toggle", 66: "phrase_previous", 67: "phrase_next",
}
DECK_PITCH_CC = 20
DECK_SELECT_CC = 21
DECK_LOOP_BARS_CC = 22


class MidiInputController:
    """Forward MIDI input from any device into routed instrument tracks."""

    def __init__(self, engine, label: str = "MIDI-in", *, nudges=None, monitor: MidiMonitor | None = None):
        self._engine = engine
        self._monitor = monitor
        self._port = MidiInPort()
        self.label = label  # human-readable name for logging / status
        self._deck_holds: dict[tuple[int, DeckTarget], set[int]] = {}
        self._deck_lock = RLock()
        self._instruments = HeldMidi(engine)
        self._nudges = nudges if nudges is not None else HeldNudges(engine)

    @property
    def port_name(self) -> Optional[str]:
        return self._port.name

    def open(self, port_name: str) -> str:
        """Open a hardware MIDI input by exact endpoint name."""
        self.close()
        name = self._port.open_input_port(port_name, self.on_midi)
        self.label = name
        return name

    def close(self):
        # Join the reader before taking its callback lock. An unplugged
        # device can fail native close even though its holds still need release.
        try:
            self._port.close()
        finally:
            self.clear_deck_holds()

    @contextmanager
    def route_change(self, channel):
        """Do not admit new input between releasing a channel and rerouting it."""
        with self._deck_lock:
            self.clear_deck_holds(channel=channel)
            yield

    def clear_deck_holds(self, track_index=None, channel=None, *, generation=None, bank_id=None):
        """Release momentary controls for the selected route or track instance."""
        with self._deck_lock:
            for key in list(self._deck_holds):
                held_channel, target = key
                if track_index is not None and target.index != track_index:
                    continue
                if channel is not None and held_channel != channel:
                    continue
                if generation is not None and target.generation != generation:
                    continue
                if bank_id is not None and target.bank_id != bank_id:
                    continue
                held = self._deck_holds.pop(key)
                if held.intersection((63, 64)):
                    self._nudges.update(self, *key)
            self._instruments.clear(track_index, channel, generation=generation)

    def _handle_deck_midi(self, track_index, track, msg):
        generation = track.generation
        target = DeckTarget.capture(track_index, track)
        key = msg.channel, target
        for old in list(self._deck_holds):
            if old[1].index == track_index and old[1] != target:
                if self._deck_holds.pop(old).intersection((63, 64)):
                    self._nudges.update(self, *old)
        if msg.type in ("note_on", "note_off") and msg.note in DECK_NOTE_BINDINGS:
            held = self._deck_holds.setdefault(key, set())
            pressed = msg.type == "note_on" and msg.velocity > 0
            was_pressed = msg.note in held
            if pressed:
                held.add(msg.note)
            else:
                held.discard(msg.note)
            if msg.note in (63, 64):
                if pressed != was_pressed:
                    self._nudges.update(self, *key, 63 in held, 64 in held)
            elif pressed and not was_pressed and msg.note in (66, 67):
                target.command(self._engine, DECK_NOTE_BINDINGS[msg.note])
            elif pressed and not was_pressed:
                self._engine.enqueue_deck_command(
                    track_index, DECK_NOTE_BINDINGS[msg.note], generation=generation)
            if not held:
                self._deck_holds.pop(key, None)
        elif msg.type == "control_change":
            if msg.control == DECK_PITCH_CC:
                self._engine.enqueue_param_change(
                    track_index, "pitch", -16.0 + 32.0 * msg.value / 127.0,
                    generation=generation)
            elif msg.control == DECK_SELECT_CC:
                songs = playlist_by_bpm(track.deck, selectable_only=True)
                if songs:
                    position = (msg.value * (len(songs) - 1) + 63) // 127
                    slot, entry, _ = songs[position]
                    self._engine.enqueue_deck_selection(
                        track_index, slot, entry["id"], generation=generation)
            elif msg.control == DECK_LOOP_BARS_CC:
                self._engine.enqueue_param_change(
                    track_index, "loop_bars", deck_loop_bars_from_cc(msg.value),
                    generation=generation)
            elif msg.control == 123:  # All Notes Off
                self.clear_deck_holds(track_index, msg.channel, generation=generation)

    def on_midi(self, event, data=None):
        """rtmidi callback forwarding MIDI into routed tracks."""
        del data

        raw, _dt = event
        if not raw or not HAS_MIDO:
            return

        status = raw[0]
        channel = status & 0x0F
        msg_type = status & 0xF0

        try:
            msg = None
            if msg_type in (0x80, 0x90) and len(raw) >= 3:
                kind = "note_on" if msg_type == 0x90 and raw[2] else "note_off"
                msg = mido.Message(kind, note=raw[1], velocity=raw[2], channel=channel)
            elif msg_type == 0xB0 and len(raw) >= 3:
                msg = mido.Message("control_change", control=raw[1],
                                   value=raw[2], channel=channel)
            elif msg_type == 0xE0 and len(raw) >= 3:
                value = (raw[2] << 7) | raw[1]
                msg = mido.Message("pitchwheel", pitch=value - 8192,
                                   channel=channel)
            elif msg_type == 0xD0 and len(raw) >= 2:
                msg = mido.Message("aftertouch", value=raw[1], channel=channel)

            if msg is not None:
                with self._deck_lock:
                    track_index = self._engine.channel_map.get(channel)
                    track = self._engine.tracks[track_index] if track_index is not None else None
                    if self._monitor is not None and self._monitor.active:
                        self._monitor.record(self.port_name or self.label, msg, track_index,
                                             empty=track_index is not None and track is None)
                    if not self._instruments.dispatch(msg, track_index, track):
                        if is_deck_track(track) and not is_empty_loop(track):
                            self._handle_deck_midi(track_index, track, msg)
            else:
                logger.debug("[%s] ch %d raw=%s ignored",
                             self.label, channel + 1, raw)
        except Exception as exc:
            logger.warning("[%s] MIDI processing error: %s", self.label, exc)
