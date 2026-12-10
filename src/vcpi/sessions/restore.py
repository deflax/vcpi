"""Ordered session restore phases and device reconnection policy."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from vcpi.models import NUM_TRACKS

from .plugin_state import _restore_plugin_state
from .plan import RestorePlan

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RestoreResult:
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


class RestoreApplyError(RuntimeError):
    """Restore failed after touching the live set."""


def apply_session(host: VcpiCore, plan: RestorePlan, *, start_audio: bool) -> RestoreResult:
    """Replace the live set; track/device failures remain visible to the caller."""
    master = host.outputs.master_route if plan.keep_master else plan.master
    if master and plan.cue and master.conflicts(plan.cue):
        raise ValueError("headphone_cue.device channels overlap connections.audio_output")

    was_running = host.engine.running
    previous_master = host.outputs.preferred_master_route
    previous_cue = host.outputs.cue.snapshot()
    errors, warnings = [], []
    host.outputs.pause()
    try:
        if plan.bpm is not None:
            host.timeline.bpm = plan.bpm
        if "link" not in plan.skip_settings:
            try:
                (host.start_link if plan.link_enabled else host.stop_link)()
            except Exception as exc:
                warnings.append(f"link state: {exc}")
        if "clock_source" not in plan.skip_settings:
            host.timeline.select_source(plan.clock_source)
        if plan.master_gain is not None:
            host.engine.set_master_gain(plan.master_gain)
        host.outputs.preferred_master_route = master
        host.outputs.cue.restore_settings(level=plan.cue_level, mix=plan.cue_mix,
                                  route=plan.cue, armed=plan.cue_armed)

        for index, track in enumerate(host.engine.tracks):
            if track is not None and (index >= len(plan.tracks) or plan.tracks[index] is None):
                host.remove_instrument(index)
        _restore_tracks(host, plan.tracks, errors)
        _restore_master_effects(host, plan.master_effects, errors)
        _restore_routing(host, plan.routing)
        errors.extend(host.sequencer.restore(plan.sequences))
        host.track_focus.select(plan.focus)
        _restore_connections(host, plan.connections, warnings,
                             start_audio=start_audio and "output" not in plan.skip_settings,
                             skip_settings=plan.skip_settings)
    except Exception as exc:
        # A late application failure must not strand a previously active output.
        host.outputs.preferred_master_route = previous_master
        host.outputs.cue.restore_settings(level=previous_cue.level, mix=previous_cue.mix,
                                  route=previous_cue.preferred_route,
                                  armed=previous_cue.preferred_armed, error=previous_cue.error)
        if was_running:
            try:
                for issue in host.outputs.resume():
                    logger.warning("[Session] Could not restore previous output: %s", issue)
            except Exception:
                logger.exception("[Session] Could not restore previous outputs")
        raise RestoreApplyError(str(exc)) from exc
    return RestoreResult(tuple(errors), tuple(warnings))


def _restore_tracks(host: VcpiCore, tracks, errors: list[str]):
    for idx, track_data in enumerate(tracks):
        if track_data is None:
            continue
        track_kind = track_data.get("kind")
        plugin_path = track_data.get("path")
        try:
            match track_kind:
                case "deck":
                    deck = track_data.get("deck")
                    if not isinstance(deck, dict):
                        raise ValueError("deck payload is required")
                    track = host.restore_deck(idx, deck, track_data.get("name"))
                    logger.debug(
                        "track %d deck-loop-restore saved=%s restored=%s saved_play=%s "
                        "restored_play=%s saved_track=%s restored_track=%s error=%s",
                        idx + 1, deck.get("loop_state", "off"), track.deck.get("loop_state"),
                        deck.get("play"), track.deck.get("play"), deck["track_id"],
                        track.deck.get("track_id"), track.deck.get("loop_error") or "none",
                    )
                case "vcv" | "pd":
                    if not plugin_path:
                        raise ValueError("patch backend path is required")
                    track = host.restore_patch(
                        idx, plugin_path, track_kind, track_data.get("name"))
                case _:
                    raise ValueError(f"unsupported track source kind: {track_kind!r}")
            track = host.engine.set_track_state(
                idx,
                gain=track_data.get("gain", 0.8),
                trim_db=track_data.get("trim_db", 0.0),
                enabled=track_data.get("enabled", True),
                muted=track_data.get("muted", False),
                solo=track_data.get("solo", False),
                vcv_patch_path=track_data.get("vcv_patch_path", ""),
                pd_patch_path=track_data.get("pd_patch_path", ""),
                eq_low=track_data.get("eq_low", 0.0),
                eq_mid=track_data.get("eq_mid", 0.0),
                eq_high=track_data.get("eq_high", 0.0),
            )
            if track_kind != "deck":
                _restore_plugin_state(host, idx, track_data)
            title = (track.deck.get("track_title") or track.name) if track_kind == "deck" else track.name
            logger.info("[session] track %d: %s", idx + 1, title)

            for fx_data in track_data.get("effects", []):
                try:
                    host.load_effect(fx_data["path"], idx, fx_data.get("name"))
                    track = host.engine.tracks[idx]
                    _restore_plugin_state(
                        host, idx, fx_data, len(track.effects) - 1)
                except Exception as e:
                    errors.append(f"track {idx + 1} fx '{fx_data.get('path')}': {e}")

        except Exception as e:
            errors.append(f"track {idx + 1} ({track_kind}) '{plugin_path}': {e}")
            # A failed replacement must not leave the old session's source live.
            if host.engine.tracks[idx] is not None:
                host.remove_instrument(idx)


def _restore_master_effects(host: VcpiCore, effects, errors: list[str]):
    # A loaded session replaces the bus; retaining it doubles effects on reload.
    for effect_index in reversed(range(len(host.engine.master_effects))):
        host.remove_effect(None, effect_index)
    for fx_data in effects:
        try:
            host.load_effect(fx_data["path"], None, fx_data.get("name"))
            _restore_plugin_state(
                host, None, fx_data, len(host.engine.master_effects) - 1)
        except Exception as e:
            errors.append(f"master fx '{fx_data.get('path')}': {e}")


def _restore_routing(host: VcpiCore, routing: dict[int, int]):
    before = host.channel_map
    for channel in before.keys() - routing.keys():
        host.unroute(channel)
    for channel, track in routing.items():
        if before.get(channel) != track:
            host.route(channel, track)


def _restore_connections(
    host: VcpiCore,
    connections: dict,
    errors: list[str],
    *,
    start_audio: bool,
    skip_settings,
):
    # Maximum retries and delay for USB devices that may not be ready at boot.
    max_retries = 3
    retry_delay = 2.0  # seconds

    def _restore_port(label: str, value, opener, retries: int = max_retries):
        if value is None:
            return
        if isinstance(value, str) and not value.strip():
            return
        last_exc = None
        for attempt in range(retries):
            try:
                opener(value, restoring=True)
                if attempt > 0:
                    logger.info("[Session] %s connected on attempt %d", label, attempt + 1)
                return
            except Exception as exc:
                last_exc = exc
                if attempt < retries - 1:
                    logger.debug(
                        "[Session] %s attempt %d failed (%s), retrying in %.1fs",
                        label, attempt + 1, exc, retry_delay,
                    )
                    time.sleep(retry_delay)
        errors.append(f"{label} '{value}': {last_exc}")

    midi_inputs = connections.get("midi_inputs") if "midi_input" not in skip_settings else None
    if isinstance(midi_inputs, list):
        for port_name in host.midi.input_names:
            if port_name not in midi_inputs:
                host.midi.close_input(port_name)
        already_open = set(host.midi.input_names)
        for port_name in dict.fromkeys(midi_inputs):
            if port_name not in already_open:
                _restore_port(f"MIDI in '{port_name}'", port_name, host.midi.open_input)

    for option, field, label, direction, active in (
        ("midimix_input", "midi_mix_in", "MIDI mix in", "input", host.midi.midimix.input_port_name),
        ("midimix_output", "midi_mix_out", "MIDI mix out", "output", host.midi.midimix.output_port_name),
    ):
        if option not in skip_settings and field in connections and connections[field] != active:
            value = connections[field]
            if value is None:
                host.midi.close_mixer(direction)
            else:
                _restore_port(label, value, partial(host.midi.open_mixer, direction))
    if "beatstep_input" not in skip_settings:
        target = connections.get("beatstep_in")
        host.midi.preferred_beatstep_input = target
        if target == "":
            host.midi.close_beatstep()
        elif target:
            _restore_port("BeatStep Pro in", target, host.midi.open_beatstep, retries=1)
    for direction, key in (("input", "xonek2_in"), ("output", "xonek2_out")):
        if key not in connections:
            continue
        target = connections[key]
        if target is None:
            host.midi.close_xonek2(direction)
        else:
            host.midi.preferred_xonek2_ports[direction] = target
            _restore_port(f"Xone:K2 {direction}", target, partial(host.midi.open_xonek2, direction))
    if start_audio:
        errors.extend(host.outputs.resume())
