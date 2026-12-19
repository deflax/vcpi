"""One track's cached routing and measured mix peaks for Signal Check."""

import json
from math import isfinite
from typing import TYPE_CHECKING

from vcpi.models import NUM_TRACKS, is_deck_track
from vcpi.presentation.health import OutputHealth, first_solo, output_health
from vcpi.presentation.screen_signal_check import midi_path, source_text
from vcpi.presentation.signal_flow import TrackFlow, effect_chain, track_flow
from vcpi.presentation.status import cue_source_label, format_audio_route

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


SIGNAL_PANEL_REQUEST = "\x02signal-check"


def _notice(flow: TrackFlow, source_panel: str) -> dict:
    if flow.blocked_at is None:
        return {"text": "No known blocker via " + ", ".join(flow.paths), "severity": "neutral", "panel": None}
    reason, severity = flow.state
    panel = {"source": source_panel, "mixer": "f4", "output": "f2"}[flow.blocked_at]
    text = " ".join(reason.split())
    return {"text": text[:1].upper() + text[1:], "severity": severity, "panel": panel}


def _stage(label: str, text: str, panel: str) -> dict:
    return {"label": label, "text": text, "panel": panel}


def _outputs(outputs, health: OutputHealth, flow: TrackFlow, index: int, focus: int):
    if health.master:
        state = "eligible" if flow.master else flow.mix_blocker or "source blocked"
        master = f"{format_audio_route(health.master)}; active; {state}"
    else:
        master = "closed"
        if saved := getattr(outputs, "master_preference", None):
            master += f"; configured: {saved if isinstance(saved, str) else format_audio_route(saved)}"
    yield _stage("Master out", master, "f2")

    if direct := health.direct.get(index):
        state = "eligible" if flow.direct else "source blocked"
        yield _stage("Direct out", f"{format_audio_route(direct)}; active; {state}; pre-EQ/fader", "f2")
    elif saved := getattr(outputs, "direct_preferences", {}).get(index):
        error = outputs.direct_errors.get(index)
        state = f"waiting: {error}" if error else "waiting"
        yield _stage("Direct out", f"{format_audio_route(saved)}; {state}", "f2")

    cue = health.cue
    if health.cue_state != "closed":
        device = format_audio_route(cue.route or cue.preferred_route)
        state = cue.error or health.cue_state
        if health.cue_state == "on":
            source = cue_source_label(cue.mix, f"focus {focus + 1:02d}")
            tap = f"eligible via {flow.cue_tap}" if flow.cue_tap else "no contribution from this track"
            state = f"{source}; level {cue.level:g}; mix {cue.mix:g}; {tap}"
        yield _stage("Cue", f"{device}; {state}", "f4" if health.cue_state in ("on", "off") else "f2")


def _peak(value: float) -> float | None:
    return value if value >= 0 and isfinite(value) else None


def signal_panel_request(host: "VcpiCore", payload: str) -> dict[str, object]:
    request = json.loads(payload)
    if not isinstance(request, dict) or request.keys() - {"track"}:
        raise ValueError("expected an optional track number")
    focus, _ = host.track_focus.snapshot()
    number = request.get("track", focus + 1)
    if type(number) is not int or not 1 <= number <= NUM_TRACKS:
        raise ValueError("invalid track number")
    index = number - 1
    engine = host.engine
    with engine.state_lock:
        tracks = engine.tracks
        track = tracks[index]
        health = output_health(host)
        stream = health.stream
        flow = track_flow(track, first_solo(tracks), health, engine.master_gain, index, focus, detailed=True)
        deck = is_deck_track(track)
        source_panel = "f5" if deck and not track.worker_failure else "f7"
        source = source_text(track)
        if deck:
            source += "; playing" if track.deck.get("play") else "; paused"
        capture = "No capture route"
        if route := getattr(host.outputs, "input_preferences", {}).get(index):
            status = host.outputs.input_status(index, running=stream.running)
            capture = f"{format_audio_route(route)}; {status}"
        mixer = "No track"
        if track is not None:
            mixer = (f"{'enabled' if track.enabled else 'disabled'}; gain {track.gain:g}; "
                     f"mute {'on' if track.muted else 'off'}; solo {'on' if track.solo else 'off'}")
        stages = [
            _stage("MIDI input", midi_path(host, index, deck), "f6"),
            _stage("Audio input", capture, "f2"),
            _stage("Source", source, source_panel),
            _stage("Inserts", effect_chain(track.effects) if track else "No track", "f7"),
            _stage("Mixer", mixer, "f4"),
            _stage("Master", f"{effect_chain(engine.master_effects)}; gain {engine.master_gain:g}", "f4"),
            *_outputs(host.outputs, health, flow, index, focus),
        ]
        return {
            "track": number, "tracks": [item.name if item is not None else None for item in tracks],
            "notice": _notice(flow, source_panel), "stages": stages,
            "meters": {
                "track": _peak(stream.track_peak(index)) if stream.running and track is not None else None,
                "master": _peak(stream.master_peak) if stream.running else None,
            },
        }
