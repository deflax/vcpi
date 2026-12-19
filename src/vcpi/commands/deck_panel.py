"""Cached deck browsing and live transport for the terminal panel."""

import json
from typing import TYPE_CHECKING

from vcpi.deck_bank import (
    DECK_LOOP_BARS_BY_LABEL, current_song_label, deck_loop_bars_label, playlist_by_bpm,
)
from vcpi.models import NUM_TRACKS, is_deck_track

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

DECK_PANEL_REQUEST = "\x02decks"
_VIEW = {"track"}
_TRANSPORT = _VIEW | {"generation", "action", "song_id"}
_SELECT = _TRANSPORT | {"slot"}
_PARAMETER = _TRANSPORT | {"value"}
_PHRASES = {"phrase_previous": "previous", "phrase_next": "next"}
_FIELDS = {
    "select": _SELECT, "play_toggle": _TRANSPORT, "cue": _TRANSPORT, "cue_set": _TRANSPORT,
    "sync": _PARAMETER, "loop": _PARAMETER, "loop_bars": _PARAMETER,
    **dict.fromkeys(_PHRASES, _TRANSPORT),
}
_SONG_CHANGED = "The loaded song changed or is switching. Try again when it is loaded."


def _switching(deck: dict) -> bool:
    requested = deck.get("requested_track_id")
    return bool(deck.get("loading") and requested and requested != deck.get("track_id"))


def _grid_bpm(deck: dict) -> float | None:
    bpm = deck.get("bpm")
    return bpm if bpm is not None and bpm > 0 else None


def _blocker(deck: dict, control: str, enabling: bool = True) -> str | None:
    if not deck.get("track_id"):
        return "No song loaded."
    if _switching(deck):
        return _SONG_CHANGED
    if control == "phrase" and deck.get("loop_state", "off") != "off":
        return "Turn the loop off before jumping to a phrase."
    if control != "loop_bars" and enabling and _grid_bpm(deck) is None:
        return "No reliable beat grid."
    return None


def _performance(deck: dict, failure: str | None) -> dict[str, object]:
    sync = bool(deck.get("sync"))
    state = deck.get("loop_state", "off")
    active = deck.get("active_loop_bars")
    return {
        "bpm": _grid_bpm(deck), "sync": sync, "sync_active": bool(deck.get("sync_active")),
        "sync_error": deck.get("sync_error") or None, "loop_state": state,
        "loop_bars": deck_loop_bars_label(deck.get("loop_bars", 16)),
        "active_loop_bars": deck_loop_bars_label(active) if active else None,
        "loop_error": deck.get("loop_error") or None,
        "pending_seek": deck.get("requested_seek") if deck.get("loading") and not _switching(deck) else None,
        "blockers": {
            "sync": failure or _blocker(deck, "sync", not sync),
            "loop": failure or _blocker(deck, "loop", state in ("off", "exit queued")),
            "loop_bars": failure or _blocker(deck, "loop_bars"),
            "phrase": failure or _blocker(deck, "phrase"),
        },
    }


def _timeline(deck: dict, performance: dict, cue: float | None) -> dict[str, object] | None:
    duration = deck.get("duration") or 0
    if not deck.get("track_id") or duration <= 0:
        return None
    loop = None
    start, bars, bpm = deck.get("loop_start"), deck.get("active_loop_bars"), performance["bpm"]
    if (performance["loop_state"] in ("looping", "resize queued", "exit queued")
            and start is not None and bars and bpm):
        loop = [start, min(duration, start + bars * 240 / bpm)]
    # The overview interleaves RMS, bass and treble. Never use the paused cue window.
    waveform = deck.get("waveform")
    return {
        "levels": waveform[::3].hex() if waveform else None,
        "duration": duration, "position": deck.get("position", 0.0), "cue": cue,
        "phrases": deck.get("waveform_overview_markers", ()),
        "pending": performance["pending_seek"], "loop": loop,
    }


