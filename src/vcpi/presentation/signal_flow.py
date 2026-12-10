"""Operational views of cached control-side state, never live probes."""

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
from vcpi.presentation.plugin_info import plugin_metadata_rows
from vcpi.presentation.show_request import select_flow_sections
from vcpi.presentation.status import format_audio_route
from vcpi.sequencer import NUM_SEQ_BANKS, midi_to_note_name


_BINDING_STATES = {
    "mapped": "healthy", "disconnected": "warning", "unbound": "neutral",
    "unsupported": "warning", "unavailable": "warning",
}
_CONTROLLER_NAMES = {"midimix": "MIDI Mix", "beatstep": "BeatStep Pro", "xonek2": "Xone:K2"}


def plugin_name(plugin) -> str:
    if plugin is None:
        return "no instrument"
    return plugin.name or Path(plugin.path_to_plugin_file).stem or "Unknown"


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


def cached_audio_health(engine) -> tuple[bool, str | None]:
    # Public health getters can detect exits and mutate state; read caches only.
    failure = engine._failure
    return not engine._closed and failure is None and bool(engine._health[0]), failure


def first_solo(tracks) -> tuple[int, str] | None:
    return next(((number, track.name) for number, track in enumerate(tracks, 1)
                 if track is not None and track.solo), None)


def track_blockers(track, solo, running, failure, master_gain, *, detailed=False):
    """Yield known blockers in display priority order (errors before warnings)."""
    if failure:
        yield (f"audio owner failed: {failure}" if detailed else "audio owner failed"), "error"
    if track is not None and track.worker_failure:
        yield f"worker failed: {track.worker_failure}", "error"
    if track is not None and track.source_type == "deck" and track.deck.get("error"):
        yield f"deck error: {track.deck['error']}", "error"
    if not running and not failure:
        yield "audio stopped", "warning"
    if track is None:
        yield "empty track", "warning"
        return
    if not track.enabled:
        yield "disabled", "warning"
    if track.source_type != "deck" and track.plugin is None:
        yield "no instrument", "warning"
    if track.muted:
        yield "muted", "warning"
    if solo is not None and not track.solo:
        yield (f"solo on track {solo[0]:02d}: {solo[1]}" if detailed else "solo-excluded"), "warning"
    if track.gain == 0:
        yield "track gain zero", "warning"
    if track.source_type == "deck" and not track.deck.get("play", False):
        yield "deck paused", "warning"
    if master_gain == 0:
        yield "master gain zero", "warning"


def _track_status(track, solo, running, failure, master_gain) -> tuple[str, str]:
    if track is None:
        return "empty", "neutral"
    blocked = list(track_blockers(track, solo, running, failure, master_gain))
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
    with getattr(engine, "state_lock", nullcontext()):
        return _build_flow_snapshot(host, engine)


