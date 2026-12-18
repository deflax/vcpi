"""Session playlists and bounded catalog transfers."""

from __future__ import annotations

import json
import math
import os
import pickle
import stat
from pathlib import Path
from uuid import uuid4

# Catalogs use the existing multipart pipe framing, never a larger frame limit.
CATALOG_LIMIT = 512 * 1024
# An admitted playlist may later carry one full performance state per song.
SESSION_CATALOG_LIMIT = 8 * 1024 * 1024
TEXT_LIMIT = 1024
AUDIO_SUFFIXES = frozenset({".wav", ".wave", ".aif", ".aiff", ".aifc", ".mp3", ".flac"})
DECK_GRID_LABELS = {0: "AUTO", 1: "x2", -1: "x1/2"}
DECK_LOOP_BARS_BY_LABEL = {"1/32": 1 / 32, "1/16": 1 / 16,
                          "1/8": 0.125, "1/4": 0.25, "1/2": 0.5,
                          "1": 1, "2": 2, "4": 4, "8": 8, "16": 16, "32": 32}
DECK_LOOP_SIZES = tuple(DECK_LOOP_BARS_BY_LABEL.values())
_LOOP_LABEL_BY_BARS = {bars: label for label, bars in DECK_LOOP_BARS_BY_LABEL.items()}


def deck_loop_bars_label(bars: float) -> str:
    return _LOOP_LABEL_BY_BARS[bars]


def deck_loop_display_bars(deck: dict) -> float:
    """Prefer the held length until a resize or exit takes effect."""
    if deck.get("loop_state") not in (None, "off") and (active := deck.get("active_loop_bars")):
        return active
    return deck.get("loop_bars", 16)


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    if len(value.encode("utf-8")) > TEXT_LIMIT or "\x00" in value:
        raise ValueError(f"{label} is too long or contains NUL")
    return value


def audio_entry(audio_path):
    """Create a stable playlist entry from a supported, existing audio file."""
    path = Path(audio_path).expanduser().resolve()
    if path.suffix.lower() not in AUDIO_SUFFIXES:
        raise ValueError("deck audio must be WAV, AIFF, MP3 or FLAC")
    if not path.is_file():
        raise FileNotFoundError(f"deck audio file not found: {path}")
    return {"id": uuid4().hex, "path": str(path), "title": path.stem}


def _open_nonblocking(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK)


def _tag_text(value: str | None) -> str:
    # Reject oversized tags before splitting or encoding the full metadata.
    if not value or len(value) > TEXT_LIMIT or len(value.encode("utf-8")) > TEXT_LIMIT:
        return ""
    return " ".join(value.split())


def read_song_labels(entries: list[dict]) -> dict[str, str]:
    """Read display labels once per load, without changing catalog titles."""
    from tinytag import TinyTag, TinyTagException

    labels = {}
    for entry in entries:
        try:
            # A restored playlist path may no longer point to an audio file.
            with open(entry["path"], "rb", opener=_open_nonblocking) as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    continue
                tags = TinyTag.get(file_obj=source, duration=False)
        except (OSError, TinyTagException):
            continue
        artist = _tag_text(tags.artist)
        title = _tag_text(tags.title)
        if artist:
            label = f"{artist} - {title or ' '.join(entry['title'].split())}"
            if len(label.encode("utf-8")) <= TEXT_LIMIT:
                labels[entry["id"]] = label
                continue
        if title:
            labels[entry["id"]] = title
    return labels


def current_song_label(deck: dict, fallback: str = "") -> str:
    """Label the applied song, even while a different one is requested."""
    song_id = deck.get("track_id")
    return (deck.get("song_labels", {}).get(song_id)
            or " ".join((deck.get("track_title") or song_id or fallback).split()))


