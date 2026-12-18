"""System status panel renderer for vcpi.

Displays audio engine state, backend, MIDI connections, Ableton Link,
session path, render worker capacity, callback health, and dependency availability.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from vcpi.deck_bank import current_song_label
from vcpi.models import is_deck_track, is_empty_loop
from vcpi.presentation.health import OutputHealth, output_health
from vcpi.presentation.terminal_text import terminal_literal
from vcpi.deps import HAS_LINK, HAS_RTMIDI, HAS_MIDO

if TYPE_CHECKING:
    from vcpi.host import VcpiCore


def format_audio_route(route) -> str:
    if route is None:
        return "closed"
    left, right = route.channels
    return f"{route.name} ({route.hostapi_name}) ch {left} {right}"


def cue_source_label(mix, focused):
    """Name the taps that actually make up the configured headphone mix."""
    if mix == 1:
        return "master mix"
    focused = f"{focused} (post-EQ, pre-fader)"
    return focused if mix == 0 else f"{focused} + master mix"


def format_headphone_cue(health: OutputHealth, focus) -> str:
    """Describe the headphone path using the same sample as the master row."""
    cue = health.cue
    if health.cue_state == "failed":
        return f"closed | {cue.error}"
    if health.cue_state == "waiting":
        return f"waiting | {format_audio_route(cue.route or cue.preferred_route)}"
    if health.cue_state == "closed":
        return "closed"

    source = "off"
    if cue.armed:
        index, _ = focus.snapshot()
        source = f"on: {cue_source_label(cue.mix, f'track {index + 1}')}"
    device = format_audio_route(cue.route)
    return f"{device} | {source} | level={cue.level:g} | mix={cue.mix:g}"


def format_realtime(info: dict) -> str:
    """Describe native scheduling observations with platform-specific semantics."""
    if not info:
        return "not reported"
    state = info["state"]
    if state == "unsupported":
        return "unsupported"
    if state == "disabled":
        return f"disabled: promotion not requested; OS policy unchanged, TID {info['thread_id']}"
    policy = info.get("policy", "unknown")
    requested_policy = info.get("requested_policy") or (
        policy if policy in {"THREAD_TIME_CONSTRAINT", "CoreAudio"} else "SCHED_FIFO"
    )
    requested = info["requested_priority"]
    if state in {"inactive", "pending"}:
        request = requested_policy
        if requested_policy == "SCHED_FIFO":
            request += f" priority {requested}"
        return f"{state} (requested {request})"
    if requested_policy == "CoreAudio":
        text = f"{state}: {policy}"
    elif requested_policy == "THREAD_TIME_CONSTRAINT":
        text = (
            f"{state}: {policy} (requested {requested_policy}), TID {info['thread_id']}"
        )
        if state == "configured":
            text += " (startup accepted; live policy not monitored)"
    else:
        text = (
            f"{state}: {policy} priority {info['priority']}"
            f" (requested {requested}), TID {info['thread_id']}"
        )
    if info["error"]:
        domain = info.get("error_domain") or (
            "mach" if requested_policy == "THREAD_TIME_CONSTRAINT" else "errno"
        )
        message = (
            os.strerror(info["error"])
            if domain == "errno"
            else info.get("error_message")
        )
        text += f", {domain}={info['error']}"
        if message:
            text += f" ({message})"
    return text


def render_status(host: VcpiCore) -> str:
    """Return an ASCII status box using control state and cached audio health.

    Parameters
    ----------
    host : VcpiCore
        The running host instance.
    """
    engine = host.engine
    health = output_health(host)

    rows: list[tuple[str, str]] = []
    track_failures: list[tuple[str, str]] = []

    # -- Audio configuration -------------------------------------------------
    rows.append(("Audio owner", f"PID {engine.owner_pid} (output mixer and master effects)"))
    preferred = host.outputs.master_preference
    rows.append(("Preferred master", f"pending | {preferred}" if isinstance(preferred, str)
                 else format_audio_route(preferred)))
    rows.append(("Backend", engine.backend_label))
    rows.append(("Output realtime", format_realtime(engine.output_realtime)))

    # -- Render capacity and callback health ---------------------------------
    # Capacity is the maximum worker count, not active threads/eligible tracks.
    workers = engine.render_workers
    tracks = health.stream.render_tracks
    cpus = os.cpu_count() or 0
    mode = "idle" if tracks == 0 else "isolated processes"
    track_label = "track" if tracks == 1 else "tracks"
    rows.append(
        ("Render", f"max: {workers} track processes / {cpus} CPUs"
         f"  (last callback: {tracks} eligible {track_label}, {mode})")
    )
    rows.append(("Callbacks", str(engine.callback_count)))
    rows.append(
        ("Callback time", f"last: {engine.last_callback_ms:.3f} ms"
         f"  peak: {engine.peak_callback_ms:.3f} ms"
         f"  deadline: {engine.block_period_ms:.3f} ms")
    )
    rows.append(("Deadline misses", str(engine.deadline_misses)))
    rows.append(("Underruns", str(engine.underruns)))
    rows.append(("Render errors", str(engine.render_errors)))
    buffering_ms = host.buffer_size * 1000.0 / host.sample_rate
    rows.append(("Track buffering", f"{host.buffer_size} samples / {buffering_ms:.3f} ms (1 block)"))
    for index, track in enumerate(engine.tracks):
        if track is None:
            continue
        state = f"FAILED: {track.worker_failure}" if track.worker_failure else "ready"
        worker_row = (f"Track {index + 1} worker",
                      f"PID {track.worker_pid}  {state}  missing blocks: {track.worker_misses}")
        (track_failures if track.worker_failure else rows).append(worker_row)
        rows.append((f"Track {index + 1} realtime", format_realtime(track.worker_realtime)))
        if is_deck_track(track):
            deck = track.deck
            title = current_song_label(deck, "(empty)" if is_empty_loop(track) else "(loading)")
            rows.append((f"Track {index + 1} {track.source_type}",
                         f"{title} | {deck.get('state', 'unknown')} | "
                         f"{'playing' if deck.get('play') else 'paused'} | "
                         f"{deck.get('position', 0):.2f}/{deck.get('duration', 0):.2f}s | "
                         f"pitch {deck.get('pitch', 0):+.2f}%"))
            if deck.get("error"):
                track_failures.append((f"Track {index + 1} {track.source_type} error", str(deck["error"])))

    rows.append(("", ""))  # spacer

    # -- MIDI ----------------------------------------------------------------
    if host.midi.inputs:
        for ctrl in host.midi.inputs:
            rows.append(("MIDI IN", ctrl.port_name or getattr(ctrl, "label", "?")))
    else:
        rows.append(("MIDI IN", "(none)"))

    rows.append(("MIDIMix IN", host.midi.midimix.input_port_name or "closed"))
    rows.append(("MIDIMix OUT", host.midi.midimix.output_port_name or "closed"))
    rows.append(("BeatStep Pro IN", host.midi.beatstep.input_port_name or "closed"))
    rows.append(("Xone:K2 IN", host.midi.xonek2.input_port_name or "closed"))
    rows.append(("Xone:K2 OUT", host.midi.xonek2.output_port_name or "closed"))

    rows.append(("", ""))  # spacer

    # -- Link ----------------------------------------------------------------
    timeline = host.timeline
    sample = timeline.cached_snapshot
    rows.append(("Link", "disabled" if sample.link_peers is None else f"enabled ({sample.link_peers} peers)"))

    # -- Session -------------------------------------------------------------
    if host.loaded_session_path:
        rows.append(("Session", str(host.loaded_session_path)))
    else:
        rows.append(("Session", str(host.session_path)))

    rows.append(("", ""))  # spacer
    dependencies = (
        ("native audio (JUCE/PortAudio)", engine.native_dependencies["native"]),
        ("aalink", HAS_LINK),
        ("python-rtmidi", HAS_RTMIDI),
        ("mido", HAS_MIDO),
    )
    rows.append(("Dependencies", " | ".join(
        f"{name}: {'OK' if available else 'MISSING'}" for name, available in dependencies
    )))

    # -- Operational summary -------------------------------------------------
    rows.append(("", ""))
    failure = health.stream.failure
    audio_state = "RUNNING" if health.stream.running else "STOPPED"
    rows.append(("Audio", f"{audio_state}  (sr={host.sample_rate} buf={host.buffer_size})"))
    rows.append(("Master output", format_audio_route(health.master)))
    rows.append(("Headphone cue", format_headphone_cue(health, host.track_focus)))
    rows.append(("Clock", f"{sample.bpm:.2f} BPM | selected={sample.source} "
                 f"active={sample.active_source} | {sample.status}"))
    rows.append(("Transport", f"{'running' if sample.running else 'stopped'} | "
                 f"beat {sample.beat:.3f} | bar phase {sample.beat % timeline.BAR:.3f}/{timeline.BAR:g} | "
                 f"position {'confirmed' if sample.position_confirmed else 'unconfirmed'}"))
    rows.append(("Audio failure", str(failure) if failure else "(none)"))
    rows.extend(track_failures)

    # -- render box ----------------------------------------------------------
    title = "vcpi Status"
    key_width = max(len(k) for k, _ in rows)
    val_width = 0
    for i, (key, value) in enumerate(rows):
        literal = terminal_literal(value)
        if literal != value:
            rows[i] = key, literal
        val_width = max(val_width, len(literal))
    body_width = max(len(title), key_width + 3 + val_width)

    border = "+" + "-" * (body_width + 2) + "+"
    lines = [
        border,
        f"| {title:^{body_width}} |",
        border,
    ]
    for key, val in rows:
        if not key and not val:
            lines.append(f"| {'':<{body_width}} |")
        elif not key:
            lines.append(f"| {val:^{body_width}} |")
        else:
            line_text = f"{key:<{key_width}} : {val}"
            lines.append(f"| {line_text:<{body_width}} |")
    lines.append(border)

    return "\n".join(lines)
