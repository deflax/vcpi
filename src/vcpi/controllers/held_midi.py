"""Per-input note and damper ownership; callers serialize with route changes."""

from threading import Lock
from typing import NamedTuple

from vcpi.deps import mido


class HeldMidi:
    def __init__(self, engine):
        self.engine = engine
        # (channel, note or None for damper) -> (track, generation, outstanding ons)
        self._held = {}

    def _release(self, key):
        index, generation, count = self._held.pop(key)
        channel, note = key
        msg = (mido.Message("control_change", channel=channel, control=64, value=0)
               if note is None else mido.Message("note_off", channel=channel, note=note))
        for _ in range(count):
            self.engine.enqueue_midi(index, msg, generation=generation)

    def clear(self, track_index=None, channel=None, *, generation=None):
        for key, (index, held_generation, _) in list(self._held.items()):
            if ((track_index is None or index == track_index)
                    and (channel is None or key[0] == channel)
                    and (generation is None or held_generation == generation)):
                self._release(key)

    def dispatch(self, message, index, track):
        """Consume instrument MIDI, including releases for a retired route."""
        damper = message.type == "control_change" and message.control == 64
        if message.type in ("note_on", "note_off") or damper:
            key = (message.channel, None if damper else message.note)
            original = self._held.get(key)
            on = message.value >= 64 if damper else message.type == "note_on" and message.velocity > 0
            if not on:
                if original is None:
                    return False
                index, generation, count = original
                if message.type == "note_on":
                    message = mido.Message("note_off", channel=message.channel, note=message.note, velocity=0)
                self.engine.enqueue_midi(index, message, generation=generation)
                if count == 1:
                    del self._held[key]
                else:
                    self._held[key] = (index, generation, count - 1)
                return True
            if track is None or track.source_type == "deck":
                return False
            if original and original[:2] != (index, track.generation):
                self._release(key)
                original = None
            self._held[key] = (index, track.generation, original[2] + 1 if original and not damper else 1)
        elif track is None or track.source_type == "deck":
            return False
        elif message.type == "control_change" and message.control == 123:
            # All Notes Off releases every outstanding press on this channel,
            # but a down damper still needs its eventual CC64 release.
            for key in list(self._held):
                if key[0] == message.channel and key[1] is not None:
                    del self._held[key]
        self.engine.enqueue_midi(index, message, generation=track.generation)
        return True


class DeckTarget(NamedTuple):
    """The playlist and committed song that owned a physical press."""

    index: int
    generation: int
    bank_id: str | None
    song_id: str | None

    @classmethod
    def capture(cls, index, track):
        return cls(index, track.generation, track.deck.get("bank_id"), track.deck.get("track_id"))

    def matches(self, track):
        return (track is not None and track.source_type == "deck"
                and track.generation == self.generation and track.deck.get("bank_id") == self.bank_id
                and track.deck.get("track_id") == self.song_id)

    def command(self, engine, action, *args):
        return engine.enqueue_deck_command(self.index, action, *args, generation=self.generation,
                                           expected_bank_id=self.bank_id, expected_song_id=self.song_id)


class HeldNudges:
    """Combine momentary generic and BeatStep nudges across input ports."""

    def __init__(self, engine):
        self._engine = engine
        self._lock = Lock()
        self._targets = {}

    def update(self, source, channel, target, down=False, up=False):
        with self._lock:
            if not target.matches(self._engine.tracks[target.index]):
                self._targets.pop(target, None)
                return
            holds = self._targets.setdefault(target, {})
            if down or up:
                holds[source, channel] = (down, up)
            else:
                holds.pop((source, channel), None)
            value = any(up for _, up in holds.values()) - any(down for down, _ in holds.values())
            if not holds:
                del self._targets[target]
            target.command(self._engine, "nudge", float(value))
