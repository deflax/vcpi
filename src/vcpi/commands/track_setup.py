"""Browse daemon assets and confirm one track or master-chain edit at a time."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path
import secrets
from typing import TYPE_CHECKING

from vcpi.deck_bank import AUDIO_SUFFIXES, current_song_label
from vcpi.models import NUM_TRACKS, is_deck_track

from . import assets

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


TRACK_SETUP_REQUEST = "\x02track-setup"
_PREVIEW = {"action", "target", "identity", "edit"}
_LOAD = _PREVIEW | {"kind", "value"}


@dataclass(frozen=True, slots=True)
class TrackSetupConfirmation:
    token: str
    target: int | str
    identity: list
    apply: Callable[[], object]


def _index(target) -> int | None:
    if target == "master":
        return None
    if type(target) is not int or not 1 <= target <= NUM_TRACKS:
        raise ValueError(f"Select track 1–{NUM_TRACKS} or Master.")
    return target - 1


def _selection(engine, index, expected=...):
    """Read under state_lock. A deck can change catalog without a new worker."""
    track = None if index is None else engine.tracks[index]
    effects = engine.master_effects if index is None else track.effects if track is not None else ()
    source = None if track is None else [
        track.generation, track.source_type, track.name, track.deck.get("bank_id"),
        track.worker_failure is not None,
    ]
    identity = [index, source, [plugin.token for plugin in effects]]
    if expected is not ... and expected != identity:
        raise ValueError("The source or insert chain changed. Reload Track Setup and review the edit again.")
    return track, effects, identity


def _detail(track) -> str:
    if track.worker_failure:
        return f"Unavailable: {track.worker_failure}"
    if is_deck_track(track):
        if track.source_type == "loop":
            return current_song_label(track.deck, "Waiting for first take")
        count = len(track.deck.get("tracks", ()))
        return f"{count} song{'s' if count != 1 else ''} · {current_song_label(track.deck, 'No song loaded')}"
    return track.pd_patch_path or track.vcv_patch_path or track.path


def _view(engine, target) -> dict[str, object]:
    index = _index(target)
    with engine.state_lock:
        track, effects, identity = _selection(engine, index)
        tracks = [None if item is None else {"name": item.name, "kind": item.source_type}
                  for item in engine.tracks]
        return {
            "target": target, "tracks": tracks, "identity": identity,
            "source": None if track is None else {
                "name": track.name, "kind": track.source_type, "detail": _detail(track),
            },
            "effects": [{"name": plugin.display_label or plugin.name} for plugin in effects],
        }


def _browse_deck(path: str) -> dict[str, object]:
    directory = Path(path).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f"Not a directory: {directory}. Browse a folder or load the audio file directly.")
    folders, files = [], []
    for child in sorted(directory.iterdir(), key=lambda p: p.name.casefold()):
        if child.is_dir():
            folders.append({"label": child.name, "value": str(child), "directory": True})
        elif child.suffix.lower() in AUDIO_SUFFIXES and child.is_file():
            files.append({"label": child.name, "value": str(child), "directory": False})
    if directory.parent != directory:
        folders.insert(0, {"label": "..", "value": str(directory.parent), "directory": True})
    folders.extend(files)
    return {"path": str(directory), "items": folders}


def _browse(host, request) -> dict[str, object]:
    kind = request.get("kind")
    if kind == "deck":
        path = request.get("path", "")
        if not isinstance(path, str) or request.keys() - {"action", "kind", "path"}:
            raise ValueError("Enter a directory to browse for deck audio.")
        return _browse_deck(path)
    if request.keys() != {"action", "kind"}:
        raise ValueError("Expected an asset type to browse.")
    if kind == "fx":
        items = [{"label": f"{path.stem} · {path}", "value": str(path), "directory": False}
                 for path in assets.iter_vst_plugin_paths()]
    elif kind in ("pd", "vcv"):
        names = assets.pd_patch_names(host) if kind == "pd" else assets.vcv_patch_names(host)
        items = [{"label": name, "value": name, "directory": False} for name in names]
    else:
        raise ValueError("Choose Pd, VCV, deck audio or VST3 effects to browse.")
    return {"path": None, "items": items}


def _clear(host, index):
    host.remove_instrument(index)
    host.midi.midimix.refresh_leds([index])


def _validate_preview(request):
    edit = request.get("edit")
    if edit == "clear" and request.keys() == _PREVIEW:
        return
    if edit == "remove" and request.keys() == _PREVIEW | {"slot"}:
        return
    kind = request.get("kind")
    if edit != "load" or kind not in ("pd", "vcv", "deck", "loop", "fx"):
        raise ValueError("Choose a source or insert edit.")
    if request.keys() != _LOAD and not (kind == "deck" and request.keys() == _LOAD | {"sync_filter"}):
        raise ValueError("Expected a track, its identity and the asset to load.")
    if type(request.get("sync_filter", True)) is not bool:
        raise ValueError("Deck sync filter must be on or off.")
    value = request["value"]
    if not isinstance(value, str) or not value.strip() and not (kind == "loop" and value == ""):
        raise ValueError("Choose an asset or enter its name or path.")


def _preview(host, request):
    _validate_preview(request)
    target, edit = request["target"], request["edit"]
    index = _index(target)
    with host.engine.state_lock:
        track, effects, identity = _selection(host.engine, index, request["identity"])
        names = [plugin.display_label or plugin.name for plugin in effects]
        current = track.name if track is not None else None
        previous = track.source_type if track is not None else None
        failed = track is not None and track.worker_failure is not None

    kind, value = request.get("kind"), request.get("value")
    label = "Master" if index is None else f"Track {target}"
    if current is not None:
        label += f" · {previous} {current!r}"
    chain = ", ".join(f"{slot}. {name!r}" for slot, name in enumerate(names, 1)) or "none"
    if edit == "remove" or kind == "fx":
        if index is not None and current is None:
            raise ValueError(f"{label} is empty. Load a source before editing its inserts.")
        if edit == "remove":
            slot = request["slot"]
            if type(slot) is not int or not 1 <= slot <= len(names):
                raise ValueError("Choose an existing insert slot to remove.")
            operation = partial(host.remove_effect, index, slot - 1)
            change = f"Remove FX {slot}: {names[slot - 1]!r}."
        else:
            path = Path(assets.resolve_vst_token(value)).absolute()
            if path.suffix.lower() != ".vst3" or not path.exists():
                raise ValueError(f"VST3 not found: {value}. Choose an installed effect or enter its full path.")
            operation = partial(host.load_effect, str(path), index)
            change = f"Add FX {len(names) + 1}: {str(path)!r}."
        text = f"{label}: {change}\nCurrent inserts: {chain}."
        if index is None:
            text += "\nEditing Master effects may briefly restart audio."
    elif index is None:
        raise ValueError("Master supports insert effects only.")
    elif edit == "clear":
        if current is None:
            raise ValueError(f"{label} is already empty.")
        operation = partial(_clear, host, index)
        text = f"{label}: Clear the source and remove all inserts: {chain}."
    else:
        summary = None
        if kind == "deck":
            sync_filter = request.get("sync_filter", True)
            catalog, summary = host.prepare_deck_load(value, sync_filter=sync_filter)
            operation = partial(host.load_deck_catalog, index, catalog, None)
            name = current if previous == "deck" else f"Deck {target}"
            replacement = f"deck {name!r} from {value!r} (sync filter {'on' if sync_filter else 'off'})"
        elif kind == "loop":
            operation = partial(host.load_loop, index, value or None)
            name = value or f"Loop {target}"
            replacement = f"empty loop {name!r}"
        else:
            load = host.load_pd_patch if kind == "pd" else host.load_vcv_patch
            operation = partial(load, index, value)
            replacement = f"{kind.upper()} patch {value!r}"
        change = "Replace the source with" if current is not None else "Load"
        text = f"{label}: {change} {replacement}."
        if previous == kind == "deck":
            text += "\nReplace the playlist and reset song memory."
            if failed:
                text += f" The deck failed; reloading may lose all inserts: {chain}."
            else:
                text += f" Preserve inserts: {chain}."
        elif current is not None:
            text += f"\nRemove all inserts: {chain}."
        if summary:
            text += f"\n{summary}"
    return TrackSetupConfirmation(secrets.token_urlsafe(), target, identity, operation), text


def track_setup_request(host: "VcpiCore", payload: str, pending: dict[str, TrackSetupConfirmation],
                        client_id: str) -> dict[str, object]:
    request = json.loads(payload)
    if not isinstance(request, dict):
        raise ValueError("Expected a Track Setup request.")
    if not request or request.keys() == {"target"}:
        pending.pop(client_id, None)
        target = request["target"] if request else host.track_focus.snapshot()[0] + 1
        return _view(host.engine, target)
    action = request.get("action")
    if action == "browse":
        return _browse(host, request)
    if action == "preview":
        pending.pop(client_id, None)
        confirmation, text = _preview(host, request)
        pending[client_id] = confirmation
        return {"token": confirmation.token, "confirmation": text}
    if action not in ("apply", "cancel") or request.keys() != {"action", "token"}:
        raise ValueError("Expected a Track Setup view, browse, preview, apply or cancel request.")
    confirmation = pending.get(client_id)
    if confirmation is None or confirmation.token != request["token"]:
        raise ValueError("This confirmation is no longer valid. Preview the edit again.")
    # Consume before validation and execution: even a failed apply cannot be replayed.
    del pending[client_id]
    if action == "cancel":
        return {"cancelled": True}
    with host.engine.state_lock:
        _selection(host.engine, _index(confirmation.target), confirmation.identity)
    confirmation.apply()
    result = _view(host.engine, confirmation.target)
    result["message"] = "Track setup updated."
    return result
