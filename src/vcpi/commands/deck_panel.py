"""Cached deck browsing and live transport for the terminal panel."""

import json
from typing import TYPE_CHECKING

from vcpi.deck_bank import current_song_label, playlist_by_bpm
from vcpi.models import NUM_TRACKS, is_deck_track

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

DECK_PANEL_REQUEST = "\x02decks"
_VIEW = {"track"}
_TRANSPORT = _VIEW | {"generation", "action", "song_id"}
_SELECT = _TRANSPORT | {"slot"}
_ACTIONS = {"play_toggle", "cue", "cue_set"}


def _snapshot(engine, preferred: int) -> dict[str, object]:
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
    switching = bool(deck.get("loading") and requested and requested != loaded)
    labels = deck.get("song_labels", {})
    filter_grid = deck.get("sync_filter", True)
    songs = [
        {"slot": slot, "id": entry["id"], "title": labels.get(entry["id"]) or entry["title"],
         "bpm": bpm, "excluded": filter_grid and bpm == 0}
        for slot, entry, bpm in playlist_by_bpm(deck)
    ]
    return {"decks": options, "deck": {
        "track": track_number, "generation": generation, "songs": songs,
        "loaded": loaded, "title": current_song_label(deck) if loaded else None,
        "requested": requested if switching or (error and requested != loaded) else None,
        "switching": switching, "playing": bool(deck.get("play")),
        "state": deck.get("state"), "position": int(deck.get("position", 0)),
        "duration": int(deck.get("duration", 0)),
        "cue": deck.get("cue") if deck.get("cue_set") else None,
        "error": failure or error, "failed": bool(failure),
    }}


def deck_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    engine = host.engine
    if request == {}:
        return _snapshot(engine, host.track_focus.snapshot()[0] + 1)
    if not isinstance(request, dict) or request.keys() not in (_VIEW, _TRANSPORT, _SELECT):
        raise ValueError("expected a deck track, with song and action details when applying")
    number = request["track"]
    if type(number) is not int or not 1 <= number <= NUM_TRACKS:
        raise ValueError("invalid track number")
    if request.keys() == _VIEW:
        return _snapshot(engine, number)

    index = number - 1
    action, song_id = request["action"], request["song_id"]
    if not isinstance(action, str) or not isinstance(song_id, str) or not song_id:
        raise ValueError("expected a deck action and song ID")
    if (action == "select" and request.keys() != _SELECT
            or action != "select" and (action not in _ACTIONS or request.keys() != _TRANSPORT)):
        raise ValueError("invalid deck action")
    slot = request.get("slot")
    already_selected = False
    with engine.state_lock:
        track = engine.tracks[index]
        if (track is None or not is_deck_track(track) or type(request["generation"]) is not int
                or track.generation != request["generation"]):
            raise ValueError("The deck changed. Select it again before applying a control.")
        if track.worker_failure:
            raise ValueError(f"Deck unavailable: {track.worker_failure}")
        if action == "select":
            entries = track.deck.get("tracks", ())
            if type(slot) is not int or not 1 <= slot <= len(entries) or entries[slot - 1]["id"] != song_id:
                raise ValueError("The playlist changed. Select the song again.")
            already_selected = song_id == track.deck.get("track_id") == track.deck.get("requested_track_id")

    if action == "select":
        if not already_selected:
            engine.set_parameter(index, "index", slot)
    elif engine.deck_command(index, action, expected_song_id=song_id) is False:
        raise ValueError("The loaded song changed or is switching. Try again when it is loaded.")
    return _snapshot(engine, number)