def _song_state(*, cue, pitch, sync, phase_offset, position=None, play=False, cue_set=False,
                grid_octave=0, pitch_base=1):
    cue, pitch = float(cue), float(pitch)
    if not math.isfinite(cue) or cue < 0:
        raise ValueError("deck cue must be finite and nonnegative")
    if not math.isfinite(pitch) or not -16 <= pitch <= 16:
        raise ValueError("deck pitch must be between -16 and 16")
    if type(grid_octave) is not int or grid_octave not in DECK_GRID_LABELS:
        raise ValueError("deck grid_octave must be the integer -1, 0 or 1")
    if type(pitch_base) not in (int, float) or not 0.5 <= pitch_base <= 2:
        raise ValueError("deck pitch_base must be a finite number between 0.5 and 2")
    phase_offset = float(phase_offset)
    if not math.isfinite(phase_offset) or not -0.5 <= phase_offset <= 0.5:
        raise ValueError("deck phase offset must be finite and between -0.5 and 0.5")
    position = cue if position is None else float(position)
    if not math.isfinite(position) or position < 0:
        raise ValueError("deck position must be finite and nonnegative")
    if type(sync) is not bool or type(play) is not bool:
        raise ValueError("deck sync and play must be booleans")
    if type(cue_set) is not bool:
        raise ValueError("deck cue_set must be a boolean")
    state = {"position": position, "cue": cue, "pitch": pitch, "sync": sync,
             "phase_offset": phase_offset, "play": play, "grid_octave": grid_octave,
             "pitch_base": pitch_base}
    if cue_set and cue == 0:
        state["cue_set"] = True
    return state


def validate_loop_bpm(bpm):
    if type(bpm) not in (int, float) or not 0 < bpm < math.inf:
        raise ValueError("loop_bpm must be a finite positive number")
    return bpm


