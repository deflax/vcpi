"""Devices command handlers."""

import math
from vcpi.midi import list_midi_input_ports, list_midi_output_ports
from vcpi.presentation.status import format_output_device, format_realtime
from .context import track_index


_AUDIO_USAGE = "audio start [device] | audio stop | audio devices | audio diagnose | audio cue ..."
_CUE_USAGE = "audio cue [devices | start <device> | stop | on | off | level <0..1> | mix <0..1>]"


def _audio_cue(ctx, args):
    try:
        match args:
            case []:
                pass
            case ["devices"]:
                devices = ctx.host.cue.refresh_devices()
                if not devices:
                    ctx.emit("  No audio devices available.")
                for device, reason in ctx.host.cue.device_choices():
                    marker = f" [unavailable: {reason}]" if reason else ""
                    ctx.emit(f"  [{device['index']}] {device['name']} ({device['max_output_channels']} out){marker}")
                return
            case ["start", device]:
                ctx.host.start_cue(device)
            case ["stop"]:
                ctx.host.cue.stop()
            case ["on" | "off" as setting]:
                ctx.host.cue.arm(setting == "on")
            case ["level", value]:
                ctx.host.cue.set_level(float(value))
            case ["mix", value]:
                ctx.host.cue.set_mix(float(value))
            case _:
                ctx.emit(f"Usage: {_CUE_USAGE}")
                return
    except (ValueError, RuntimeError, OSError) as error:
        ctx.emit(f"Error: {error}")
        return
    cue = ctx.host.cue.snapshot()
    if cue.index is None:
        detail = f" | {cue.error}" if cue.error else ""
        ctx.emit(f"  Headphone cue: closed{detail}")
    else:
        source = "off"
        if cue.armed:
            source = "on (master)" if cue.mix == 1 else f"on (track {ctx.host.track_focus.snapshot()[0] + 1})"
        ctx.emit(f"  Headphone cue: [{cue.index}] {cue.name} | {source} | level={cue.level:g} | mix={cue.mix:g}")


def audio(ctx, arg):
    """Audio commands: master output, headphone cue, devices and diagnostics.

    Subcommands:
      audio start [device]  -- start audio engine
      audio stop            -- stop audio engine
      audio devices         -- list available output devices
      audio diagnose        -- inspect MIDI delivery and lifetime signal peaks
      audio cue             -- inspect or control a separate focused-track headphone output
    """
    parts = ctx.tokens(arg, _AUDIO_USAGE)
    if parts is None:
        return
    if not parts:
        ctx.emit(f"Usage: {_AUDIO_USAGE}")
        return

    sub = parts[0]
    if sub == "cue":
        _audio_cue(ctx, parts[1:])
        return
    if (sub == "start" and len(parts) > 2) or (sub != "start" and len(parts) != 1):
        ctx.emit(f"Usage: {_AUDIO_USAGE}")
        return

    if sub == "start":
        dev = " ".join(parts[1:]) if len(parts) > 1 else None
        if dev and dev.isdigit():
            dev = int(dev)
        try:
            ctx.host.start_audio(dev)
            engine = ctx.host.engine
            device = format_output_device(engine.audio_output_name, engine.audio_output_index)
            ctx.emit(f"  Audio started: {device} | backend={engine.backend_label}")
        except Exception as e:
            ctx.emit(f"Error: {e}")

    elif sub == "stop":
        ctx.host.stop_audio()

    elif sub == "devices":
        devices = ctx.host.engine.audio_devices
        if not devices:
            ctx.emit("  No audio devices available.")
        for device in devices:
            engine = ctx.host.engine
            selected = device["index"] == engine.audio_output_index
            marker = (" [active]" if engine.running else " [last opened]") if selected else ""
            ctx.emit(
                f"  [{device['index']}] {device['name']} "
                f"({device['max_input_channels']} in, "
                f"{device['max_output_channels']} out; {device['hostapi_name']}){marker}"
            )

    elif sub == "diagnose":
        try:
            diagnosis = ctx.host.engine.request("diagnose")
        except Exception as e:
            ctx.emit(f"Error: {e}")
            return
        output = diagnosis["output"]
        ctx.emit(
            f"  Output: {format_output_device(output['output_name'], output['output_index'])} "
            f"| backend={output['backend_label']} "
            f"| running={output['running']} "
            f"| master gain={output['master_gain']:.3f}"
        )
        ctx.emit(f"  Output realtime: {format_realtime(output['realtime'])}")
        ctx.emit(
            f"  Callbacks={output['callback_count']} "
            f"| render errors={output['render_errors']} "
            f"| underruns={output['underruns']} "
            f"| deadline misses={output['deadline_misses']}"
        )
        ctx.emit("  Peaks are absolute-sample high-water marks, not current levels.")
        ctx.emit(
            f"  Output peak since audio-owner creation "
            f"(final device samples): {output['output_peak']:.6g}"
        )
        if not diagnosis["tracks"]:
            ctx.emit("  No loaded tracks.")
        for track in diagnosis["tracks"]:
            ctx.emit(
                f"  Track {track['index']}: {track['name']} "
                f"| gain={track['gain']:.3f} "
                f"| muted={track['muted']} | solo={track['solo']}"
            )
            ctx.emit(
                f"    MIDI sent={track['midi_sent']} "
                f"consumed={track['midi_consumed']} pending={track['midi_pending']} "
                f"| missing blocks={track['misses']}"
            )
            ctx.emit(
                f"    Audio peak since track creation "
                f"(before mixer gain/mute/solo): {track['audio_peak']:.6g}"
            )
            ctx.emit(f"    Worker failure: {track['worker_failure'] or 'none'}")
            ctx.emit(f"    Realtime: {format_realtime(track['realtime'])}")

    else:
        ctx.emit(f"Unknown audio subcommand: {sub}")


