"""Validate the on-disk session before touching the live set."""

from dataclasses import dataclass
from typing import Any

from vcpi.audio.cue import DEFAULT_CUE_STATUS
from vcpi.audio.routes import AudioRoute
from vcpi.deck_bank import validate_loop_bpm
from vcpi.link import validate_bpm
from vcpi.models import MAX_DELAY_MS, NUM_TRACKS

from .snapshot import SESSION_VERSION

_TRACK_INDICES = {str(index + 1): index for index in range(NUM_TRACKS)}


@dataclass(frozen=True)
class RestorePlan:
    focus: int
    bpm: float | None
    clock_source: str
    link_enabled: bool
    master_gain: float | None
    master: AudioRoute | str | None
    keep_master: bool
    direct_outputs: dict[int, AudioRoute]
    track_inputs: dict[int, AudioRoute]
    cue: AudioRoute | None
    cue_armed: bool
    cue_level: float
    cue_mix: float
    tracks: list[dict[str, Any] | None]
    master_effects: list[dict[str, Any]]
    routing: dict[int, int]
    sequences: list[Any]
    connections: dict[str, Any]
    skip_settings: frozenset[str]


def _object(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _array(value, field, *, entries=None):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    if entries is not None and not all(isinstance(item, entries) for item in value):
        raise ValueError(f"{field} contains an invalid entry")
    return value


def _number(value, field, maximum, *, minimum=0):
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be a number between {minimum:g} and {maximum:g}")
    return value


def _route(value, field, *, is_input=False):
    try:
        return AudioRoute.from_saved(value, is_input=is_input)
    except ValueError as exc:
        raise ValueError(f"{field}: {exc}") from exc


def _track_routes(connections, name):
    field = f"connections.{name}"
    routes = {}
    for track, value in _object(connections.get(name, {}), field).items():
        if track not in _TRACK_INDICES:
            raise ValueError(f"{field}: invalid track {track!r}; expected 1 to {NUM_TRACKS}")
        route = _route(value, f"{field}.{track}", is_input=name == "track_inputs")
        if route is None:
            raise ValueError(f"{field}.{track} requires an audio route")
        routes[_TRACK_INDICES[track]] = route
    return routes


def parse_session(data, skip_settings=()) -> RestorePlan:
    data = _object(data, "session")
    version = data.get("version")
    if type(version) is not int or version != SESSION_VERSION:
        raise ValueError(f"Unsupported session version {version!r}; only format {SESSION_VERSION} is supported")

    skip_settings = frozenset(skip_settings)
    focus = data.get("focus", 1)
    if type(focus) is not int or not 1 <= focus <= NUM_TRACKS:
        raise ValueError(f"focus must be an integer between 1 and {NUM_TRACKS}")
    bpm = validate_bpm(data["bpm"]) if "bpm" in data and "bpm" not in skip_settings else None
    clock_source = data.get("clock_source", "auto")
    if "clock_source" not in skip_settings and clock_source not in ("auto", "internal", "link", "beatstep"):
        raise ValueError("clock_source must be auto, internal, link, or beatstep")
    link_enabled = data.get("link_enabled", False)
    if "link" not in skip_settings and type(link_enabled) is not bool:
        raise ValueError("link_enabled must be a boolean")
    master_gain = (_number(data["master_gain"], "master_gain", 3.4028234663852886e38)
                   if "master_gain" in data else None)

    tracks = _array(data.get("tracks", []), "tracks", entries=(dict, type(None)))
    if len(tracks) > NUM_TRACKS:
        raise ValueError(f"tracks must contain at most {NUM_TRACKS} entries")
    for i, track in enumerate(tracks, 1):
        if track is None:
            continue
        name = track.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError(f"track {i} name must be a string or null")
        for field in ("enabled", "muted", "solo"):
            if field in track and type(track[field]) is not bool:
                raise ValueError(f"track {i} {field} must be a boolean")
        if "delay_ms" in track:
            _number(track["delay_ms"], f"track {i} delay_ms", MAX_DELAY_MS, minimum=-MAX_DELAY_MS)
        _array(track.get("effects", []), f"track {i} effects", entries=dict)
        if track.get("kind") in ("deck", "loop"):
            deck = track.get("deck")
            if isinstance(deck, dict) and type(deck.get("sync_filter", True)) is not bool:
                raise ValueError("deck sync_filter must be a boolean")
            if track["kind"] == "loop":
                deck = _object(deck, f"track {i} loop deck")
                entries = _array(deck.get("tracks"), f"track {i} loop tracks", entries=dict)
                for entry in entries:
                    validate_loop_bpm(entry.get("loop_bpm"))
                if not entries and (deck.get("track_id") or deck.get("song_states")):
                    raise ValueError(f"track {i} empty loop cannot have a saved song")
    master_effects = _array(data.get("master_effects", []), "master_effects", entries=dict)
    sequences = _array(data.get("sequences", []), "sequences")

    channels = {str(n) for n in range(1, 17)}
    routing = {}
    for channel, track in _object(data.get("routing", {}), "routing").items():
        if channel not in channels or type(track) is not int or not 1 <= track <= NUM_TRACKS:
            raise ValueError(f"invalid MIDI routing: channel {channel!r} to track {track!r}")
        routing[int(channel) - 1] = track - 1

    connections = _object(data.get("connections", {}), "connections")
    if "midi_inputs" in connections and "midi_input" not in skip_settings:
        ports = _array(connections["midi_inputs"], "connections.midi_inputs", entries=str)
        if not all(port.strip() for port in ports):
            raise ValueError("connections.midi_inputs must contain nonempty port names")
    for field, option in (("midi_mix_in", "midimix_input"), ("midi_mix_out", "midimix_output"),
                          ("beatstep_in", "beatstep_input"), ("xonek2_in", None), ("xonek2_out", None)):
        port = connections.get(field)
        if option not in skip_settings and port is not None and not isinstance(port, str):
            raise ValueError(f"connections.{field} must be a port name or null")
    if "beatstep_input" not in skip_settings:
        exact = connections.get("beatstep_in_exact", False)
        if type(exact) is not bool:
            raise ValueError("connections.beatstep_in_exact must be a boolean")
        if exact and not (connections.get("beatstep_in") or "").strip():
            raise ValueError("connections.beatstep_in_exact requires a nonempty BeatStep port name")

    cue = _object(data.get("headphone_cue", {}), "headphone_cue")
    cue_level = _number(cue.get("level", DEFAULT_CUE_STATUS.level), "headphone_cue.level", 1)
    cue_mix = _number(cue.get("mix", DEFAULT_CUE_STATUS.mix), "headphone_cue.mix", 1)
    cue_device = _route(cue.get("device"), "headphone_cue.device")
    cue_armed = cue.get("armed", False)
    if type(cue_armed) is not bool or (cue_armed and cue_device is None):
        raise ValueError("headphone_cue.armed must be a boolean and needs a device when true")
    keep_master = "output" in skip_settings or "audio_output" not in connections
    master = None
    if not keep_master:
        output = connections["audio_output"]
        if isinstance(output, dict) and output.keys() == {"selector"}:
            master = output["selector"]
            if not isinstance(master, str) or not master.strip():
                raise ValueError("connections.audio_output.selector must be a nonempty endpoint name")
        else:
            master = _route(output, "connections.audio_output")

    direct_outputs = _track_routes(connections, "direct_outputs")
    track_inputs = _track_routes(connections, "track_inputs")

    return RestorePlan(focus - 1, bpm, clock_source, link_enabled, master_gain,
                       master, keep_master, direct_outputs, track_inputs,
                       cue_device, cue_armed, cue_level, cue_mix,
                       tracks, master_effects, routing, sequences, connections, skip_settings)
