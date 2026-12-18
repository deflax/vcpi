"""Ordered session restore phases and device reconnection policy."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from vcpi.midi_ports import StartupInputOverride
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
    previous_master = host.outputs.master_preference
    previous_direct = host.outputs.direct_preferences
    previous_inputs = host.outputs.input_preferences
    previous_cue = host.outputs.cue.snapshot()
    errors, warnings = [], []
    resume_on_failure = host.outputs.pause()
    try:
        # Retire the old bank's gates before any replacement becomes visible.
        host.sequencer.stop()
        with host.midi.suspend_dispatch():
            # Retire an outgoing BeatStep clock before it can override the saved BPM.
            pending_inputs = host.midi.retire_for_restore(plan.connections, plan.skip_settings)
            # A local tempo must never be published to the outgoing Link session.
            restore_link = "link" not in plan.skip_settings
            if restore_link and not plan.link_enabled:
                host.stop_link()
            if "clock_source" not in plan.skip_settings:
                host.timeline.select_source(plan.clock_source)
            if plan.bpm is not None:
                host.timeline.restore_bpm(plan.bpm)
            if restore_link and plan.link_enabled:
                try:
                    host.start_link()
                except Exception as exc:
                    warnings.append(f"link state: {exc}")
            if plan.master_gain is not None:
                host.engine.set_master_gain(plan.master_gain)
            if not plan.keep_master:
                host.outputs.master_preference = plan.master
            host.outputs.direct_preferences = plan.direct_outputs
            host.outputs.input_preferences = plan.track_inputs
            host.outputs.cue.restore_settings(level=plan.cue_level, mix=plan.cue_mix,
                                      route=plan.cue, armed=plan.cue_armed)

            # Each admission includes every other track and the master bus.
            # Never charge the incoming set for any of the outgoing metadata.
            for index, track in enumerate(host.engine.tracks):
                if track is not None:
                    host.remove_instrument(index)
            for effect_index in reversed(range(len(host.engine.master_effects))):
                host.remove_effect(None, effect_index)
            _restore_tracks(host, plan.tracks, errors)
            _restore_master_effects(host, plan.master_effects, errors)
            _restore_routing(host, plan.routing)
            errors.extend(host.sequencer.restore(plan.sequences))
            host.track_focus.select(plan.focus)
        if start_audio and "output" not in plan.skip_settings:
            warnings.extend(host.outputs.resume())
    except Exception as exc:
        # A late application failure must not strand previously active routes.
        host.outputs.master_preference = previous_master
        host.outputs.direct_preferences = previous_direct
        host.outputs.input_preferences = previous_inputs
        host.outputs.cue.restore_settings(level=previous_cue.level, mix=previous_cue.mix,
                                  route=previous_cue.preferred_route,
                                  armed=previous_cue.preferred_armed, error=previous_cue.error)
        if resume_on_failure:
            try:
                for issue in host.outputs.resume():
                    logger.warning("[Session] Could not restore previous output: %s", issue)
            except Exception:
                logger.exception("[Session] Could not restore previous outputs")
        raise RestoreApplyError(str(exc)) from exc

    # MIDI retries can take seconds per port. The new set is already live;
    # a failure here must not overwrite the preferences of its active sinks.
    try:
        _restore_connections(host, plan, pending_inputs, warnings)
    except Exception as exc:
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
                case "loop" if track_data["deck"]["tracks"] == []:
                    track = host.load_loop(idx, track_data.get("name"))
                case "deck" | "loop":
                    deck = track_data.get("deck")
                    if not isinstance(deck, dict):
                        raise ValueError("deck payload is required")
                    if track_kind == "loop":
                        track = host.restore_deck(idx, deck, track_data.get("name"), source_type="loop")
                    else:
                        track = host.restore_deck(idx, deck, track_data.get("name"))
                    logger.debug(
                        "track %d deck-loop-restore saved=%s restored=%s saved_play=%s "
                        "restored_play=%s saved_track=%s restored_track=%s error=%s",
                        idx + 1, deck.get("loop_state", "off"), track.deck.get("loop_state"),
                        deck.get("play"), track.deck.get("play"), deck["track_id"],
                        track.deck.get("track_id"), track.deck.get("loop_error") or "none",
                    )
                    if track.deck["track_id"] != deck["track_id"]:
                        errors.append(
                            f"track {idx + 1} ({track_kind}): saved song {deck['track_id']!r} "
                            f"is unavailable; loaded {track.deck['track_id']!r} paused"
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
                delay_ms=track_data.get("delay_ms", 0.0),
                enabled=track_data.get("enabled", True),
                muted=track_data.get("muted", False),
                solo=track_data.get("solo", False),
                vcv_patch_path=track_data.get("vcv_patch_path", ""),
                pd_patch_path=track_data.get("pd_patch_path", ""),
                eq_low=track_data.get("eq_low", 0.0),
                eq_mid=track_data.get("eq_mid", 0.0),
                eq_high=track_data.get("eq_high", 0.0),
            )
            if track_kind in ("vcv", "pd"):
                _restore_plugin_state(host, idx, track_data)
                title = track.name
            else:
                title = track.deck.get("track_title") or track.name
            logger.info("[session] track %d: %s", idx + 1, title)

            for fx_data in track_data.get("effects", []):
                try:
                    _restore_effect(host, idx, fx_data)
                except Exception as e:
                    errors.append(f"track {idx + 1} fx '{fx_data.get('path')}': {e}")

        except Exception as e:
            errors.append(f"track {idx + 1} ({track_kind}) '{plugin_path}': {e}")
            # Discard a source if restoring its mixer or plugin state failed.
            if host.engine.tracks[idx] is not None:
                host.remove_instrument(idx)


def _restore_master_effects(host: VcpiCore, effects, errors: list[str]):
    for fx_data in effects:
        try:
            _restore_effect(host, None, fx_data)
        except Exception as e:
            errors.append(f"master fx '{fx_data.get('path')}': {e}")


def _restore_effect(host: VcpiCore, track_index: int | None, entry: dict):
    host.load_effect(entry["path"], track_index, entry.get("name"))
    effects = (host.engine.master_effects if track_index is None
               else host.engine.tracks[track_index].effects)
    slot = len(effects) - 1
    try:
        _restore_plugin_state(host, track_index, entry, slot)
    except Exception:
        host.remove_effect(track_index, slot)
        raise


def _restore_routing(host: VcpiCore, routing: dict[int, int]):
    before = host.channel_map
    for channel in before.keys() - routing.keys():
        host.unroute(channel)
    for channel, track in routing.items():
        if before.get(channel) != track:
            host.route(channel, track)


def _restore_connections(
    host: VcpiCore,
    plan: RestorePlan,
    pending_inputs: list[str],
    warnings: list[str],
):
    connections, skip_settings = plan.connections, plan.skip_settings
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
            except StartupInputOverride:
                return
            except Exception as exc:
                last_exc = exc
                if attempt < retries - 1:
                    logger.debug(
                        "[Session] %s attempt %d failed (%s), retrying in %.1fs",
                        label, attempt + 1, exc, retry_delay,
                    )
                    time.sleep(retry_delay)
        warnings.append(f"{label} '{value}': {last_exc}")

    for port_name in pending_inputs:
        _restore_port(f"MIDI in '{port_name}'", port_name, host.midi.open_input)

    for option, field, label, direction, active in (
        ("midimix_input", "midi_mix_in", "MIDI mix in", "input", host.midi.midimix.input_port_name),
        ("midimix_output", "midi_mix_out", "MIDI mix out", "output", host.midi.midimix.output_port_name),
    ):
        if option in skip_settings or field not in connections:
            continue
        value = connections[field]
        if value and value != active:
            _restore_port(label, value, partial(host.midi.open_mixer, direction))
    if "beatstep_input" not in skip_settings:
        target = connections.get("beatstep_in")
        if target and target != host.midi.beatstep.input_port_name:
            _restore_port("BeatStep Pro in", target, host.midi.open_beatstep, retries=1)
    for direction, key, active in (
        ("input", "xonek2_in", host.midi.xonek2.input_port_name),
        ("output", "xonek2_out", host.midi.xonek2.output_port_name),
    ):
        if key not in connections:
            continue
        target = connections[key]
        if target and target != active:
            _restore_port(f"Xone:K2 {direction}", target, partial(host.midi.open_xonek2, direction))
