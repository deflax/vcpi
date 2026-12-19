"""Browse saved sessions without touching the live set; confirm edits per client."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
from typing import TYPE_CHECKING

from vcpi.sessions.persistence import inspect_session, session_revision

from . import assets
from .sessions import load_named_session

if TYPE_CHECKING:
    from vcpi.audio.routes import AudioRoute
    from vcpi.host import VcpiCore
    from vcpi.sessions.persistence import SessionRevision
    from vcpi.sessions.plan import RestorePlan


SESSIONS_PANEL_REQUEST = "\x02sessions"
_PREVIEW = {"action", "edit", "name"}


@dataclass(frozen=True, slots=True)
class SessionConfirmation:
    token: str
    edit: str
    name: str
    path: Path
    revision: SessionRevision | None


def _visible(name) -> bool:
    return (isinstance(name, str) and name.isprintable() and bool(name.strip())
            and not name.startswith(".") and "/" not in name and "\\" not in name)


def _display_name(name: str) -> str:
    # Match assets.session_names: keep mixed-case and doubled extensions round-trippable.
    stem = name.removesuffix(".json")
    return name if stem.lower().endswith(".json") else stem


def _listing(host) -> dict[str, object]:
    names = [name for name in assets.session_names()
             if _visible(name) and not assets.resolve_session_path(name).is_symlink()]
    active = host.loaded_session_name
    return {"sessions": names, "active": _display_name(active) if active else None}


def _source_name(entry: dict, fallback: str) -> str:
    name = entry.get("name")
    if isinstance(name, str) and name:
        return name
    path = entry.get("path")
    return Path(path).stem if isinstance(path, str) and path else fallback


def _audio_route(route: AudioRoute | str) -> str:
    if isinstance(route, str):
        return f"{route} · L 1 / R 2"
    left, right = route.channels
    return f"{route.name} ({route.hostapi_name}) · L {left} / R {right}"


def _audio(plan: RestorePlan) -> list[dict[str, str]]:
    rows = []
    if not plan.keep_master:
        rows.append({"label": "Master", "value": _audio_route(plan.master) if plan.master else "Off"})
    if plan.cue:
        state = "armed" if plan.cue_armed else "disarmed"
        rows.append({"label": "Cue", "value": f"{_audio_route(plan.cue)} · {state}"})
    for label, routes in (("Capture", plan.track_inputs), ("Direct", plan.direct_outputs)):
        for index, route in sorted(routes.items()):
            rows.append({"label": f"{label} {index + 1}", "value": _audio_route(route)})
    return rows


def _midi(plan: RestorePlan) -> list[dict[str, str]]:
    ports = plan.connections
    rows = [{"label": "MIDI input", "value": port} for port in ports.get("midi_inputs", ())]
    for key, label in (("midi_mix_in", "MIDIMix IN"), ("midi_mix_out", "MIDIMix OUT"),
                       ("beatstep_in", "BeatStep Pro IN"),
                       ("xonek2_in", "Xone:K2 IN"), ("xonek2_out", "Xone:K2 OUT")):
        port = ports.get(key)
        if port and port.strip():
            rows.append({"label": label, "value": port})
    for channel, index in sorted(plan.routing.items()):
        rows.append({"label": f"MIDI channel {channel + 1}", "value": f"Track {index + 1}"})
    return rows


def _inspect(name: str, path: Path) -> dict[str, object]:
    revision, plan = inspect_session(path)
    view = {"name": name, "revision": revision, "error": None,
            "tracks": [], "master_effects": [], "audio": [], "midi": []}
    if isinstance(plan, str):
        # The file can still be explicitly overwritten, but not loaded.
        view["error"] = f"Cannot load {name!r}: {plan}"
        return view
    tracks = []
    for number, track in enumerate(plan.tracks, 1):
        if track is None:
            continue
        kind = track.get("kind")
        tracks.append({"track": number, "name": _source_name(track, f"Track {number}"),
                       "kind": kind if isinstance(kind, str) else "unknown"})
    view.update(tracks=tracks, audio=_audio(plan), midi=_midi(plan),
                master_effects=[_source_name(effect, f"Insert {slot}")
                                for slot, effect in enumerate(plan.master_effects, 1)])
    return view


def _preview(request, name, path):
    edit = request.get("edit")
    if edit == "save-as" and request.keys() == _PREVIEW:
        if os.path.lexists(path):
            raise ValueError(f"Session {name!r} already exists. Select it and choose Overwrite.")
        revision = None
        text = f"Save the live set as a new session {name!r}?"
    elif edit in ("overwrite", "load") and request.keys() == _PREVIEW | {"revision"}:
        revision = session_revision(path)
        if revision is None or request["revision"] != revision:
            raise ValueError("The saved session changed. Refresh Sessions and inspect it again.")
        if edit == "load":
            text = f"Load {name!r}? This replaces the live set and discards unsaved changes."
        else:
            text = f"Overwrite {name!r} with the live set? This replaces the saved file."
    else:
        raise ValueError("Choose Save As, or inspect a session before Overwrite or Load.")
    if edit != "load":
        text += "\nIf Master has effects, saving may briefly pause audio."
    return SessionConfirmation(secrets.token_urlsafe(), edit, name, path, revision), text


def _apply(host, confirmation: SessionConfirmation) -> dict[str, object]:
    name, path = confirmation.name, confirmation.path
    if confirmation.edit == "load":
        result = load_named_session(host, name, path, expected_revision=confirmation.revision)
        errors, warnings = list(result.errors), list(result.warnings)
        message = f"Loaded {name!r}"
        if errors:
            message += " with errors; automatic session was not updated"
    else:
        host.save_session(str(path), expected_revision=confirmation.revision)
        errors, warnings = [], []
        message = f"Saved {name!r}"
    return {**_listing(host), "selected": name, "message": message + ".",
            "warnings": warnings, "errors": errors}


def sessions_panel_request(host: VcpiCore, payload: str, pending: dict[str, SessionConfirmation],
                           client_id: str) -> dict[str, object]:
    request = json.loads(payload)
    if not isinstance(request, dict):
        raise ValueError("Expected a Sessions request.")
    action = request.get("action")
    if not request or action in ("inspect", "preview"):
        pending.pop(client_id, None)
        if not request:
            return _listing(host)
        name = request.get("name")
        if not _visible(name) or not _display_name(name).strip():
            raise ValueError("Enter one visible session name, not a path or hidden file.")
        path = assets.resolve_session_path(name)
        name = _display_name(name)
        if action == "inspect" and request.keys() == {"action", "name"}:
            try:
                return _inspect(name, path)
            except FileNotFoundError as exc:
                raise ValueError(f"Session {name!r} not found. Refresh Sessions.") from exc
        if action == "preview":
            confirmation, text = _preview(request, name, path)
            pending[client_id] = confirmation
            return {"token": confirmation.token, "confirmation": text}
    if action not in ("apply", "cancel") or request.keys() != {"action", "token"}:
        raise ValueError("Expected a Sessions list, inspect, preview, apply or cancel request.")
    confirmation = pending.get(client_id)
    if confirmation is None or confirmation.token != request["token"]:
        raise ValueError("This confirmation is no longer valid. Preview the edit again.")
    # Failed edits consume their token too. Persistence checks the revision at use.
    del pending[client_id]
    if action == "cancel":
        return {"cancelled": True}
    return _apply(host, confirmation)
