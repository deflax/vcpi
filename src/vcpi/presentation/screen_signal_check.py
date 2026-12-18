"""Focused track eligibility, from published routing and audio caches only."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from vcpi.controllers.beatstep_pro import SEQUENCE_TRACKS
from vcpi.deck_bank import current_song_label
from vcpi.models import is_deck_track
from vcpi.presentation.health import deck_selection_failed, first_solo, output_health, track_path_blocker
from vcpi.presentation.signal_flow import effect_chain, plugin_name
from vcpi.presentation.status import format_audio_route

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


class SignalCheckState(NamedTuple):
    number: int
    name: str
    notice: str
    severity: str
    stages: tuple[tuple[str, str], ...]


def _midi_path(host: VcpiCore, index: int, is_deck: bool) -> str:
    channel_map = host.channel_map
    channels = ",".join(str(ch + 1) for ch in range(16) if channel_map.get(ch) == index)
    ports = ", ".join(name for ctrl in host.midi.inputs if (name := ctrl.port_name))
    route = f"Ch {channels}" if channels else "No generic route"
    port_status = ports or "no generic input open"
    if is_deck:
        return f"Internal playback; MIDI optional. {route}; {port_status}"
    banks = ",".join(str(num) for num, bank in enumerate(host.sequencer.banks, 1)
                     if bank is not None and bank.linked_track == index)
    if banks:
        route += f"; seq bank {banks}"
    if index in SEQUENCE_TRACKS and host.midi.beatstep.input_port_name:
        channel = host.midi.beatstep.profile.sequence_channels[SEQUENCE_TRACKS.index(index)]
        route += f"; BeatStep ch {channel + 1}"
    return f"{route}; {port_status}"


def _source_text(track) -> str:
    if track is None:
        return "Empty"
    if is_deck_track(track):
        source = track.source_type.capitalize()
        title = current_song_label(track.deck)
        if deck_selection_failed(track.deck):
            return f"{source} selection failed; still on {title}"
        return f"{source}: {title}" if title else source
    plugin = plugin_name(track.plugin)
    path = track.vcv_patch_path if track.source_type == "vcv" else track.pd_patch_path
    patch = f"{Path(path).stem} / " if path else ""
    return f"{track.source_type.upper()}: {patch}{plugin}"


def signal_check_state(host: VcpiCore) -> SignalCheckState:
    """Describe the focused path, not whether audio or MIDI is passing through it."""
    index, _ = host.track_focus.snapshot()
    engine = host.engine
    with getattr(engine, "state_lock", nullcontext()):
        tracks = engine.tracks
        track = tracks[index]
        health = output_health(host)
        direct = health.direct.get(index)
        running, failure = direct is not None or health.master is not None, health.stream.failure
        reason, severity = (track_path_blocker(track, first_solo(tracks), health, engine.master_gain, index=index)
                            or ("no known blocker", "neutral"))
        notice = " ".join(reason.split())
        audio = "Failed" if failure else "Running" if running else "Stopped"
        device = format_audio_route(direct or health.master)
        stages = (
            ("MIDI input", _midi_path(host, index, is_deck_track(track))),
            ("Source", _source_text(track)),
            ("Track FX", f"{effect_chain(track.effects)}; gain {track.gain:g}" if track else "No track"),
            ("Master", f"{effect_chain(engine.master_effects)}; gain {engine.master_gain:g}"),
            ("Output", f"{audio}: {device}"),
        )
        return SignalCheckState(index + 1, track.name if track else "Empty", notice[:1].upper() + notice[1:],
                                severity, stages)
