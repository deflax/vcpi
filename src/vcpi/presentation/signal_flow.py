"""Build signal flow views from cached state and explicit live audio diagnostics."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from textwrap import wrap
from typing import NamedTuple

from vcpi.controllers.akai_midimix import midimix_bindings
from vcpi.controllers.beatstep_pro import PROFILE_NOTE, SEQUENCE_TRACKS
from vcpi.controllers.midi_input import (
    DECK_LOOP_BARS_CC, DECK_NOTE_BINDINGS, DECK_PITCH_CC, DECK_SELECT_CC,
)
from vcpi.controllers.xone_k2 import CHANNEL as XONE_K2_CHANNEL
from vcpi.deck_bank import (
    DECK_GRID_LABELS, DECK_LOOP_BARS_BY_LABEL, current_song_label, deck_loop_bars_label, playlist_by_bpm,
)
from vcpi.models import NUM_TRACKS, is_deck_track, is_empty_loop
from vcpi.presentation.health import (
    deck_selection_failed, first_solo, master_mix_blocker, output_health, track_source_blocker,
)
from vcpi.presentation.plugin_info import plugin_metadata_rows
from vcpi.presentation.show_request import select_flow_sections
from vcpi.presentation.status import cue_source_label, format_audio_route, format_realtime
from vcpi.presentation.terminal_text import terminal_literal
from vcpi.sequencer import NUM_SEQ_BANKS, midi_to_note_name


_BINDING_STATES = {
    "mapped": "healthy", "disconnected": "warning", "unbound": "neutral",
    "unsupported": "warning", "unavailable": "warning",
}
_CONTROLLER_NAMES = {"midimix": "MIDI Mix", "beatstep": "BeatStep Pro", "xonek2": "Xone:K2"}
_CONTROLLER_DESCRIPTIONS = {
    "midimix": "Fixed CC/note map; all input channels. Device template not verified.",
    "beatstep": PROFILE_NOTE,
    "xonek2": "All Controls latching, red only. Device mode not verified.",
}


def plugin_name(plugin) -> str:
    if plugin is None:
        return "no instrument"
    return plugin.display_label or plugin.name or Path(plugin.path_to_plugin_file).stem or "Unknown"


def _value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _section(section_id, title, columns, rows, *, states=None, parent=None) -> dict:
    result = {"id": section_id, "title": title, "columns": list(columns),
              "rows": [[str(cell) for cell in row] for row in rows]}
    if parent is not None:
        result["parent"] = parent
    result["cell_states"] = [
        [None] * (len(columns) - 1) + [state]
        for state in (states if states is not None else [None] * len(rows))
    ]
    return result


def _target(tracks, index) -> str:
    if index is None:
        return "unlinked"
    track = tracks[index]
    label = ("empty" if track is None else current_song_label(track.deck, track.source_type.capitalize())
             if is_deck_track(track) else track.name)
    return f"Track {index + 1}: {label}"


def _source(track) -> str:
    if track is None:
        return "empty"
    if is_deck_track(track):
        title = current_song_label(track.deck, "empty" if is_empty_loop(track) else "loading")
        return f"{track.source_type.capitalize()}: {title}"
    return plugin_name(track.plugin)


def _chain(track) -> str:
    if track is None:
        return "empty"
    return " -> ".join([_source(track), *map(plugin_name, track.effects)])


def effect_chain(effects) -> str:
    return " -> ".join(map(plugin_name, effects)) or "no FX"


class TrackFlow(NamedTuple):
    state: tuple[str, str]
    mix_blocker: str | None = None
    direct: bool = False
    master: bool = False
    cue_tap: str = ""
    blocked_at: str | None = None

    @property
    def paths(self) -> list[str]:
        return [name for name, eligible in (("master", self.master), ("direct", self.direct),
                                             ("cue", self.cue_tap)) if eligible]


def track_flow(track, solo, health, master_gain, index, focus, *, detailed=False) -> TrackFlow:
    """Classify all taps for one track; cue follows the daemon's focus, not the viewer."""
    if track is None and not detailed:
        return TrackFlow(("empty", "neutral"), blocked_at="source")
    if blocker := track_source_blocker(track, health, detailed=detailed):
        return TrackFlow(blocker, blocked_at="output" if health.stream.failure else "source")
    if not health.stream.running:
        return TrackFlow(("audio stopped", "warning"), blocked_at="output")
    mix_blocker = master_mix_blocker(track, solo, master_gain, detailed=detailed)
    direct = index in health.direct
    master = health.master is not None and mix_blocker is None
    cue_tap = ""
    cue = health.cue
    cue_on = health.cue_state == "on"
    focused_tap = index == focus and cue.mix < 1
    master_tap = cue.mix > 0 and mix_blocker is None
    if cue_on and cue.level > 0:
        if focused_tap:
            cue_tap = "focused track + master mix" if master_tap else "focused track"
        elif master_tap:
            cue_tap = "master mix"
    if direct or master or cue_tap:
        return TrackFlow(("eligible", "healthy"), mix_blocker, direct, master, cue_tap)
    if cue_on and cue.level == 0 and (focused_tap or master_tap) and not health.master:
        return TrackFlow(("cue level zero", "warning"), mix_blocker, blocked_at="mixer")
    if mix_blocker and (health.master or (cue_on and cue.level > 0 and cue.mix > 0)):
        return TrackFlow((mix_blocker, "warning"), mix_blocker, blocked_at="mixer")
    return TrackFlow(("no active output path", "warning"), mix_blocker, blocked_at="output")


