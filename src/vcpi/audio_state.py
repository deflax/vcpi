"""Plain metadata and parameter snapshots from native control owners."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from collections.abc import Iterator
from pathlib import Path
import re

from vcpi.models import TrackFields, is_deck_track
from vcpi.state_transport import NativeStateBudget, validate_native_state


PARAMETER_GROUPS = ("controls", "settings", "midi", "unused")
_CARDINAL_SETTINGS = frozenset((
    "bypass", "show_tooltips", "cable_opacity", "cable_tension",
    "room_brightness", "light_bloom", "knob_mode", "scroll_wheel_knob_control",
    "scroll_wheel_knob_sensitivity", "lock_module_positions", "update_rate_limit",
    "browser_sort", "browser_zoom", "invert_zoom", "auto_squeeze_module_positions",
))
_CARDINAL_NAMES = frozenset((
    "cardinal", "cardinalfx", "cardinalsynth", "cardinalmini", "cardinalnative",
))
_JUCE_MIDI_PARAMETER = re.compile(r"MIDI CC ([0-9]+)\|([0-9]+)")
_CARDINAL_MIDI_PARAMETER = re.compile(r"midi_ch_([0-9]+)_cc_([0-9]+)")


@dataclass(slots=True)
class ParameterSnapshot:
    range: tuple = ()
    kind: str = "float"
    label: str = ""
    units: str = ""
    valid_values: tuple = ()
    raw_value: float = 0.0
    string_value: str = ""
    is_automatable: bool = False
    is_boolean: bool = False
    is_discrete: bool = False



@dataclass(slots=True)
class PluginSnapshot:
    token: int
    name: str = ""
    descriptive_name: str = "n/a"
    manufacturer_name: str = "n/a"
    category: str = "n/a"
    version: str = "n/a"
    identifier: str = "n/a"
    reported_latency_samples: int = 0
    info_type: str = "Unknown"
    path_to_plugin_file: str = ""
    parameters: dict[str, ParameterSnapshot] = field(default_factory=dict)
    values: dict = field(default_factory=dict)
    native_state: bytes | None = None
    display_label: str = ""
    input_channels: int = 0

    def parameter_group(self, name: str) -> str:
        """Classify host controls using cached identity and published parameter labels.

        plugdata marks unused automation slots with ``(DISABLED)`` in its title.
        Cardinal has a fixed host-parameter interface for MIDI and window settings.
        Never infer visibility from a control's value or automation capability.
        """
        parameter = self.parameters[name]
        midi = _JUCE_MIDI_PARAMETER.fullmatch(parameter.label)
        if midi and 0 <= int(midi[1]) < 16 and 0 <= int(midi[2]) < 130:
            return "midi"
        plugin_name = self.name.casefold().replace(" ", "")
        manufacturer = self.manufacturer_name.casefold()
        if manufacturer == "plugdata" and plugin_name in {"plugdata", "plugdata-fx"}:
            if parameter.label.startswith("(DISABLED) "):
                return "unused"
            if name in {"bypass", "program"}:
                return "settings"
        elif manufacturer == "distrho" and plugin_name in _CARDINAL_NAMES:
            midi = _CARDINAL_MIDI_PARAMETER.fullmatch(name)
            if midi and 1 <= int(midi[1]) <= 16 and 0 <= int(midi[2]) < 130:
                return "midi"
            if name in _CARDINAL_SETTINGS:
                return "settings"
        return "controls"

    def parameter_items(self, group: str = "controls") -> Iterator[tuple[str, ParameterSnapshot]]:
        """Select cached parameters in plugin order, retaining the complete inventory."""
        if group not in (*PARAMETER_GROUPS, "all"):
            raise ValueError(f"unknown parameter group '{group}'")
        for name, parameter in self.parameters.items():
            if group == "all" or self.parameter_group(name) == group:
                yield name, parameter


@dataclass(slots=True)
class TrackSnapshot(TrackFields[PluginSnapshot]):
    """Control-process cache, never a native plugin or render-worker handle.

    Consumers treat this as read-only. RemoteAudioEngine replaces the track
    list on full publication and mutates current entries under state_lock for
    incremental updates. Hold that lock for coherent multi-field reads.
    """


_TRACK_FIELDS = tuple(f.name for f in fields(TrackSnapshot))


def plain_value(value, value_type=None):
    """Strip native-backed scalar subclasses before caching or sending them."""
    if value_type is bool:
        return bool(value)
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    raise TypeError(f"unsupported parameter value type: {type(value).__name__}")


def _attr(obj, name, default=None):
    try:
        value = getattr(obj, name, default)
        return default if value is None else value
    except Exception:
        return default


def capture_plugin(plugin, values, readers, *, capture_native_state=False, deck_status=None):
    """Inspect metadata; capture opaque state only at an explicit save barrier."""
    if isinstance(plugin, PluginSnapshot):
        return (plugin if capture_native_state or plugin.native_state is None
                else replace(plugin, native_state=None))
    refresh_metadata = _attr(plugin, "_refresh_metadata")
    if refresh_metadata is not None:
        refresh_metadata()
    path = str(_attr(plugin, "_vcpi_path", _attr(plugin, "path_to_plugin_file", "")))
    snapshot = PluginSnapshot(
        token=id(plugin),
        name=str(_attr(plugin, "name", Path(path).stem or type(plugin).__name__)),
        descriptive_name=str(_attr(plugin, "descriptive_name", "n/a")),
        manufacturer_name=str(_attr(plugin, "manufacturer_name", "n/a")),
        category=str(_attr(plugin, "category", "n/a")),
        version=str(_attr(plugin, "version", "n/a")),
        identifier=str(_attr(plugin, "identifier", "n/a")),
        reported_latency_samples=int(_attr(plugin, "reported_latency_samples", 0)),
        input_channels=int(_attr(plugin, "input_channels", 0)),
        info_type=str(_attr(plugin, "info_type", "Unknown")),
        path_to_plugin_file=path,
        display_label=str(_attr(plugin, "_vcpi_label", "")),
    )
    if capture_native_state:
        state = plugin.get_state()
        snapshot.native_state = None if state is None else validate_native_state(state)
    raw_readers = {}
    for name, parameter in _attr(plugin, "parameters", {}).items():
        name = str(name)
        kind = _attr(parameter, "kind", "float")
        value_type = bool if kind == "bool" else str if kind == "enum" else float
        raw = parameter
        raw_readers[name] = raw
        bounds = tuple(None if bound is None else plain_value(bound)
                       for bound in _attr(parameter, "range", ()))
        snapshot.parameters[name] = ParameterSnapshot(
            range=bounds,
            kind=kind,
            label=str(_attr(parameter, "label", "")),
            units=str(_attr(parameter, "units", "")),
            valid_values=tuple(str(value) for value in _attr(parameter, "valid_values", ())),
            raw_value=float(_attr(raw, "raw_value", 0)),
            string_value=str(_attr(raw, "string_value", "")),
            is_automatable=bool(_attr(raw, "is_automatable", False)),
            is_boolean=bool(_attr(raw, "is_boolean", False)),
            is_discrete=bool(_attr(raw, "is_discrete", False)),
        )
        try:
            value = (parameter.value if hasattr(parameter, "value")
                     else getattr(plugin, name))
            snapshot.values[name] = plain_value(value, value_type)
        except Exception:
            pass
    if deck_status is not None:
        _apply_deck_parameters(snapshot, deck_status)
    values[id(plugin)] = dict(snapshot.values)
    readers[id(plugin)] = raw_readers
    return snapshot


def apply_deck_status(track, status):
    """Refresh transport and typed parameter caches from one applied snapshot."""
    track.deck.update((key, value) for key, value in status.items() if key != "parameters")
    _apply_deck_parameters(track.plugin, status)


def _apply_deck_parameters(plugin, status):
    """The native index parameter is a request; only status identifies the applied slot."""
    metadata = status.get("parameters")
    if metadata is not None and plugin.parameters != metadata:
        plugin.parameters = metadata
    for name in ("index", "seek", "nudge", "play", "pitch", "sync", "phase_offset", "loop", "loop_bars"):
        if name == "seek" and "position" in status:
            value = status["position"]
        elif name == "loop" and "loop_state" in status:
            value = status["loop_state"] in ("armed", "looping", "resize queued")
        elif name in status:
            value = status[name]
        else:
            continue
        plugin.values[name] = value
        descriptor = plugin.parameters.get(name)
        if descriptor is not None:
            descriptor.string_value = str(value)
            if len(descriptor.range) == 2:
                low, high = descriptor.range
                if low is not None and high is not None and high > low:
                    descriptor.raw_value = (float(value) - low) / (high - low)


def capture_state(owner, generations, epoch, devices, cached_master_effects=None,
                  *, capture_native_state=False, replacement=None):
    """Copy remote track state; inspect native plugins only when stopped."""
    from vcpi.audio import backend

    engine = owner.engine
    if engine.running and cached_master_effects is None:
        raise RuntimeError("native metadata capture requires stopped audio")
    values, readers = {}, {}
    budget = NativeStateBudget() if capture_native_state else None

    def capture(plugin, deck_status=None):
        snapshot = capture_plugin(plugin, values, readers, capture_native_state=capture_native_state,
                                  deck_status=deck_status)
        if budget is not None:
            # Charge the collected track chunks before reading live master FX.
            budget.add_plugin(snapshot)
        return snapshot

    tracks = []
    for index, track in enumerate(engine.tracks):
        generation = generations[index]
        if replacement is not None and replacement[0] == index:
            track = replacement[1]
            generation += 1
        if track is None:
            tracks.append(None)
            continue
        if engine.running and track.render_owner is None:
            raise RuntimeError("native track metadata capture requires stopped audio")
        record = {
            "plugin": capture(track.plugin, track.deck if is_deck_track(track) else None),
            "effects": [capture(effect) for effect in track.effects],
            "midi_channels": set(track.midi_channels),
            "gain": float(track.gain),
            "muted": bool(track.muted),
            "solo": bool(track.solo),
            "enabled": bool(track.enabled),
            "deck": dict(track.deck),
            "generation": generation,
            "worker_realtime": dict(track.worker_realtime),
        }
        # Forward the rest of the published schema, not the live object's
        # attributes. New shared fields cannot silently revert to defaults.
        for name in _TRACK_FIELDS:
            if name not in record:
                record[name] = getattr(track, name)
        tracks.append(record)
    effects = engine.master_effects if cached_master_effects is None else cached_master_effects
    master_effects = [capture(effect) for effect in effects]
    if cached_master_effects is None:
        engine.parameter_values = values
        engine.parameter_readers = readers
    return {
        "epoch": epoch,
        "tracks": tracks,
        "master_effects": master_effects,
        "master_gain": float(engine.master_gain),
        "channel_map": dict(engine.channel_map),
        "backend_label": engine.backend_label,
        "output_realtime": dict(engine.output_realtime),
        "audio_output_name": owner.audio_output_name,
        "audio_output_index": engine.output_index,
        "output_channels": engine.output_channels,
        "input_channels": engine.input_channels,
        "render_workers": engine.render_workers,
        "audio_devices": devices,
        "native_dependencies": {"native": backend.HAS_NATIVE},
    }


def detach_native_state(state) -> dict[int, bytes]:
    """Take checkpoint bytes out of a reply before publishing its live metadata."""
    chunks = {}

    def take(plugin):
        if plugin.native_state is not None:
            chunks[plugin.token] = plugin.native_state
            plugin.native_state = None

    for record in state["tracks"]:
        if record is not None:
            take(record["plugin"])
            for effect in record["effects"]:
                take(effect)
    for effect in state["master_effects"]:
        take(effect)
    return chunks


def hydrate_tracks(records) -> list[TrackSnapshot | None]:
    return [TrackSnapshot(**record) if record is not None else None for record in records]