def _snapshot(engine, preferred: int, timeline: bool) -> dict[str, object]:
    with engine.state_lock:
        decks = {number: track for number, track in enumerate(engine.tracks, 1) if is_deck_track(track)}
        options = [{"track": number, "name": track.name} for number, track in decks.items()]
        if not decks:
            return {"decks": options, "deck": None}
        track_number = preferred if preferred in decks else next(iter(decks))
        track = decks[track_number]
        deck = track.deck.copy()  # Publication can update fields; sort outside the lock.
        generation, failure = track.generation, track.worker_failure

    loaded = deck.get("track_id") or None
    requested = deck.get("requested_track_id") or None
    error = deck.get("error")
    switching = _switching(deck)
    labels = deck.get("song_labels", {})
    filter_grid = deck.get("sync_filter", True)
    songs = [
        {"slot": slot, "id": entry["id"], "title": labels.get(entry["id"]) or entry["title"],
         "bpm": bpm, "excluded": filter_grid and bpm == 0}
        for slot, entry, bpm in playlist_by_bpm(deck)
    ]
    performance = _performance(deck, failure)
    cue = deck.get("cue") if deck.get("cue_set") else None
    panel = {
        "track": track_number, "generation": generation, "songs": songs,
        "loaded": loaded, "title": current_song_label(deck) if loaded else None,
        "requested": requested if switching or (error and requested != loaded) else None,
        "switching": switching, "playing": bool(deck.get("play")),
        "state": deck.get("state"), "position": int(deck.get("position", 0)),
        "duration": int(deck.get("duration") or 0), "cue": cue,
        "error": failure or error, "failed": bool(failure),
        "performance": performance,
    }
    if timeline:
        panel["timeline"] = _timeline(deck, performance, cue)
    return {"decks": options, "deck": panel}


def _checked_deck(track, generation: int) -> dict:
    if not is_deck_track(track) or type(generation) is not int or track.generation != generation:
        raise ValueError("The deck changed. Select it again before applying a control.")
    if track.worker_failure:
        raise ValueError(f"Deck unavailable: {track.worker_failure}")
    return track.deck


def _check_performance(deck: dict, song_id: str, control: str, enabling: bool = True) -> None:
    if deck.get("track_id") != song_id:
        raise ValueError(_SONG_CHANGED)
    if reason := _blocker(deck, control, enabling):
        raise ValueError(reason)


def deck_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    timeline = isinstance(request, dict) and "timeline" in request
    if timeline and request.pop("timeline") is not True:
        raise ValueError("expected timeline: true")
    engine = host.engine
    if request == {}:
        return _snapshot(engine, host.track_focus.snapshot()[0] + 1, timeline)
    if not isinstance(request, dict) or request.keys() not in (_VIEW, _TRANSPORT, _SELECT, _PARAMETER):
        raise ValueError("expected a deck track, with song and action details when applying")
    number = request["track"]
    if type(number) is not int or not 1 <= number <= NUM_TRACKS:
        raise ValueError("invalid track number")
    if request.keys() == _VIEW:
        return _snapshot(engine, number, timeline)

    index = number - 1
    action, song_id = request["action"], request["song_id"]
    if not isinstance(action, str) or not isinstance(song_id, str) or not song_id:
        raise ValueError("expected a deck action and song ID")
    if request.keys() != _FIELDS.get(action):
        raise ValueError("invalid deck action")
    value = request.get("value")
    if action in ("sync", "loop") and type(value) is not bool:
        raise ValueError(f"Deck {action} requires a boolean value.")
    if action == "loop_bars":
        if not isinstance(value, str) or value not in DECK_LOOP_BARS_BY_LABEL:
            raise ValueError("Invalid deck loop size.")
        value = DECK_LOOP_BARS_BY_LABEL[value]
    slot = request.get("slot")
    already_selected = False
    with engine.state_lock:
        deck = _checked_deck(engine.tracks[index], request["generation"])
        if action == "select":
            entries = deck.get("tracks", ())
            if type(slot) is not int or not 1 <= slot <= len(entries) or entries[slot - 1]["id"] != song_id:
                raise ValueError("The playlist changed. Select the song again.")
            already_selected = song_id == deck.get("track_id") == deck.get("requested_track_id")
        elif action in _PHRASES:
            _check_performance(deck, song_id, "phrase")
        elif request.keys() == _PARAMETER:
            _check_performance(deck, song_id, action, value is not False)

    if action == "select":
        if not already_selected:
            engine.set_parameter(index, "index", slot)
    else:
        if request.keys() == _PARAMETER:
            result = engine.deck_command(index, action, value, expected_song_id=song_id)
        else:
            result = engine.deck_command(index, action, expected_song_id=song_id)
        if result is False:
            if action not in _PHRASES:
                raise ValueError(_SONG_CHANGED)
            # The RPC publishes fresh status. Only native knows the full phrase map.
            with engine.state_lock:
                deck = _checked_deck(engine.tracks[index], request["generation"])
                _check_performance(deck, song_id, "phrase")
            raise ValueError(f"No {_PHRASES[action]} phrase available.")
    return _snapshot(engine, number, timeline)
