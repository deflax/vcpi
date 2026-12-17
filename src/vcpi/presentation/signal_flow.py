"""Build signal flow views from cached state and explicit live audio diagnostics."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from textwrap import wrap

from vcpi.controllers.akai_midimix import midimix_bindings
from vcpi.controllers.beatstep_pro import PROFILE_NOTE, SEQUENCE_TRACKS
from vcpi.controllers.midi_input import (
    DECK_LOOP_BARS_CC, DECK_NOTE_BINDINGS, DECK_PITCH_CC, DECK_SELECT_CC,
)
from vcpi.controllers.xone_k2 import CHANNEL as XONE_K2_CHANNEL
from vcpi.deck_bank import (
    DECK_GRID_LABELS, DECK_LOOP_BARS_BY_LABEL, current_song_label, deck_loop_bars_label, playlist_by_bpm,
)
from vcpi.models import NUM_TRACKS
from vcpi.presentation.health import deck_selection_failed, first_solo, output_health, track_blockers
from vcpi.presentation.plugin_info import plugin_metadata_rows
from vcpi.presentation.show_request import select_flow_sections
from vcpi.presentation.status import format_audio_route, format_realtime
from vcpi.presentation.terminal_text import terminal_literal
from vcpi.sequencer import NUM_SEQ_BANKS, midi_to_note_name


_BINDING_STATES = {
    "mapped": "healthy", "disconnected": "warning", "unbound": "neutral",
    "unsupported": "warning", "unavailable": "warning",
}
_CONTROLLER_NAMES = {"midimix": "MIDI Mix", "beatstep": "BeatStep Pro", "xonek2": "Xone:K2"}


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
    label = ("empty" if track is None else current_song_label(track.deck, "Deck")
             if track.source_type == "deck" else track.name)
    return f"Track {index + 1}: {label}"


def _source(track) -> str:
    if track is None:
        return "empty"
    if track.source_type == "deck":
        return f"Deck: {current_song_label(track.deck, 'loading')}"
    return plugin_name(track.plugin)


def _chain(track) -> str:
    if track is None:
        return "empty"
    return " -> ".join([_source(track), *map(plugin_name, track.effects)])


def effect_chain(effects) -> str:
    return " -> ".join(map(plugin_name, effects)) or "no FX"


def _track_status(track, solo, health, master_gain, index) -> tuple[str, str]:
    if track is None:
        return "empty", "neutral"
    blocked = list(track_blockers(track, solo, health, master_gain, index=index))
    if blocked:
        return "; ".join(reason for reason, _ in blocked), blocked[0][1]
    return "eligible", "healthy"


def _pattern(bank) -> str:
    if bank is None or not bank.notes:
        return "empty pattern"
    return " ".join(f"{midi_to_note_name(note)} ({note})" for note in bank.notes)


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
    sections = []
    snapshot = {"title": "vcpi Audio", "sections": sections}
    columns = ("Field", "Value")
    try:
        diagnosis = host.engine.request("diagnose")
    except Exception as error:
        sections.append(_section("audiolive", "Live audio diagnostics", columns,
                                 [("Unavailable", str(error))], states=["warning"], parent="audio"))
        sections.append(output_summary)
        return snapshot

    output = diagnosis["output"]
    # Native stats retain the previous endpoint after the stream stops.
    device = (f"{output['output_name'] or 'unknown'} (index {output['output_index']})"
              if output["running"] else "closed")
    rows = [
        ("Backend", output["backend_label"]),
        ("Stream running", _value(output["running"])),
        ("Primary device", device),
        ("Master gain", f"{output['master_gain']:.3f}"),
        ("Realtime", format_realtime(output["realtime"])),
        ("Callbacks", output["callback_count"]),
        ("Render errors", output["render_errors"]),
        ("Underruns", output["underruns"]),
        ("Deadline misses", output["deadline_misses"]),
        ("Output peak", _value(output["output_peak"])),
    ]
    if output.get("input_channels"):
        rows.insert(3, ("Primary input channels", output["input_channels"]))
    if not diagnosis["tracks"]:
        rows.append(("Tracks", "No loaded tracks."))
    live = _section("audiolive", "Live audio diagnostics", columns, rows, parent="audio")
    live["description"] = (
        "Peaks are absolute-sample high-water marks, not current levels. Output peak is measured "
        "at the final device samples since audio-owner creation; track peaks are measured before "
        "mixer gain, mute and solo since each track was created."
    )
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
                                 columns, rows, parent="audio"))
    sections.extend((live, output_summary))
    return snapshot


def _build_flow_snapshot(host, engine, beatstep_bindings, xonek2_bindings):
    tracks = list(engine.tracks)
    channel_map = dict(host.channel_map)
    master_effects = list(engine.master_effects)
    master_gain = engine.master_gain
    health = output_health(host)
    running, failure = health.stream.running, health.stream.failure
    solo = first_solo(tracks)
    statuses = [_track_status(track, solo, health, master_gain, index)
                for index, track in enumerate(tracks)]
    inputs = [ctrl.port_name for ctrl in host.midi.inputs]
    open_names = [name for name in inputs if name]
    midimix_input = host.midi.midimix.input_port_name
    midimix_output = host.midi.midimix.output_port_name
    beatstep_input = host.midi.beatstep.input_port_name
    xonek2 = host.midi.xonek2
    xonek2_output = xonek2.output_port_name
    bindings = {
        "midimix": midimix_bindings(engine, midimix_input, midimix_output,
                                   host.track_focus.snapshot()[0], host.midi.midimix.bank_offset),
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
            if track.source_type == "deck" and deck_selection_failed(track.deck):
                problem_parts.append(f"{stage}: deck selection failed")
        overview.append([stage, source, "; ".join(route) or "-", statuses[index][0]])
        overview_states.append(statuses[index][1])
    connected = [_CONTROLLER_NAMES[key] for key, port in ports.items() if port]
    problems = sum(state in {"warning", "error"} for _, state in statuses)
    if failure:
        problem_parts.append("audio owner failed")
    elif health.master is None:
        problem_parts.append("master output stopped")
    if master_gain == 0:
        problem_parts.append("master gain zero")
    if problems:
        problem_parts.append(f"{problems} blocked track{'s' if problems != 1 else ''}")
    overview.extend([
        ["Master", master_chain, f"gain {gain_values['Master']}", "gain zero" if master_gain == 0 else master_state],
        ["Master output", output, f"{engine.sample_rate} Hz", master_state],
        ["Controls", ", ".join(connected) or "none connected", f"{len(open_names)} MIDI inputs", "connected" if connected else "-"],
        ["Clock", clock, "sequencer", "running" if sequencer_running else "stopped"],
        ["Problems", "; ".join(problem_parts) or "none cached", "", "see track/audio" if problem_parts else "-"],
    ])
    overview_states.extend(["warning" if master_gain == 0 else master_token, master_token,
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

    beatstep_routes = {}
    for name, channel, target in zip(
            ("SEQ1", "SEQ2", "DRUM"), host.midi.beatstep.profile.sequence_channels, SEQUENCE_TRACKS):
        state, token = statuses[target]
        track = tracks[target]
        if track is not None and track.source_type == "deck":
            state, token = "unsupported: deck ignores sequencer notes", "warning"
        if not beatstep_input:
            state = "disconnected; " + state
            token = "warning" if token != "error" else token
        beatstep_routes[target] = ([name, f"ch {channel + 1}", _target(tracks, target), "-", state], token)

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
        for binding in sorted(controller_bindings,
                              key=lambda binding: binding.track if binding.track is not None else NUM_TRACKS + 1):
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
        section["description"] = {
            "midimix": "Fixed CC/note map; all input channels. Device template not verified.",
            "beatstep": PROFILE_NOTE,
            "xonek2": "All Controls latching, red only. Device mode not verified.",
        }[key]
        sections.append(section)

    audio_rows = [["Backend", backend, "cached configuration"],
                  ["Master", f"{master_chain} -> gain {_value(master_gain)}", "gain zero" if master_gain == 0 else "track sum -> output"]]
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
        focus_available = False
        if cue.mix == 1:
            source = "master mix"
        else:
            focus, _ = host.track_focus.snapshot()
            focused = tracks[focus]
            focus_available = focused is not None and focused.enabled and not focused.worker_failure
            source = f"{_target(tracks, focus)}; pre-fader"
        cue_state = f"{source}; level {_value(cue.level)}; mix {_value(cue.mix)}"
        cue_token = "healthy"
        master_available = cue.mix > 0 and master_gain != 0
        if cue.level == 0 or not (focus_available or master_available):
            cue_state += "; silent"
            cue_token = "warning"
    preferences = getattr(host.outputs, "direct_preferences", {}).copy()
    errors = getattr(host.outputs, "direct_errors", {})
    for index, preference in sorted(preferences.items()):
        route = health.direct.get(index)
        audio_rows.append([f"Track {index + 1} direct", format_audio_route(route or preference),
                           "active; pre-EQ / fader" if route else errors.get(index, "waiting")])
        audio_states.append("healthy" if route else "warning")
    input_preferences = getattr(host.outputs, "input_preferences", {}).copy()
    for index, preference in sorted(input_preferences.items()):
        state = host.outputs.input_status(index, running=running)
        audio_rows.append([f"Track {index + 1} input", format_audio_route(preference), state])
        audio_states.append("healthy" if state == "feeding source plugin" else "warning")
    audio_rows.append(["Scope", "cached owner health", "no live meters"])
    audio_states.append(None)
    mode = "full duplex" if getattr(engine, "input_channels", 0) else "output only"
    audio_rows.extend([
        ["Stream", stream, f"{audio_state}; {mode}"],
        ["Master output", output, master_state],
        ["Headphone cue", cue_device, cue_state],
        ["Problems", failure or ("audio stopped" if not running else "none cached"), audio_state],
    ])
    audio_states.extend([audio_token, master_token, cue_token, audio_token])
    sections.append(_section("audio", "Audio output", ["Field", "Value", "State"], audio_rows, states=audio_states))

    track_columns = ["Field / control", "Value / target", "State / route"]
    for index, track in enumerate(tracks):
        section_id = f"track{index + 1}"
        title = f"Track {index + 1}"
        rows, states = [], []

        def track_row(label, value, note="", state=None):
            rows.append([label, value, note])
            states.append(state)

        track_row("State", statuses[index][0], "cached eligibility, not signal level", statuses[index][1])
        track_row("Chain", _chain(track), "-> track mixer -> master")
        if track is not None:
            track_row("Mixer", f"gain {_value(track.gain)}; mute {_value(track.muted)}; solo {_value(track.solo)}",
                      f"enabled {_value(track.enabled)}")
            track_row("Worker", f"PID {track.worker_pid if track.worker_pid is not None else 'none'}",
                      f"failure: {track.worker_failure or 'none'}; missed blocks: {track.worker_misses}")
            track_row("Worker buffering", f"{track.buffering_samples} samples")
        track_row("Output", "master sum -> master FX -> master gain -> output")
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
            is_deck = track.source_type == "deck"
            source_title = "Deck details" if is_deck else "Patch details"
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

    master_rows = [["Input", "sum of eligible track outputs", "after track gain / mute / solo"],
                   ["Chain", master_chain, "-> master gain -> output"],
                   ["Master gain", _value(master_gain), "gain zero" if master_gain == 0 else "range 0 .. 1"],
                   ["Output", output, master_state]]
    master_states = [None, None, "warning" if master_gain == 0 else "healthy", master_token]
    for (control, message, target, value, state), token in master_bindings:
        master_rows.append([control, f"{target}: {value}", f"{message}; {state}"])
        master_states.append(token)
    master_rows.append(["Stream", stream, backend])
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
