"""Published source and insert parameters for the terminal editor."""

import json
from math import isfinite
from typing import TYPE_CHECKING

from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL
from vcpi.models import NUM_TRACKS, is_deck_track

if TYPE_CHECKING:
    from vcpi.audio_state import PluginSnapshot
    from vcpi.host import VcpiCore


PARAMETER_PANEL_REQUEST = "\x02parameters"
_VIEW = {"track"}
_WRITE = _VIEW | {"fx", "generation", "token", "name", "value"}
_GROUPS = {"controls", "settings"}


def _controls(plugin: "PluginSnapshot", deck: dict | None) -> list[dict[str, object]]:
    controls = []
    for name, parameter in plugin.parameters.items():
        if plugin.parameter_group(name) not in _GROUPS:
            continue
        value = plugin.values.get(name)
        kind = parameter.kind
        choices = parameter.valid_values if kind == "enum" else ()
        requested = None
        if deck is not None and deck.get("loading"):
            if name == "seek":
                requested = deck.get("requested_seek")
            elif name == "index" and deck.get("requested_index") != value:
                requested = deck.get("requested_index")
        if deck is not None and name == "loop_bars":
            value = next((label for label, bars in DECK_LOOP_BARS_BY_LABEL.items() if bars == value), value)
            choices = tuple(DECK_LOOP_BARS_BY_LABEL)
        if choices:
            kind = "choice"
        bounds = parameter.range[:2]
        if kind not in ("float", "int") or len(bounds) != 2 or not all(
                type(bound) in (int, float) and isfinite(bound) for bound in bounds) or bounds[0] >= bounds[1]:
            bounds = ()
        control = {"name": name, "label": parameter.label or name, "kind": kind,
                   "units": parameter.units, "value": value, "choices": choices, "bounds": bounds}
        if requested is not None:
            control["requested"] = requested
        controls.append(control)
    return controls


def _snapshot(engine, index: int) -> dict[str, object]:
    with engine.state_lock:
        tracks = engine.tracks
        track = tracks[index]
        groups = []
        if track is not None:
            for slot, plugin in enumerate((track.plugin, *track.effects)):
                if plugin is not None:
                    groups.append({
                        "fx": slot, "token": plugin.token,
                        "label": "Source" if slot == 0 else f"FX {slot} · {plugin.display_label or plugin.name}",
                        "parameters": _controls(plugin, track.deck if slot == 0 and is_deck_track(track) else None),
                    })
        return {"track": index + 1, "tracks": [item.name if item is not None else None for item in tracks],
                "generation": track.generation if track is not None else None, "groups": groups}


def parameter_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    engine = host.engine
    if request == {}:
        return _snapshot(engine, host.track_focus.snapshot()[0])
    if not isinstance(request, dict) or request.keys() not in (_VIEW, _WRITE):
        raise ValueError("expected a track, with component and parameter details when applying")
    track = request["track"]
    if type(track) is not int or not 1 <= track <= NUM_TRACKS:
        raise ValueError("invalid track number")
    index = track - 1
    if "value" not in request:
        return _snapshot(engine, index)
    slot = request["fx"]
    if type(slot) is not int or slot < 0:
        raise ValueError("invalid component")

    with engine.state_lock:
        current = engine.tracks[index]
        if current is None or current.generation != request["generation"] or slot > len(current.effects):
            raise ValueError("Track or insert changed; go back and reload before editing")
        plugin = current.effects[slot - 1] if slot else current.plugin
        if plugin is None or plugin.token != request["token"]:
            raise ValueError("Track or insert changed; go back and reload before editing")
        name, value = request["name"], request["value"]
        if not isinstance(name, str) or name not in plugin.parameters or plugin.parameter_group(name) not in _GROUPS:
            raise ValueError("That parameter is not editable in this panel")
        kind = plugin.parameters[name].kind
        before = plugin.values.get(name)
        deck = slot == 0 and is_deck_track(current)
        if deck and name == "loop_bars" and isinstance(value, str):
            if value not in DECK_LOOP_BARS_BY_LABEL:
                raise ValueError("choose a listed loop length")
            value = DECK_LOOP_BARS_BY_LABEL[value]
        elif kind == "bool" and type(value) is not bool:
            raise ValueError("choose On or Off")
        elif kind in ("float", "int") and (type(value) not in (int, float) or not isfinite(value)):
            raise ValueError("enter a finite number")
        elif kind == "enum" and not isinstance(value, str):
            raise ValueError("choose a listed value")

    actual = engine.set_parameter(index, name, value, fx_index=slot - 1 if slot else None)
    result = _snapshot(engine, index)
    if deck and name in ("index", "seek"):
        result["message"] = "Deck selection requested." if name == "index" else "Deck seek requested."
    else:
        result["message"] = "Parameter unchanged." if before == actual else "Parameter updated."
    return result
