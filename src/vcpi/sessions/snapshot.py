"""Coherent session snapshots from cached host state."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcpi.models import is_deck_track, is_empty_loop

from .plugin_state import _saved_plugin_state

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

SESSION_VERSION = 7


def _saved_effect(plugin, native_states=None) -> dict:
    return {
        "path": plugin.path_to_plugin_file,
        "name": plugin.display_label or None,
        "native_state": _saved_plugin_state(plugin, native_states),
    }


def snapshot(host: VcpiCore, native_states: dict[int, bytes] | None = None) -> dict:
    """Copy coherent cached metadata, consuming any detached checkpoint chunks."""
    # The sequencer can acquire the engine lock when reporting an owner failure.
    sequences = host.sequencer.snapshot()
    bpm = host.timeline.bpm
    with host.engine.state_lock:
        return _snapshot_cached(host, sequences, bpm, native_states)


def _snapshot_cached(host: VcpiCore, sequences, bpm: float, native_states) -> dict:
    """Capture the full restorable state of the host as a plain dict."""
    tracks_data = []
    for track in host.engine.tracks:
        if track is None:
            tracks_data.append(None)
            continue
        track_entry = {
            "kind": track.source_type,
            "path": track.path,
            "name": track.name,
            "gain": track.gain,
            "trim_db": track.trim_db,
            "delay_ms": track.delay_ms,
            "enabled": track.enabled,
            "muted": track.muted,
            "solo": track.solo,
            "eq_low": track.eq_low,
            "eq_mid": track.eq_mid,
            "eq_high": track.eq_high,
            "effects": [_saved_effect(fx, native_states) for fx in track.effects],
        }
        if is_empty_loop(track):
            track_entry["deck"] = {"tracks": []}
        elif is_deck_track(track):
            status = track.deck
            song_states = {identity: dict(state)
                           for identity, state in status.get("song_states", {}).items()}
            current = song_states.setdefault(status["track_id"], {})
            active_state = {
                "position": status.get("position", status["cue"]),
                "cue": status["cue"],
                "pitch": status["pitch"],
                "pitch_base": status.get("pitch_base", current.get("pitch_base", 1)),
                "grid_octave": status.get("grid_octave", current.get("grid_octave", 0)),
                "sync": status.get("sync", True),
                "phase_offset": status.get("phase_offset", 0),
                "play": status.get("play", False),
            }
            if status["cue"] == 0 and status.get("cue_set"):
                active_state["cue_set"] = True
            current.update(active_state)
            track_entry["deck"] = {
                "bank_path": status["bank_path"],
                "bank_id": status["bank_id"],
                "tracks": [dict(entry) for entry in status["tracks"]],
                "track_id": status["track_id"],
                "sync_filter": status.get("sync_filter", True),
                "loop_bars": status.get("loop_bars", 16),
                "loop_state": status.get("loop_state", "off"),
                "active_loop_bars": status.get("active_loop_bars", 0),
                "loop_start": status.get("loop_start"),
                **active_state,
                "song_states": song_states,
            }
        else:
            track_entry["native_state"] = _saved_plugin_state(track.plugin, native_states)
        if track.source_type == "vcv" and track.vcv_patch_path:
            track_entry["vcv_patch_path"] = track.vcv_patch_path
        if track.source_type == "pd" and track.pd_patch_path:
            track_entry["pd_patch_path"] = track.pd_patch_path
        tracks_data.append(track_entry)

    # Routing: store as 1-based for readability in the JSON file
    routing = {str(ch + 1): idx + 1 for ch, idx in host.channel_map.items()}

    master = host.outputs.master_preference
    if isinstance(master, str):
        saved_master = {"selector": master}
    else:
        saved_master = master.saved() if master else None
    connections = {
        "audio_output": saved_master,
        "track_inputs": {str(index + 1): route.saved()
                         for index, route in host.outputs.input_preferences.items()},
        "direct_outputs": {str(index + 1): route.saved()
                           for index, route in host.outputs.direct_preferences.items()},
        "midi_inputs": host.midi.preferred_inputs.copy(),
        "midi_mix_in": host.midi.preferred_midimix_ports["input"],
        "midi_mix_out": host.midi.preferred_midimix_ports["output"],
        "beatstep_in": host.midi.preferred_beatstep_input,
        "xonek2_in": host.midi.preferred_xonek2_ports["input"],
        "xonek2_out": host.midi.preferred_xonek2_ports["output"],
    }
    if connections["beatstep_in"] and host.midi.beatstep_input_exact:
        connections["beatstep_in_exact"] = True

    cue = host.outputs.cue.snapshot()
    return {
        "version": SESSION_VERSION,
        "focus": host.track_focus.snapshot()[0] + 1,
        "sample_rate": host.sample_rate,
        "buffer_size": host.buffer_size,
        "bpm": bpm,
        "link_enabled": host.link_requested,
        "clock_source": host.timeline.source,
        "master_gain": host.engine.master_gain,
        "headphone_cue": {"device": cue.preferred_route.saved() if cue.preferred_route else None,
                          "armed": cue.preferred_armed, "level": cue.level, "mix": cue.mix},
        "routing": routing,
        "tracks": tracks_data,
        "master_effects": [_saved_effect(fx, native_states) for fx in host.engine.master_effects],
        "connections": connections,
        "sequences": sequences,
    }
