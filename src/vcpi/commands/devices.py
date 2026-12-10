"""Devices command handlers."""

from collections import Counter
import math
import shlex

from vcpi.midi import list_midi_input_ports, list_midi_output_ports
from vcpi.presentation.health import output_health
from vcpi.presentation.status import format_headphone_cue, format_audio_route

from .context import track_index
from .help import HELP_TOPICS


MIDI_CONTROLLERS = ("midimix", "xonek2")
MIDI_ROLES = ("generic", "beatstep", *MIDI_CONTROLLERS)
MIDI_CONTROLLER_PORTS = {"input": "input", "leds": "output"}


def quote_endpoint(name):
    # A quoted 'stop' is an endpoint, not the role stop action.
    return "'stop'" if name == "stop" else shlex.quote(name)


def _audio_devices(ctx, direction):
    devices = ctx.host.outputs.devices(direction, refresh=True)
    if not devices:
        ctx.emit(f"  No audio {direction} devices found.")
    for device in devices:
        channels = device[f"max_{direction}_channels"]
        selector = device["selector"]
        label = shlex.quote(device["name"] if selector is None else selector)
        ambiguity = " [ambiguous; cannot select]" if selector is None else ""
        ctx.emit(f"  {label} ({device['hostapi_name']}; {direction} channels 1–{channels}){ambiguity}")


def audio(ctx, arg):
    """Discover audio endpoints or control a master or headphone cue route."""
    usage = HELP_TOPICS["audio"][1]
    parts = ctx.tokens(arg, usage)
    if parts is None:
        return
    host = ctx.host
    try:
        match parts:
            case ["input" | "output" as direction]:
                _audio_devices(ctx, direction)
                return
            case ["master" | "cue" as role, endpoint, left, right]:
                try:
                    channels = int(left), int(right)
                except ValueError:
                    ctx.emit("Error: output channels must be integers (left, right)")
                    ctx.emit(f"Usage: {usage}")
                    return
                start = host.outputs.start_master if role == "master" else host.outputs.start_cue
                start(endpoint, channels)
            case ["master", "stop"]:
                host.outputs.stop_master()
            case ["cue", "stop"]:
                host.outputs.stop_cue()
            case ["cue", "on" | "off" as setting]:
                host.outputs.cue.arm(setting == "on")
            case ["cue", "level", value]:
                host.outputs.cue.set_level(float(value))
            case ["cue", "mix", value]:
                host.outputs.cue.set_mix(float(value))
            case ["cue"]:
                pass
            case _:
                ctx.emit(f"Usage: {usage}")
                return
        if parts[0] == "master":
            ctx.emit(f"  Master output: {format_audio_route(output_health(host).master)}")
        else:
            ctx.emit(f"  Headphone cue: {format_headphone_cue(output_health(host), host.track_focus)}")
    except Exception as error:
        ctx.emit(f"Error: {error}")


def midi(ctx, arg):
    """Discover MIDI endpoints or connect and stop individual roles."""
    usage = HELP_TOPICS["midi"][1]
    parts = ctx.tokens(arg, usage)
    if parts is None:
        return
    role = parts[0] if parts else ""
    args = parts[1:]
    host = ctx.host
    try:
        if role in ("input", "output") and not args:
            ports = list_midi_input_ports() if role == "input" else list_midi_output_ports()
            if not ports:
                ctx.emit(f"  No MIDI {role} ports found.")
            for name, count in Counter(ports).items():
                ambiguity = f" [ambiguous; {count} ports]" if count > 1 else ""
                ctx.emit(f"  {quote_endpoint(name)}{ambiguity}")
            return
        if role not in MIDI_ROLES:
            ctx.emit(f"Usage: {usage}")
            return
        direction = "input"
        depth = 1
        if role in MIDI_CONTROLLERS:
            if not args or args[0] not in MIDI_CONTROLLER_PORTS:
                ctx.emit(f"Usage: {HELP_TOPICS['midi ' + role][1]}")
                return
            direction = MIDI_CONTROLLER_PORTS[args[0]]
            depth = 2
            args = parts[depth:]
        # Quoted and escaped spellings are names even for a port named "stop".
        stopping = args and args[0] == "stop" and arg.split(None, depth + 1)[depth] == "stop"
        if role == "generic" and stopping and len(args) == 2:
            host.close_midi_input(args[1])
            ctx.emit(f"  Closed: {args[1]}")
            return
        if len(args) != 1:
            topic = "midi " + " ".join(parts[:depth])
            ctx.emit(f"Usage: {HELP_TOPICS[topic][1]}")
            return
        endpoint = args[0]
        if stopping:
            if role == "generic":
                ctx.emit("Usage: midi generic stop <name>")
            elif role == "beatstep":
                host.close_beatstep_midi()
                ctx.emit("  BeatStep Pro closed; automatic reconnection disabled.")
            elif role == "xonek2":
                host.close_xonek2_midi(direction)
                ctx.emit(f"  Xone:K2 MIDI {direction} closed.")
            elif direction == "input":
                host.midimix.close_input()
                ctx.emit("  MIDI Mix input closed.")
            else:
                host.midimix.close_output()
                ctx.emit("  MIDI Mix LED output closed.")
        elif role == "generic":
            controller = host.open_midi_input(endpoint)
            ctx.emit(f"  Opened: {controller.port_name}")
        elif role == "beatstep":
            host.open_beatstep_midi(endpoint)
            ctx.emit(f"  BeatStep Pro opened: {host.beatstep.input_port_name}")
        elif role == "xonek2":
            name = host.open_xonek2_midi(direction, endpoint)
            ctx.emit(f"  Xone:K2 MIDI {direction} opened: {name}")
        elif direction == "input":
            host.open_mixer_midi(endpoint)
            ctx.emit(f"  MIDI Mix input opened: {host.mixer_midi_name}")
        else:
            host.open_mixer_midi_out(endpoint)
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
