"""Inspection command handlers."""

import logging

from vcpi.logging_setup import set_log_level
from vcpi.models import SCREEN_MODES
from vcpi.processes import render_processes
from vcpi.presentation.signal_flow import build_flow_snapshot, render_flow_snapshot
from vcpi.presentation.show_request import parse_show
from vcpi.presentation.status import format_realtime, render_status
from vcpi.presentation.terminal_text import terminal_literal

from .help import HELP_TOPICS


def show(ctx, arg):
    """Inspect cached routing, metadata, and diagnostics: show [target]

    Bare show prints an overview. Use show midi [midimix|beatstep|xonek2] for routing and mappings.
    """
    try:
        view = parse_show(arg)
        snapshot = build_flow_snapshot(ctx.host)
        ctx.emit(render_flow_snapshot(snapshot, None if view == "all" else view))
        if view == "audio":
            _live_audio(ctx)
    except ValueError as error:
        ctx.emit(f"Error: {error}")


def _live_audio(ctx):
    """Supplement the cached audio view with counters from its owner."""
    try:
        diagnosis = ctx.host.engine.request("diagnose")
    except Exception as error:
        ctx.emit(f"  Live audio diagnostics unavailable: {error}")
        return
    output = diagnosis["output"]
    # Native stats retain the previous endpoint after the stream stops.
    device = (f"index={output['output_index']} | name={output['output_name'] or 'unknown'}"
              if output["running"] else "closed")
    ctx.emit(terminal_literal(
        f"  Output: backend={output['backend_label']} | running={output['running']} "
        f"| primary device: {device} | master gain={output['master_gain']:.3f}"))
    ctx.emit(f"  Output realtime: {format_realtime(output['realtime'])}")
    ctx.emit(f"  Callbacks={output['callback_count']} | render errors={output['render_errors']} "
             f"| underruns={output['underruns']} | deadline misses={output['deadline_misses']}")
    ctx.emit("  Peaks are absolute-sample high-water marks, not current levels.")
    ctx.emit(f"  Output peak since audio-owner creation (final device samples): {output['output_peak']:.6g}")
    if not diagnosis["tracks"]:
        ctx.emit("  No loaded tracks.")
    for track in diagnosis["tracks"]:
        ctx.emit(f"  Track {track['index']}: {track['name']} | gain={track['gain']:.3f} "
                 f"| muted={track['muted']} | solo={track['solo']}")
        ctx.emit(f"    MIDI sent={track['midi_sent']} consumed={track['midi_consumed']} "
                 f"pending={track['midi_pending']} | missing blocks={track['misses']}")
        ctx.emit(f"    Audio peak since track creation (before mixer gain/mute/solo): {track['audio_peak']:.6g}")
        ctx.emit(f"    Worker failure: {track['worker_failure'] or 'none'}")
        ctx.emit(f"    Realtime: {format_realtime(track['realtime'])}")


def screen(ctx, arg):
    """Report the selected LCD page, optionally changing it first."""
    usage = HELP_TOPICS["screen"][1]
    parts = ctx.tokens(arg, usage)
    if parts is None:
        return
    if parts and (len(parts) != 1 or parts[0] not in SCREEN_MODES):
        ctx.emit("Error: expected a single page or mode")
        ctx.emit(f"Usage: {usage}")
        return
    pages = ctx.host.screen_pages
    if parts:
        if parts[0] == "auto":
            pages.enable_auto()
        elif parts[0] == "follow":
            pages.enable_follow()
        else:
            pages.select(parts[0])
    page, mode = pages.snapshot()
    ctx.emit(f"Screen page: {page}" + (f" ({mode})" if mode != "pinned" else ""))


def debug(ctx, arg):
    """Show or toggle daemon debug logging: debug [on|off]

    debug on enables DEBUG logging in the daemon and live audio workers.
    debug off returns logging to INFO. New workers inherit the setting.
    Changes last until the daemon exits; logs stay in its terminal/service log.
    Raw native/plugin output is discarded unless debug is on, then shown with
    [daemon], [audio], or [track N] prefixes. No per-process log files are kept.
    For startup diagnostics, launch with LOG_LEVEL=DEBUG ./vcpid.
    """
    mode = arg.strip().lower()
    if mode not in ("", "on", "off"):
        ctx.emit("Usage: debug [on|off]")
        return
    if mode:
        level = "DEBUG" if mode == "on" else "INFO"
        try:
            ctx.host.engine.request("set_log_level", level=level)
        except Exception as error:
            ctx.emit(f"Error: {error}")
            return
        set_log_level(level)
    level = logging.getLogger().getEffectiveLevel()
    ctx.emit(f"  Debug logging: {'on' if level <= logging.DEBUG else 'off'} "
                f"(log level: {logging.getLevelName(level)})")


def status(ctx, arg):
    """Overall status: status"""
    if arg.strip():
        ctx.emit("Usage: status")
        return
    ctx.emit(render_status(ctx.host))


def ps(ctx, arg):
    """Show processes and threads: ps [--all] [--cpu | --mem]

    Includes the daemon and all descendants (audio, tracks, helpers), not
    the separate CLI client. Samples CPU over ~200 ms; 100% is one vcpi.
    Process rows show total CPU, resident memory (MiB), state and thread
    count. Thread rows show native TIDs and CPU, not separate memory.
    Idle generically named threads are hidden; ps --all shows every thread.
    Main threads and known native render threads remain visible.
    Sort descending by CPU (including threads) or process RSS.
    """
    options = ctx.tokens(arg, "ps [--all] [--cpu | --mem]")
    if options is None:
        return
    if (any(option not in ("--all", "--cpu", "--mem") for option in options)
            or len(options) != len(set(options))
            or ("--cpu" in options and "--mem" in options)):
        ctx.emit("Usage: ps [--all] [--cpu | --mem]")
        return
    sort_by = "cpu" if "--cpu" in options else "mem" if "--mem" in options else None
    try:
        ctx.emit(render_processes(ctx.host, show_all="--all" in options,
                                     sort_by=sort_by))
    except (OSError, RuntimeError) as exc:
        ctx.emit(f"Error collecting process resources: {exc}")