def _pattern(bank) -> str:
    if bank is None or not bank.notes:
        return "empty pattern"
    return " ".join(f"{midi_to_note_name(note)} ({note})" for note in bank.notes)


def _ordered_bindings(bindings):
    return sorted(bindings, key=lambda binding: binding.track if binding.track is not None else NUM_TRACKS + 1)


def _binding_row(binding):
    value = binding.value or "-"
    state = binding.availability
    for label, content in (("range", binding.range), ("mode", binding.mode),
                           ("feedback", binding.feedback)):
        if content:
            value += f"; {label}: {content}"
    if binding.reason:
        state += f": {binding.reason}"
    return [binding.control, binding.message, binding.target, value, state]


def _beatstep_routes(beatstep, port, tracks, statuses=None):
    routes = {}
    for name, channel, target in zip(
            ("SEQ1", "SEQ2", "DRUM"), beatstep.profile.sequence_channels, SEQUENCE_TRACKS):
        track = tracks[target]
        # The flow report also describes downstream audio. MIDI Setup only
        # shows whether this note route is mapped, not whether its audio is audible.
        if statuses is not None:
            state, token = statuses[target]
        elif track is None:
            state, token = "unavailable: empty track", "warning"
        else:
            state, token = "mapped", "healthy"
        if is_deck_track(track):
            state, token = f"unsupported: {track.source_type} ignores sequencer notes", "warning"
        if not port:
            state = ("disconnected: controller input disconnected" if statuses is None and state == "mapped"
                     else "disconnected; " + state)
            token = "warning" if token != "error" else token
        routes[target] = ([name, f"ch {channel + 1}", _target(tracks, target), "-", state], token)
    return routes


def build_controller_snapshot(host, key: str) -> dict:
    """Read one expected controller map without discovering ports or requesting live state."""
    if not isinstance(key, str) or key not in _CONTROLLER_NAMES:
        raise ValueError("choose a MIDI controller: midimix, beatstep or xonek2")
    midi, engine = host.midi, host.engine
    controller = getattr(midi, key)
    port = controller.input_port_name
    rows = []
    if key == "beatstep":
        preferred_input = getattr(midi, "preferred_beatstep_input", None)
        led = None
        # A MIDI callback may publish an engine failure while holding the binding lock.
        bindings = controller.control_bindings()
        with getattr(engine, "state_lock", nullcontext()):
            routes = _beatstep_routes(controller, port, engine.tracks)
        rows.extend(row for row, _ in routes.values())
    else:
        preferred = getattr(midi, f"preferred_{key}_ports", {})
        preferred_input = preferred.get("input")
        output = controller.output_port_name
        led = {"port": output, "preferred": preferred.get("output")}
        if key == "midimix":
            with getattr(engine, "state_lock", nullcontext()):
                focus, _ = host.track_focus.snapshot()
                bindings = midimix_bindings(engine, port, output, focus, controller.bank_offset)
        else:
            bindings = controller.control_bindings()
    rows.extend(_binding_row(binding) for binding in _ordered_bindings(bindings))
    return {
        "controller": key, "title": _CONTROLLER_NAMES[key], "description": _CONTROLLER_DESCRIPTIONS[key],
        "input": {"port": port, "preferred": preferred_input}, "led": led, "rows": rows,
    }


def _effect_section(section_id, title, plugin):
    return _section(section_id, title, ["Field", "Value"], plugin_metadata_rows(plugin))