MIDI_TEMPLATES = {"input": ("generic", "beatstep", "midimix", "xonek2"),
                  "output": ("midimix", "xonek2")}
_MIDI_USAGE = ("midi ports input|output | midi input generic|beatstep|midimix|xonek2 ... | "
               "midi output midimix|xonek2 ...; see help midi")
_MIDI_CONNECTION_USAGE = {
    ("input", "generic"): "midi input generic <port> | midi input generic close <active-number>",
    ("input", "beatstep"): "midi input beatstep [port] | midi input beatstep close",
    ("input", "midimix"): "midi input midimix <port> | midi input midimix close",
    ("output", "midimix"): "midi output midimix <port> | midi output midimix close",
    ("input", "xonek2"): "midi input xonek2 [port] | midi input xonek2 close",
    ("output", "xonek2"): "midi output xonek2 [port] | midi output xonek2 close",
}


def midi(ctx, arg):
    """List MIDI ports or open and close a port for a specific template."""
    parts = ctx.tokens(arg, _MIDI_USAGE)
    if parts is None:
        return
    if not parts:
        ctx.emit(f"Usage: {_MIDI_USAGE}")
        return
    direction = parts[0].lower()
    if direction == "ports":
        if len(parts) != 2 or parts[1].lower() not in MIDI_TEMPLATES:
            ctx.emit("Usage: midi ports input | midi ports output")
            return
        direction = parts[1].lower()
        try:
            ports = list_midi_input_ports() if direction == "input" else list_midi_output_ports()
        except Exception as error:
            ctx.emit(f"Error: {error}")
            return
        if not ports:
            ctx.emit(f"  No MIDI {direction} ports found.")
        for index, name in enumerate(ports):
            ctx.emit(f"  [{index}] {name}")
        return
    if direction not in MIDI_TEMPLATES:
        ctx.emit(f"Usage: {_MIDI_USAGE}")
        return
    templates = MIDI_TEMPLATES[direction]
    if len(parts) < 2 or parts[1].lower() not in templates:
        ctx.emit(f"Usage: midi {direction} {'|'.join(templates)} ...; see help midi {direction}")
        return
    _midi_connection(ctx, direction, parts[1].lower(), parts[2:])


def _midi_connection(ctx, direction, template, args):
    closing = bool(args) and args[0].lower() == "close"
    if closing:
        valid = len(args) == (2 if template == "generic" else 1)
    else:
        valid = len(args) == 1 or (not args and template in ("beatstep", "xonek2"))
    if not valid:
        ctx.emit(f"Usage: {_MIDI_CONNECTION_USAGE[direction, template]}")
        return
    host = ctx.host
    try:
        if closing:
            if template == "generic":
                index = int(args[1]) - 1
                if not 0 <= index < len(host.midi_inputs):
                    raise ValueError("active input number must identify an open generic input")
                host.close_midi_input(index)
                ctx.emit("  Closed.")
            elif template == "beatstep":
                host.close_beatstep_midi()
                ctx.emit("  BeatStep Pro closed; automatic reconnection disabled.")
            elif template == "xonek2":
                host.close_xonek2_midi(direction)
                ctx.emit(f"  Xone:K2 MIDI {direction} closed.")
            elif direction == "input":
                host.midimix.close_input()
                ctx.emit("  MIDI Mix input closed.")
            else:
                host.midimix.close_output()
                ctx.emit("  MIDI Mix LED output closed.")
        elif template == "generic":
            controller = host.open_midi_input(args[0])
            ctx.emit(f"  Opened: {controller.port_name}")
        elif template == "beatstep":
            host.open_beatstep_midi(args[0] if args else None)
            ctx.emit(f"  BeatStep Pro opened: {host.beatstep.input_port_name}")
        elif template == "xonek2":
            name = host.open_xonek2_midi(direction, args[0] if args else None)
            ctx.emit(f"  Xone:K2 MIDI {direction} opened: {name}")
        elif direction == "input":
            host.open_mixer_midi(args[0])
            ctx.emit(f"  MIDI Mix input opened: {host.mixer_midi_name}")
        else:
            host.open_mixer_midi_out(args[0])
            ctx.emit(f"  MIDI Mix LED output opened: {host.mixer_midi_out_name}")
    except Exception as error:
        ctx.emit(f"Error: {error}")


def note(ctx, arg):
    """Send a timed MIDI test note."""
    usage = "note <track 1-16> <midi_note> [--velocity <0..127>] [--duration-ms <milliseconds>]"
    parts = ctx.tokens(arg, usage)
    if parts is None:
        return
    try:
        if len(parts) < 2:
            raise ValueError("track and MIDI note are required")
        idx = track_index(int(parts[0]))
        note = int(parts[1])
        options = {}
        for offset in range(2, len(parts), 2):
            flag = parts[offset]
            if flag not in ("--velocity", "--duration-ms") or flag in options or offset + 1 == len(parts):
                raise ValueError("expected each note option once with one value")
            options[flag] = parts[offset + 1]
        velocity = int(options.get("--velocity", "100"))
        duration = float(options.get("--duration-ms", "300"))
        if not 0 <= note <= 127 or not 0 <= velocity <= 127:
            raise ValueError("MIDI note and velocity must be integers from 0 to 127")
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("duration-ms must be a positive finite number")
        ctx.host.send_note(idx, note, velocity, duration / 1000.0)
    except (ValueError, OverflowError) as error:
        ctx.emit(f"Error: {error}")
        ctx.emit(f"Usage: {usage}")