def make_catalog(identity, tracks, *, bank_path=None, track_id=None,
                 cue=0, cue_set=False, pitch=0, sync=True, phase_offset=0,
                 position=None, play=False, song_states=None, sync_filter=True,
                 grid_octave=0, pitch_base=1,
                 loop_bars=16, loop_state="off", active_loop_bars=0, loop_start=None,
                 analyze_on_load=True, loop_source=False):
    """Encode a bounded playlist, song state, and load policy."""
    if type(sync_filter) is not bool:
        raise ValueError("deck sync_filter must be a boolean")
    if type(loop_source) is not bool:
        raise ValueError("loop_source must be a boolean")
    identity = _text(identity, "playlist ID")
    if not isinstance(tracks, list) or (not tracks and not loop_source):
        raise ValueError("deck playlist must contain at least one track")
    entries, seen = [], set()
    for entry in tracks:
        if not isinstance(entry, dict):
            raise ValueError("deck track must be an object")
        entry_id = _text(entry.get("id"), "track ID")
        if entry_id in seen:
            raise ValueError(f"duplicate deck track ID: {entry_id}")
        seen.add(entry_id)
        path = Path(_text(entry.get("path"), "track path")).expanduser()
        if not path.is_absolute():
            raise ValueError("inline deck track paths must be absolute")
        entries.append({"id": entry_id, "path": str(path.resolve()),
                        "title": _text(entry.get("title", entry_id), "track title")})
        if loop_source:
            entries[-1]["loop_bpm"] = validate_loop_bpm(entry.get("loop_bpm"))
        if "bpm_hint" in entry:
            hint = entry["bpm_hint"]
            if isinstance(hint, bool) or not isinstance(hint, (int, float)) or not 60 <= hint <= 200:
                raise ValueError("deck BPM hint must be a finite number between 60 and 200")
            entries[-1]["bpm_hint"] = hint
    initial = 1 if entries else 0
    if track_id is not None:
        if track_id not in seen:
            raise ValueError(f"deck track ID not found: {track_id}")
        initial = next(i for i, entry in enumerate(entries, 1) if entry["id"] == track_id)
    initial_state = _song_state(cue=cue, cue_set=cue_set, pitch=pitch, sync=sync,
                                phase_offset=phase_offset, position=position, play=play,
                                grid_octave=grid_octave, pitch_base=pitch_base)
    states = {}
    if song_states is not None:
        if not isinstance(song_states, dict):
            raise ValueError("deck song_states must be an object")
        optional_fields = {"loop", "cue_set", "grid_octave", "pitch_base"}
        required_fields = initial_state.keys() - optional_fields
        for song_id, state in song_states.items():
            if song_id not in seen:
                raise ValueError(f"deck song state track ID not found: {song_id}")
            if not isinstance(state, dict) or state.keys() - optional_fields != required_fields:
                raise ValueError("deck song state must contain position, cue, pitch, sync, phase_offset and play")
            if state["position"] is None:
                raise ValueError("deck position must be finite and nonnegative")
            states[song_id] = _song_state(**{key: value for key, value in state.items() if key != "loop"})
            if "loop" in state:
                states[song_id]["loop"] = state["loop"]
    if entries:
        selected_id = entries[initial - 1]["id"]
        initial_state = states.get(selected_id, initial_state)
        initial_state = {key: value for key, value in initial_state.items() if key != "loop"}
    else:
        initial_state = {}
    catalog = {"version": 1, "id": identity,
               "bank_path": _text(bank_path or f"session:{identity}", "playlist locator"),
               "tracks": entries, "initial_track": initial, **initial_state,
               "sync_filter": sync_filter,
               "loop_bars": loop_bars, "loop_state": loop_state,
               "active_loop_bars": active_loop_bars, "loop_start": loop_start}
    if loop_source:
        catalog["loop_source"] = True
    if analyze_on_load:
        catalog["song_states"] = states
        return validate_catalog(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")))

    catalog["analyze_on_load"] = False
    metadata = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
    # Leave room for the active song's extra fields and its larger slot number.
    validate_catalog(metadata, limit=CATALOG_LIMIT + 16 * 1024)
    state = json.dumps(states, ensure_ascii=False, separators=(",", ":"))
    return validate_catalog(metadata[:-1] + ',"song_states":' + state + "}",
                            limit=SESSION_CATALOG_LIMIT)


def _playlist_entries(deck, *, selectable_only):
    ready_only = selectable_only and deck.get("sync_filter", True)
    bpms = deck.get("song_bpms", {})
    current_id = deck.get("track_id")
    current_bpm = deck.get("bpm")
    for index, entry in enumerate(deck.get("tracks", ()), 1):
        song_id = entry["id"]
        bpm = bpms.get(song_id, current_bpm if song_id == current_id else None)
        if not ready_only or (bpm is not None and bpm > 0):
            yield index, entry, bpm


def playlist_by_bpm(deck, *, selectable_only=False):
    """Return original slots, entries and BPMs, slowest first and unknown last."""
    return sorted(_playlist_entries(deck, selectable_only=selectable_only),
                  key=lambda song: song[2] if song[2] is not None and song[2] > 0 else math.inf)


def selectable_indexes(deck):
    """Return original one-based indexes selectable from cached analysis only."""
    if not deck.get("sync_filter", True):
        return list(range(1, len(deck.get("tracks", ())) + 1))
    return [index for index, _, _ in _playlist_entries(deck, selectable_only=True)]


def validate_catalog(catalog, *, limit=CATALOG_LIMIT):
    if not isinstance(catalog, str) or not catalog:
        raise ValueError("deck catalog must be a nonempty JSON string")
    if len(catalog.encode("utf-8")) > limit:
        raise ValueError(f"resolved deck catalog exceeds {limit} bytes")
    return catalog


def encode_deck_message(message, ordinary_limit):
    """Budget only the catalog separately; all other metadata keeps its limit."""
    metadata = dict(message)
    arguments = dict(message["arguments"])
    limit = SESSION_CATALOG_LIMIT if message["operation"] == "load_deck" else CATALOG_LIMIT
    validate_catalog(arguments["catalog"], limit=limit)
    arguments["catalog"] = None
    metadata["arguments"] = arguments
    if len(pickle.dumps(metadata, protocol=pickle.HIGHEST_PROTOCOL)) > ordinary_limit:
        raise ValueError(f"deck metadata exceeds {ordinary_limit} bytes")
    data = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > limit + ordinary_limit:
        raise ValueError("deck catalog transfer exceeds bounded message allowance")
    return data


def encode_deck_status(status, ordinary_limit, state_limit):
    """Bound ordinary metadata separately from both full per-song status maps."""
    metadata = {**status, "song_states": None, "song_bpms": None}
    if len(pickle.dumps(metadata, protocol=pickle.HIGHEST_PROTOCOL)) > ordinary_limit:
        raise BufferError(f"deck status metadata exceeds {ordinary_limit} bytes")
    data = pickle.dumps(status, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > state_limit:
        raise BufferError(f"deck status exceeds {state_limit} bytes")
    return data


def encode_deck_update(message, ordinary_limit, state_limit):
    """Only a single deck status may use the existing state-transfer allowance."""
    kind, epoch, serial, updates = message
    if kind != "updates" or len(updates) != 1 or updates[0][0] != "deck":
        raise BufferError("oversized ordinary update")
    _, index, generation, status = updates[0]
    encode_deck_status(status, ordinary_limit, state_limit)
    metadata = (kind, epoch, serial, [("deck", index, generation,
                                     {**status, "song_states": None, "song_bpms": None})])
    if len(pickle.dumps(metadata, protocol=pickle.HIGHEST_PROTOCOL)) > ordinary_limit:
        raise BufferError(f"deck update metadata exceeds {ordinary_limit} bytes")
    data = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    if len(data) > state_limit:
        raise BufferError(f"deck update exceeds {state_limit} bytes")
    return data