def build_flow_snapshot(host) -> dict:
    """Observe published caches under the snapshot lock, without owner requests."""
    engine = host.engine
    # MIDI callbacks may report an audio failure while holding these locks.
    beatstep_bindings = host.midi.beatstep.control_bindings()
    xonek2_bindings = host.midi.xonek2.control_bindings()
    with getattr(engine, "state_lock", nullcontext()):
        return _build_flow_snapshot(host, engine, beatstep_bindings, xonek2_bindings)


def build_audio_snapshot(host) -> dict:
    """Fetch live diagnostics only for an explicit audio view."""
    output_summary, = select_flow_sections(build_flow_snapshot(host), "audio")
    sections = build_audio_diagnostics(host)
    for section in sections:
        section["parent"] = "audio"
    sections.append(sections.pop(0))  # show audio lists tracks before the engine.
    sections.append(output_summary)
    return {"title": "vcpi Audio", "sections": sections}


def build_audio_diagnostics(host) -> list[dict]:
    """Sample the owner once, without consulting routing or plugin state."""
    engine = host.engine
    columns = ("Field", "Value")
    stream_format = f"{engine.sample_rate} Hz; {engine.buffer_size} frames"
    try:
        diagnosis = engine.request("diagnose")
    except Exception as error:
        rows = [("Unavailable", str(error) or type(error).__name__), ("Configured format", stream_format)]
        return [_section("audiolive", "Live audio diagnostics", columns, rows, states=["warning", None])]

    output = diagnosis["output"]
    # Native stats retain the previous endpoint after the stream stops.
    device = (f"{output['output_name'] or 'unknown'} (index {output['output_index']})"
              if output["running"] else "closed")
    rows = [
        ("Backend", output["backend_label"]),
        ("Stream running", _value(output["running"])),
        ("Primary device", device),
        ("Stream format" if output["running"] else "Configured format", stream_format),
    ]
    if output["running"]:
        rows.extend([
            ("Primary output channels", output.get("output_channels", "unavailable")),
            ("Primary input channels", output.get("input_channels", "unavailable")),
        ])
    rows.extend([
        ("Master gain", f"{output['master_gain']:.3f}"),
        ("Realtime", format_realtime(output["realtime"])),
        ("Callbacks", output["callback_count"]),
        ("Render errors", output["render_errors"]),
        ("Underruns", output["underruns"]),
        ("Deadline misses", output["deadline_misses"]),
        ("Primary output peak", _value(output["output_peak"])),
    ])
    if not diagnosis["tracks"]:
        rows.append(("Tracks", "No loaded tracks."))
    live = _section("audiolive", "Live audio diagnostics", columns, rows)
    live["description"] = (
        "Peaks are lifetime absolute-sample high-water marks, not current levels. Primary output peak "
        "covers only the primary output callback since audio-owner creation, not separate outputs. "
        "Track peaks are measured after inserts, before the mixer, since each track was created."
    )
    sections = [live]
    for track in diagnosis["tracks"]:
        index = track["index"]
        rows = [
            ("Gain", f"{track['gain']:.3f}"),
            ("Muted", _value(track["muted"])),
            ("Solo", _value(track["solo"])),
            ("MIDI sent", track["midi_sent"]),
            ("MIDI consumed", track["midi_consumed"]),
            ("MIDI pending", track["midi_pending"]),
            ("Missing blocks", track["misses"]),
            ("Audio peak", _value(track["audio_peak"])),
            ("Worker failure", track["worker_failure"] or "none"),
            ("Realtime", format_realtime(track["realtime"])),
        ]
        sections.append(_section(f"audiotrack{index}", f"Track {index} — {track['name']}",
                                 columns, rows))
    return sections