def _build_flow_snapshot(host, engine):
    tracks = list(engine.tracks)
    channel_map = dict(host.channel_map)
    master_effects = list(engine.master_effects)
    master_gain = engine.master_gain
    running, failure = cached_audio_health(engine)
    solo = first_solo(tracks)
    statuses = [_track_status(track, solo, running, failure, master_gain) for track in tracks]
    inputs = [ctrl.port_name for ctrl in host.midi_inputs]
    open_names = [name for name in inputs if name]
    midimix_input = host.midimix.input_port_name
    midimix_output = host.midimix.output_port_name
    beatstep_input = host.beatstep.input_port_name
    xonek2 = host.xonek2
    xonek2_output = xonek2.output_port_name
    bindings = {
        "midimix": midimix_bindings(engine, midimix_input, midimix_output,
                                   host.track_focus.snapshot()[0], host.midimix.bank_offset),
        "beatstep": host.beatstep.control_bindings(),
        "xonek2": xonek2.control_bindings(),
    }
    ports = {"midimix": midimix_input, "beatstep": beatstep_input, "xonek2": xonek2.input_port_name}
    banks = list(host.sequencer.banks)
    sample = host.timeline.cached_snapshot
    sequencer_running = host.sequencer._running and sample.running
    clock = f"{sample.active_source}; {_value(sample.bpm)} BPM; {sample.status}"
    master_live = running and host.outputs.master_route is not None
    output = format_audio_route(host.outputs.master_route if master_live else None)
    backend = engine.backend_label or "not opened"
    audio_state = "failed" if failure else "running" if running else "stopped"
    master_state = audio_state if master_live or failure else "stopped"
    audio_token = "error" if failure else "healthy" if running else "warning"
    stream = f"{engine.sample_rate} Hz; {engine.buffer_size} frames; {engine.output_channels} channels"
    master_chain = effect_chain(master_effects)
    routes = [[channel + 1 for channel in range(16) if channel_map.get(channel) == index]
              for index in range(NUM_TRACKS)]
    linked_banks = [[number + 1 for number, bank in enumerate(banks)
                     if bank is not None and bank.linked_track == index]
                    for index in range(NUM_TRACKS)]

    overview, overview_states = [], []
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
        overview.append([stage, source, "; ".join(route) or "-", statuses[index][0]])
        overview_states.append(statuses[index][1])
    connected = [_CONTROLLER_NAMES[key] for key, port in ports.items() if port]
    problems = sum(state in {"warning", "error"} for _, state in statuses)
    problem_parts = []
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
        ["Problems", "; ".join(problem_parts) or "none cached", "", "see track/audio" if problem_parts else "-"],
    ])
    overview_states.extend(["warning" if master_gain == 0 else audio_token, audio_token,
                            "healthy" if connected else "neutral",
                            "error" if failure else "warning" if problem_parts else "neutral"])
    overview.extend([["Clock", clock, "sequencer", "running" if sequencer_running else "stopped"],
                     ["Scope", "cached eligibility only", "not live meters", "hardware not verified"]])
    overview_states.extend([None, None])
    overview_section = _section("overview", "Overview", ["Stage", "Source / path", "Routes / value", "State"],
                                overview, states=overview_states)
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
            ("SEQ1", "SEQ2", "DRUM"), host.beatstep.profile.sequence_channels, SEQUENCE_TRACKS):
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

    audio_rows = [["Master output", output, master_state], ["Backend", backend, "cached configuration"],
                  ["Stream", stream, "output only"], ["Master", f"{master_chain} -> gain {_value(master_gain)}", "gain zero" if master_gain == 0 else "track sum -> output"],
                  ["Problems", failure or ("audio stopped" if not running else "none cached"), audio_state]]
    audio_states = [audio_token, None, None, "warning" if master_gain == 0 else None, audio_token]
    cue = host.outputs.cue.snapshot()
    cue_device = format_audio_route(cue.route if running else None)
    if cue.error:
        cue_state, cue_token = cue.error, "error"
    elif cue.route is None or not running:
        cue_state, cue_token = "not opened", "neutral"
    elif not cue.armed:
        cue_state, cue_token = "disarmed", "neutral"
    else:
        focus, _ = host.track_focus.snapshot()
        if cue.mix == 1:
            source = "master mix"
        else:
            source = f"{_target(tracks, focus)}; pre-fader"
        cue_state = f"{source}; level {_value(cue.level)}; mix {_value(cue.mix)}"
        cue_token = "healthy"
        no_track = tracks[focus] is None or tracks[focus].worker_failure
        if not running or cue.level == 0 or (cue.mix == 0 and no_track):
            cue_state += "; silent"
            cue_token = "warning"
    audio_rows.append(["Headphone cue", cue_device, cue_state])
    audio_states.append(cue_token)
    audio_rows.append(["Scope", "cached owner health", "no live meters or external audio input"])
    audio_states.append(None)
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
                for field in ("error", "sync_error", "loop_error"):
                    if deck.get(field):
                        track_row(f"Deck {field}", deck[field], state="error" if field == "error" else "warning")
                track_row("Deck track_title", current_song_label(deck, "not cached"))
                for field in ("bank_id", "track_id", "requested_track_id", "request_id",
                              "cue", "nudge", "phase_offset", "beat_offset",
                              "beat_confidence", "playback_speed", "beat_phase_error"):
                    track_row(f"Deck {field}", _value(deck.get(field, "not cached")))
                playlist_details = []
                labels = deck.get("song_labels", {})
                previous_folder = None
                for ordinal, entry, song_bpm in playlist_by_bpm(deck):
                    song_id = entry["id"]
                    current = song_id == deck.get("track_id")
                    requested = not current and song_id == deck.get("requested_track_id")
                    marker = " (current)" if current else " (requested)" if requested else ""
                    if song_bpm is not None:
                        analysis = f"{_value(song_bpm)} BPM" if song_bpm > 0 else "unavailable"
                    else:
                        analysis = ("analyzing" if song_id == deck.get("analyzing_track_id")
                                    else "pending analysis")
                    if sync_filter and song_bpm == 0:
                        analysis += "; excluded"
                    source = entry.get("path")
                    path = Path(source) if source else None
                    folder = path.parent if path is not None else None
                    if not playlist_details or folder != previous_folder:
                        folder_name = (folder.name or folder.anchor) if folder is not None else "not cached"
                        track_row("Playlist folder", folder_name)
                        previous_folder = folder
                        prefix = f"{folder_name} - "
                        artist, _, album = folder_name.partition(" - ")
                    tagged_title = labels.get(song_id)
                    song_title = tagged_title or entry.get("title") or (path.name if path is not None else song_id)
                    compact_title = song_title
                    # The folder already shows the album in "Artist - Album - Song" filenames.
                    if (not tagged_title and artist and album
                            and song_title.startswith(prefix) and len(song_title) > len(prefix)):
                        compact_title = f"{artist} - {song_title[len(prefix):]}"
                    track_row(f"Playlist {ordinal}{marker}", compact_title, analysis)
                    playlist_details.append([f"{ordinal}{marker}", song_title,
                                             f"{analysis}; {song_id} — {source or 'not cached'}"])
            if track.plugin is not None:
                for field, value in plugin_metadata_rows(track.plugin, include_path=not is_deck):
                    track_row(field, value)
            for field, path in (("VCV patch", track.vcv_patch_path), ("PD patch", track.pd_patch_path)):
                if path:
                    track_row(field, path)
        sections.append(_section(f"{section_id}source", f"{title} — {source_title}", track_columns, rows,
                                 states=states, parent=section_id))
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
    master_states = [None, None, "warning" if master_gain == 0 else "healthy", audio_token]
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
    lines = [snapshot["title"]]
    for section in sections:
        lines.extend(["", f"== {section['title']} =="])
        if section.get("description"):
            lines.extend(wrap(section["description"], width=80))
        columns = section["columns"]
        text_rows = [[cell.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
                      for cell in row] for row in [columns, *section["rows"]]]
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