def _build_flow_snapshot(host, engine, beatstep_bindings, xonek2_bindings):
    tracks = list(engine.tracks)
    channel_map = dict(host.channel_map)
    master_effects = list(engine.master_effects)
    master_gain = engine.master_gain
    health = output_health(host)
    running, failure = health.stream.running, health.stream.failure
    solo = first_solo(tracks)
    focus, _ = host.track_focus.snapshot()
    track_flows = [track_flow(track, solo, health, master_gain, index, focus)
                   for index, track in enumerate(tracks)]
    statuses = [flow.state for flow in track_flows]
    inputs = [ctrl.port_name for ctrl in host.midi.inputs]
    open_names = [name for name in inputs if name]
    midimix_input = host.midi.midimix.input_port_name
    midimix_output = host.midi.midimix.output_port_name
    beatstep_input = host.midi.beatstep.input_port_name
    xonek2 = host.midi.xonek2
    xonek2_output = xonek2.output_port_name
    bindings = {
        "midimix": midimix_bindings(engine, midimix_input, midimix_output,
                                   focus, host.midi.midimix.bank_offset),
        "beatstep": beatstep_bindings,
        "xonek2": xonek2_bindings,
    }
    ports = {"midimix": midimix_input, "beatstep": beatstep_input, "xonek2": xonek2.input_port_name}
    banks = list(host.sequencer.banks)
    sample = host.timeline.cached_snapshot
    sequencer_running = host.sequencer._running and sample.running
    clock = f"{sample.active_source}; {_value(sample.bpm)} BPM; {sample.status}"
    output = format_audio_route(health.master)
    backend = engine.backend_label or "not opened"
    audio_state = "failed" if failure else "running" if running else "stopped"
    master_state = "failed" if failure else "running" if health.master else "stopped"
    master_token = "error" if failure else "healthy" if health.master else "warning"
    audio_token = "error" if failure else "healthy" if running else "warning"
    stream = f"{engine.sample_rate} Hz; {engine.buffer_size} frames; {engine.output_channels} channels"
    master_chain = effect_chain(master_effects)
    routes = [[channel + 1 for channel in range(16) if channel_map.get(channel) == index]
              for index in range(NUM_TRACKS)]
    linked_banks = [[number + 1 for number, bank in enumerate(banks)
                     if bank is not None and bank.linked_track == index]
                    for index in range(NUM_TRACKS)]

    overview, overview_states = [], []
    problem_parts = []
    gain_values = {"Master": _value(master_gain)}
    for index, track in enumerate(tracks):
        source = _source(track)
        if track is not None and track.effects:
            source += f" +{len(track.effects)} FX"
        route = []
        if routes[index]:
            route.append("ch " + ",".join(map(str, routes[index])))
        if linked_banks[index]:
            route.append("bank " + ",".join(map(str, linked_banks[index])))
        stage = f"Track {index + 1}"
        if track is not None:
            gain_values[stage] = _value(track.gain)
            if is_deck_track(track) and deck_selection_failed(track.deck):
                problem_parts.append(f"{stage}: {track.source_type} selection failed")
        flow = track_flows[index]
        state, token = flow.state
        if paths := flow.paths:
            state = "eligible: " + "/".join(paths)
        overview.append([stage, source, "; ".join(route) or "-", state])
        overview_states.append(token)
    connected = [_CONTROLLER_NAMES[key] for key, port in ports.items() if port]
    problems = sum(track is not None and token in {"warning", "error"}
                   for track, (_, token) in zip(tracks, statuses))
    if failure:
        problem_parts.append("audio owner failed")
    elif not running:
        problem_parts.append("audio stopped")
    if master_gain == 0:
        problem_parts.append("master gain zero")
    if problems:
        problem_parts.append(f"{problems} blocked track{'s' if problems != 1 else ''}")
    overview.extend([
        ["Master", master_chain, f"gain {gain_values['Master']}", "gain zero" if master_gain == 0 else audio_state],
        ["Master output", output, f"{engine.sample_rate} Hz", master_state],
        ["Controls", ", ".join(connected) or "none connected", f"{len(open_names)} MIDI inputs", "connected" if connected else "-"],
        ["Clock", clock, "sequencer", "running" if sequencer_running else "stopped"],
        ["Problems", "; ".join(problem_parts) or "none cached", "", "see track/audio" if problem_parts else "-"],
    ])
    overview_states.extend(["warning" if master_gain == 0 else audio_token, master_token,
                            "healthy" if connected else "neutral",
                            None,
                            "error" if failure else "warning" if problem_parts else "neutral"])
    overview_section = _section("overview", "Overview", ["Stage", "Source / path", "Routes / value", "State"],
                                overview, states=overview_states)
    overview_section["description"] = "Cached eligibility only; not live meters or hardware verification."
    overview_section["gain_values"] = gain_values
    sections = [overview_section]

    midi_rows, midi_states = [], []
    def midi_row(source, target, state, token=None):
        midi_rows.append([source, target, state])
        midi_states.append(token)

    if not inputs:
        midi_row("Inputs", "none", "no generic input", "neutral")
    for name in inputs:
        midi_row("Generic input", name or "disconnected", "shared .midi_in map" if name else "disconnected",
                 "healthy" if name else "warning")
    for channel in range(16):
        target = channel_map.get(channel)
        state, token = statuses[target] if target is not None else ("unused", "neutral")
        if target is not None and not open_names:
            state += "; no input"
            token = "warning" if token != "error" else token
        midi_row(f"MIDI channel {channel + 1}", _target(tracks, target), state, token)
    unused = sum(channel_map.get(channel) is None for channel in range(16))
    midi_row("Unused channels", str(unused), "unlinked", "neutral")
    midi_row("Sequencer", "direct bank links", "running" if sequencer_running else "stopped")
    midi_row("Clock", clock, "cached; four-beat bar grid")
    midi_row("Position", "confirmed" if sample.position_confirmed else "unconfirmed", "cached clock position")
    for index in range(NUM_SEQ_BANKS):
        bank = banks[index] if index < len(banks) else None
        target = bank.linked_track if bank is not None else None
        state, token = statuses[target] if target is not None else ("unlinked", "neutral")
        state += "; " + _pattern(bank)
        if bank is not None:
            state += f"; velocity {bank.velocity}"
        midi_row(f"Sequencer bank {index + 1}", _target(tracks, target), state, token)
    for note, action in DECK_NOTE_BINDINGS.items():
        midi_row(f"Deck note {note}", action,
                 "routed generic MIDI; note release ends nudge" if note in (63, 64)
                 else "routed generic MIDI; press only")
    midi_row(f"Deck CC {DECK_PITCH_CC}", "pitch -16 .. +16%", "linear 0-127")
    midi_row(f"Deck CC {DECK_SELECT_CC}", "select by BPM", "slowest to fastest, scaled 0-127")
    midi_row(f"Deck CC {DECK_LOOP_BARS_CC}", "loop_bars", " / ".join(DECK_LOOP_BARS_BY_LABEL))
    sections.append(_section("midi", "MIDI routing & sequencer", ["Source / route", "Destination", "State"],
                             midi_rows, states=midi_states))

    beatstep_routes = _beatstep_routes(host.midi.beatstep, beatstep_input, tracks, statuses)

    track_bindings = [[] for _ in tracks]
    master_bindings = []
    for key, controller_bindings in bindings.items():
        name, port = _CONTROLLER_NAMES[key], ports[key]
        bound = sum(binding.availability in {"mapped", "disconnected"} for binding in controller_bindings)
        inactive = len(controller_bindings) - bound
        rows = [["Input", "-", port or "-", f"{bound} bound; {inactive} inactive",
                 "connected" if port else "disconnected"]]
        states = ["healthy" if port else "warning"]
        if key == "beatstep":
            for row, token in beatstep_routes.values():
                rows.append(row)
                states.append(token)
        for binding in _ordered_bindings(controller_bindings):
            row = _binding_row(binding)
            token = _BINDING_STATES[binding.availability]
            rows.append(row)
            states.append(token)
            if binding.track is not None:
                track_bindings[binding.track - 1].append((name, row, token))
            elif key == "midimix":
                master_bindings.append((row, token))
        if key == "midimix":
            rows.append(["LED output", "channel 1", midimix_output or "disconnected",
                         "cached mute / solo / focus / bank",
                         "connected" if midimix_output else "disconnected"])
            states.append("healthy" if midimix_output else "warning")
        elif key == "xonek2":
            rows.append(["LED output", f"channel {XONE_K2_CHANNEL}", xonek2_output or "disconnected",
                         "clock beat / focus / clipping / loop / play / cue / sync / jump / Encoder Shift / Phones Shift",
                         "connected" if xonek2_output else "disconnected"])
            states.append("healthy" if xonek2_output else "warning")
        section = _section(f"midi{key}", name,
                           ["Control", "Message", "Target", "Cached value", "State"], rows,
                           states=states, parent="midi")
        section["description"] = _CONTROLLER_DESCRIPTIONS[key]
        sections.append(section)

    audio_rows = [["Backend", backend, "cached configuration"],
                  ["Master mix", f"track sum -> {master_chain} -> gain {_value(master_gain)}",
                   "gain zero" if master_gain == 0 else "internal bus; before hardware routing"]]
    audio_states = [None, "warning" if master_gain == 0 else None]
    cue = health.cue
    cue_device = format_audio_route(cue.route or cue.preferred_route)
    if health.cue_state == "failed":
        cue_state, cue_token = cue.error, "error"
    elif health.cue_state == "waiting":
        cue_state, cue_token = "waiting", "warning"
    elif health.cue_state == "closed":
        cue_state, cue_token = "not opened", "neutral"
    elif health.cue_state == "off":
        cue_state, cue_token = "disarmed", "neutral"
    else:
        source = cue_source_label(cue.mix, _target(tracks, focus))
        cue_state = f"{source}; level {_value(cue.level)}; mix {_value(cue.mix)}"
        cue_token = "healthy"
        if cue.level == 0:
            cue_state += "; level zero"
            cue_token = "warning"
        elif not any(flow.cue_tap for flow in track_flows):
            cue_state += "; no eligible track input"
            cue_token = "warning"
    preferences = getattr(host.outputs, "direct_preferences", {}).copy()
    errors = getattr(host.outputs, "direct_errors", {})
    direct_outputs = {}
    for index in sorted(preferences.keys() | health.direct.keys()):
        route = health.direct.get(index)
        destination = format_audio_route(route or preferences[index])
        if route:
            state, token = "active; post-insert, pre-EQ/fader", "healthy"
        else:
            error = errors.get(index)
            state, token = f"waiting: {error}" if error else "waiting", "warning"
        direct_outputs[index] = (destination, state, token)
        audio_rows.append([f"Track {index + 1} direct", destination, state])
        audio_states.append(token)
    input_preferences = getattr(host.outputs, "input_preferences", {}).copy()
    for index, preference in sorted(input_preferences.items()):
        state = host.outputs.input_status(index, running=running)
        audio_rows.append([f"Track {index + 1} input", format_audio_route(preference), state])
        audio_states.append("healthy" if state in ("feeding source plugin", "ready for loop recording") else "warning")
    audio_rows.append(["Scope", "cached owner health", "no live meters"])
    audio_states.append(None)
    mode = "full duplex" if getattr(engine, "input_channels", 0) else "playback only"
    audio_rows.extend([
        ["Primary stream", stream, f"{audio_state}; {mode}"],
        ["Master output", output, master_state],
        ["Headphone cue", cue_device, cue_state],
        ["Problems", failure or ("audio stopped" if not running else "none cached"), audio_state],
    ])
    audio_states.extend([audio_token, master_token, cue_token, audio_token])
    sections.append(_section("audio", "Audio output", ["Field", "Value", "State"], audio_rows, states=audio_states))

    master_path = ("via track mixer and master bus" if health.master else
                   "audio owner failed" if failure else "internal mix only" if running else "audio stopped")
    track_columns = ["Field / control", "Value / target", "State / route"]
    for index, track in enumerate(tracks):
        section_id = f"track{index + 1}"
        title = f"Track {index + 1}"
        rows, states = [], []

        def track_row(label, value, note="", state=None):
            rows.append([label, value, note])
            states.append(state)

        flow = track_flows[index]
        state, token = flow.state
        track_row("State", state, "cached eligibility, not signal level", token)
        track_row("Chain", _chain(track))
        if track is not None:
            track_row("Mixer", f"gain {_value(track.gain)}; mute {_value(track.muted)}; solo {_value(track.solo)}",
                      f"enabled {_value(track.enabled)}")
            track_row("Worker", f"PID {track.worker_pid if track.worker_pid is not None else 'none'}",
                      f"failure: {track.worker_failure or 'none'}; missed blocks: {track.worker_misses}")
            track_row("Worker buffering", f"{track.buffering_samples} samples")
        if index in direct_outputs:
            device, state, token = direct_outputs[index]
            if token == "healthy" and track is not None and not flow.direct:
                state, token = f"{state}; source blocked", flow.state[1]
            track_row("Direct output", device, state, token)
        track_master_path, track_master_token = master_path, master_token
        if health.master and track is not None and not flow.master:
            track_master_path = flow.mix_blocker or "source blocked"
            track_master_token = flow.state[1] if flow.state[1] != "healthy" else "warning"
        track_row("Master output", output, track_master_path, track_master_token)
        if (cue.route or cue.preferred_route or cue.error) and (index == focus or cue.mix > 0):
            if health.cue_state != "on":
                track_row("Headphone cue", cue_device, cue_state, cue_token)
            elif flow.cue_tap:
                track_row("Headphone cue", cue_device, f"eligible via {flow.cue_tap}", "healthy")
            elif track is not None:
                detail = "level zero" if cue.level == 0 else "no eligible contribution from this track"
                track_row("Headphone cue", cue_device, detail, "warning")
        sections.append(_section(section_id, f"{title} — General", track_columns, rows, states=states))

        rows, states = [], []
        track_row("MIDI channels", ", ".join(map(str, routes[index])) or "none", "; ".join(open_names) or "no generic input")
        track_row("Sequencer banks", ", ".join(map(str, linked_banks[index])) or "none", "running" if sequencer_running else "stopped")
        for number in linked_banks[index]:
            track_row(f"Bank {number}", _pattern(banks[number - 1]), f"velocity {banks[number - 1].velocity}")
        if index in beatstep_routes:
            (control, message, _, _, state), token = beatstep_routes[index]
            track_row(f"BeatStep Pro: {control}", message, state, token)
        for controller, (control, message, target, value, state), token in track_bindings[index]:
            track_row(f"{controller}: {control}", f"{target}: {value}", f"{message}; {state}", token)
        sections.append(_section(f"{section_id}midi", f"{title} — MIDI", track_columns, rows,
                                 states=states, parent=section_id))

        rows, states = [], []
        playlist_details = None
        playlist_rows = []
        if track is None:
            source_title = "Source details"
            track_row("Source", "empty")
        else:
            is_deck = is_deck_track(track)
            source_title = f"{track.source_type.capitalize()} details" if is_deck else "Patch details"
            if is_deck:
                deck = track.deck
                track_row("Playlist locator", _value(deck.get("bank_path", "not cached")))
                track_row("Deck transport", "playing" if deck.get("play") else "paused",
                          f"{_value(deck.get('position', 0))} / {_value(deck.get('duration', 0))} s; "
                          f"{deck.get('state', 'not cached')}")
                if "loop_state" in deck:
                    bars = deck.get("loop_bars", 16)
                    selected = deck_loop_bars_label(bars)
                    active = deck.get("active_loop_bars")
                    length = (f"{deck_loop_bars_label(active)} bars active; {selected} selected"
                              if active and active != bars else f"{selected} bars")
                    track_row("Deck loop", deck["loop_state"], length)
                bpm = deck.get("bpm")
                grid_bpm = (f"{_value(bpm)} BPM" if bpm is not None and bpm > 0 else
                            "analyzing" if deck.get("state") in {"loading", "analyzing"} else "unavailable")
                track_row("Grid BPM", grid_bpm, f"source grid: {DECK_GRID_LABELS[deck.get('grid_octave', 0)]}")
                sync_filter = deck.get("sync_filter", True)
                track_row("Deck selection filter", "sync-ready only" if sync_filter else "off",
                          "pending/unavailable entries skipped" if sync_filter else "manual selections allowed")
                track_row("Deck sync", f"requested {_value(deck.get('sync', 'not cached'))}; "
                          f"active {_value(deck.get('sync_active', 'not cached'))}")
                track_row("Deck pitch", f"{_value(deck.get('pitch', 'not cached'))} %",
                          "manual setting; ignored while sync is active")
                speed = deck.get("playback_speed")
                track_row("Effective pitch", f"{(speed - 1) * 100:+.2f}%" if speed is not None else "not cached",
                          "applied playback speed, including sync / nudge")
                if error := deck.get("error"):
                    if deck_selection_failed(deck):
                        track_row("Deck selection failed", error, f"requested: {deck['requested_track_id']}", "warning")
                    else:
                        track_row("Deck error", error, state="error")
                for field in ("sync_error", "loop_error"):
                    if deck.get(field):
                        track_row(f"Deck {field}", deck[field], state="warning")
                track_row("Deck track_title", current_song_label(deck, "not cached"))
                for field in ("bank_id", "track_id", "requested_track_id", "request_id",
                              "cue", "nudge", "phase_offset", "beat_offset",
                              "beat_confidence", "playback_speed", "beat_phase_error"):
                    track_row(f"Deck {field}", _value(deck.get(field, "not cached")))
                playlist_details = []
                labels = deck.get("song_labels", {})
                for ordinal, entry, song_bpm in playlist_by_bpm(deck):
                    song_id = entry["id"]
                    current = song_id == deck.get("track_id")
                    requested = not current and song_id == deck.get("requested_track_id")
                    marker = " (current)" if current else " (requested)" if requested else ""
                    slot = f"{ordinal}{marker}"
                    if song_bpm is not None:
                        analysis = _value(song_bpm) if song_bpm > 0 else "unavailable"
                    else:
                        analysis = ("analyzing" if song_id == deck.get("analyzing_track_id")
                                    else "pending analysis")
                    if sync_filter and song_bpm == 0:
                        analysis += "; excluded"
                    source = entry.get("path")
                    path = Path(source) if source else None
                    folder = path.parent if path is not None else None
                    folder_name = (folder.name or folder.anchor) if folder is not None else ""
                    tagged_title = labels.get(song_id)
                    song_title = tagged_title or entry.get("title") or (path.name if path is not None else song_id)
                    compact_title = song_title
                    # The folder column already shows the album in "Artist - Album - Song" filenames.
                    artist, _, album = folder_name.partition(" - ")
                    if not tagged_title and artist and album:
                        prefix = f"{folder_name} - "
                        if song_title.startswith(prefix) and len(song_title) > len(prefix):
                            compact_title = f"{artist} - {song_title[len(prefix):]}"
                    playlist_rows.append([slot, compact_title, analysis, folder_name or "—"])
                    detail_analysis = f"{analysis} BPM" if song_bpm is not None and song_bpm > 0 else analysis
                    playlist_details.append([slot, song_title,
                                             f"{detail_analysis}; {song_id} — {source or 'not cached'}"])
            if track.plugin is not None:
                for field, value in plugin_metadata_rows(track.plugin, include_path=not is_deck):
                    track_row(field, value)
            for field, path in (("VCV patch", track.vcv_patch_path), ("PD patch", track.pd_patch_path)):
                if path:
                    track_row(field, path)
        sections.append(_section(f"{section_id}source", f"{title} — {source_title}", track_columns, rows,
                                 states=states, parent=section_id))
        if playlist_rows:
            playlist = _section(f"{section_id}songs", f"{title} — Playlist",
                                ["Slot", "Title", "BPM / status", "Folder"], playlist_rows, parent=section_id)
            playlist["description"] = (
                f"Sorted by source BPM. To select a song, use set {index + 1} index <slot>."
            )
            playlist["fit_width"] = True
            sections.append(playlist)
        if playlist_details is not None:
            details = _section(f"{section_id}playlist", f"Track {index + 1} Playlist",
                               ["Slot", "Title", "Analysis / source"], playlist_details)
            details["detail_only"] = True
            sections.append(details)
        if track is not None:
            for effect_index, effect in enumerate(track.effects, 1):
                sections.append(_effect_section(f"{section_id}fx{effect_index}", f"Track {index + 1} FX {effect_index}", effect))

    master_rows = [["Input", "sum of eligible tracks", "after track EQ, fader, mute and solo"],
                   ["Chain", master_chain, "-> master gain -> master mix"],
                   ["Master gain", _value(master_gain), "gain zero" if master_gain == 0 else "range 0 .. 1"],
                   ["Master output", output, master_state]]
    master_states = [None, None, "warning" if master_gain == 0 else "healthy", master_token]
    for (control, message, target, value, state), token in master_bindings:
        master_rows.append([control, f"{target}: {value}", f"{message}; {state}"])
        master_states.append(token)
    master_rows.append(["Primary stream", stream, backend])
    master_states.append(None)
    sections.append(_section("master", "Master bus", ["Field", "Value", "State / route"], master_rows, states=master_states))
    for index, effect in enumerate(master_effects, 1):
        sections.append(_effect_section(f"masterfx{index}", f"Master FX {index}", effect))
    return {"title": "vcpi Signal Flow (cached)", "sections": sections}


def render_flow_snapshot(snapshot: dict, section_id: str | None = None) -> str:
    """Render standard sections or one explicit view as bounded-width plain text."""
    sections = select_flow_sections(snapshot, section_id)
    lines = [terminal_literal(snapshot["title"])]
    for section in sections:
        lines.extend(["", f"== {terminal_literal(section['title'])} =="])
        if section.get("description"):
            lines.extend(wrap(terminal_literal(section["description"]), width=80))
        columns = section["columns"]
        text_rows = [[terminal_literal(cell) for cell in row] for row in [columns, *section["rows"]]]
        widths = [max(len(row[index]) for row in text_rows) for index in range(len(columns))]
        available = 80 - 3 * (len(columns) - 1)
        while sum(widths) > available:
            widest = max(range(len(widths)), key=widths.__getitem__)
            widths[widest] -= 1
        for row_index, row in enumerate(text_rows):
            if section["id"] == "overview":
                # The overview stays one line per stage; target views retain full cells.
                wrapped = [[cell if len(cell) <= width else cell[:width - 3] + "..."]
                           for cell, width in zip(row, widths)]
            else:
                wrapped = [wrap(cell, width=width, replace_whitespace=False) or [""]
                           for cell, width in zip(row, widths)]
            for line_index in range(max(map(len, wrapped))):
                lines.append(" | ".join((cell[line_index] if line_index < len(cell) else "").ljust(width)
                                        for cell, width in zip(wrapped, widths)).rstrip())
            if row_index == 0:
                lines.append("-+-".join("-" * width for width in widths))
    return "\n".join(lines)
