"""Parameters command handlers."""

import shlex

from vcpi.audio.routes import AudioRoute
from vcpi.deck_bank import DECK_LOOP_BARS_BY_LABEL, deck_loop_bars_label

from . import mixer
from .context import channel_index, track_index


TRACK_FOCUS_CONTROL = ".focus"
TRACK_MIDI_IN_CONTROL = ".midi_in"
INPUT_CONTROL = ".in"
OUTPUT_CONTROL = ".out"
OUTPUT_DELAY_CONTROL = ".out_delay"


def parameter_target(host, parts, *, require_master_index=False):
    """Resolve a cached plugin and leave parameter/value arguments unconsumed."""
    if not parts:
        raise ValueError("missing plugin target")
    fx_idx = None
    if parts[0] == "master":
        idx = None
        consumed = 1
        fx_idx = 0
        if len(parts) > 1 and (require_master_index or parts[1].lstrip("+-").isdigit()):
            try:
                fx_idx = int(parts[1]) - 1
            except ValueError:
                raise ValueError("fx_index must be a positive integer") from None
            consumed = 2
        elif require_master_index:
            raise ValueError("missing master fx_index")
        effects = host.engine.master_effects
        if not effects:
            raise ValueError("No master effects loaded")
        if not 0 <= fx_idx < len(effects):
            raise ValueError("fx_index out of range")
        plugin = effects[fx_idx]
    else:
        idx = track_index(int(parts[0]))
        track = host.engine.tracks[idx]
        if track is None:
            raise ValueError(f"Track {parts[0]} is empty")
        consumed = 1
        plugin = track.plugin
        if len(parts) > 1 and parts[1] == "fx":
            if len(parts) < 3:
                raise ValueError("missing track fx_index")
            try:
                fx_idx = int(parts[2]) - 1
            except ValueError:
                raise ValueError("fx_index must be a positive integer") from None
            if not 0 <= fx_idx < len(track.effects):
                raise ValueError("fx_index out of range")
            plugin = track.effects[fx_idx]
            consumed = 3
    if plugin is None:
        raise ValueError("No plugin loaded")
    return idx, fx_idx, plugin, parts[consumed:]


def _emit_track_focus(ctx, index, *, describe=True):
    selected, _ = ctx.host.track_focus.snapshot()
    value = "on" if index == selected else "off"
    choices = "  (choices on)" if describe else ""
    ctx.emit(f"  {TRACK_FOCUS_CONTROL} = {value}{choices}")


def _emit_track_midi_in(ctx, index):
    channels = sorted(channel + 1 for channel, owner in ctx.host.engine.channel_map.items()
                      if owner == index)
    value = ",".join(map(str, channels)) or "off"
    ctx.emit(f"  {TRACK_MIDI_IN_CONTROL} = {value}")


def _midi_channels(value):
    parts = () if value == "off" else value.split(",")
    try:
        return {channel_index(int(part)) for part in parts}
    except ValueError:
        raise ValueError(".midi_in accepts comma-separated channels 1-16 or off") from None


def _emit_route(ctx, control, route):
    if route is None:
        value = "off"
    elif isinstance(route, str):
        # A pending --output selector uses the default stereo pair.
        value = f"{shlex.quote(route)} 1 2"
    else:
        endpoint = f"{route.hostapi_name}::{route.name}"
        left, right = route.channels
        value = f"{shlex.quote(endpoint)} {left} {right}"
    ctx.emit(f"  {control} = {value}")


def _emit_output_delay(ctx, route, *, writing=False):
    if not isinstance(route, AudioRoute):
        ctx.emit(f"  {OUTPUT_DELAY_CONTROL} = off")
        return
    bounds = "" if writing else "  (range 0 .. 1000)"
    ctx.emit(f"  {OUTPUT_DELAY_CONTROL} = {route.delay_ms} ms{bounds}")


def _list_output(ctx, target):
    route = ctx.host.outputs.output_preference(target)
    _emit_route(ctx, OUTPUT_CONTROL, route)
    if isinstance(route, AudioRoute):
        _emit_output_delay(ctx, route)


def _route_control(ctx, tokens, writing):
    target, control = tokens[0], tokens[1]
    is_input = control == INPUT_CONTROL
    if target in ("master", "cue"):
        if is_input:
            raise ValueError(".in applies to numbered tracks only")
    else:
        target = track_index(int(target))
    outputs = ctx.host.outputs
    if writing:
        assign = outputs.set_input if is_input else outputs.set_output
        if len(tokens) == 3 and tokens[2] == "off":
            assign(target, None)
        elif len(tokens) == 5:
            try:
                channels = int(tokens[3]), int(tokens[4])
            except ValueError:
                direction = "input" if is_input else "output"
                raise ValueError(f"{direction} channels must be integers (left, right)") from None
            assign(target, tokens[2], channels)
        else:
            raise ValueError(f"{control} accepts an endpoint and two channels (left, right) or off")
    elif len(tokens) != 2:
        raise ValueError(f"get {control} takes no value")
    route = outputs.input_preference(target) if is_input else outputs.output_preference(target)
    _emit_route(ctx, control, route)


def _list_track_assignments(ctx, index):
    _emit_track_focus(ctx, index)
    _emit_track_midi_in(ctx, index)
    _emit_route(ctx, INPUT_CONTROL, ctx.host.outputs.input_preference(index))
    _list_output(ctx, index)


def _builtin_control(ctx, tokens, *, writing=False):
    if len(tokens) > 1 and tokens[1].startswith("."):
        if tokens[1] in (INPUT_CONTROL, OUTPUT_CONTROL):
            _route_control(ctx, tokens, writing)
            return True
        if len(tokens) != (3 if writing else 2):
            raise ValueError("expected one built-in control name" + (" and one value" if writing else ""))
        target, name = tokens[0], tokens[1]
        if name == OUTPUT_DELAY_CONTROL:
            if target not in ("master", "cue"):
                target = track_index(int(target))
            outputs = ctx.host.outputs
            if writing:
                outputs.set_output_delay(target, float(tokens[2]))
            _emit_output_delay(ctx, outputs.output_preference(target), writing=writing)
        elif name == TRACK_FOCUS_CONTROL:
            if target in ("master", "cue"):
                raise ValueError(".focus applies to numbered tracks only")
            index = track_index(int(target))
            if writing:
                if tokens[2] != "on":
                    raise ValueError(".focus only accepts on; select another track to move focus")
                ctx.host.track_focus.select(index, reselect=True)
            _emit_track_focus(ctx, index, describe=not writing)
        elif name == TRACK_MIDI_IN_CONTROL:
            if target in ("master", "cue"):
                raise ValueError(".midi_in applies to numbered tracks only")
            index = track_index(int(target))
            if writing:
                ctx.host.set_track_midi_channels(index, _midi_channels(tokens[2]))
            _emit_track_midi_in(ctx, index)
        else:
            mixer.control(ctx, target, name, tokens[2] if writing else None)
        return True
    return False


def get(ctx, arg):
    """Read cached source, effect, or mixer parameters."""
    try:
        tokens = shlex.split(arg)
        if _builtin_control(ctx, tokens):
            return
        listing = len(tokens) == 1 or (len(tokens) == 2 and tokens[1] == "--all")
        if tokens and tokens[0] == "cue":
            if not listing:
                raise ValueError("expected .out, .out_delay, .enabled, .level or .mix for cue")
            ctx.emit("Mixer:")
            _list_output(ctx, "cue")
            mixer.list_cue_controls(ctx)
            return
        master_listing = listing and tokens[0] == "master"
        if master_listing:
            ctx.emit("Mixer:")
            mixer.control(ctx, "master", mixer.MASTER_CONTROL)
            _list_output(ctx, "master")
            if not ctx.host.engine.master_effects:
                return
        elif listing:
            index = track_index(int(tokens[0]))
            if ctx.host.engine.tracks[index] is None:
                ctx.emit("Mixer:")
                _list_track_assignments(ctx, index)
                return
        idx, fx_idx, plugin, remaining = parameter_target(ctx.host, tokens)
        track = ctx.host.engine.tracks[idx] if idx is not None and fx_idx is None else None
        deck = track.deck if track is not None and track.source_type == "deck" else None
        groups = {
            "controls": "Controls:",
            "settings": "Plugin settings:",
            "midi": "MIDI parameters:",
            "unused": "Unused parameters:",
        }
        group = "controls"
        if len(remaining) > 1:
            raise ValueError("expected one parameter name or one listing flag, not both")
        if remaining and remaining[0] in (
                "--controls", "--settings", "--midi", "--unused", "--all"):
            group = remaining[0][2:]
            remaining = []
        if remaining:
            name = remaining[0]
            if name not in plugin.parameters:
                raise ValueError(f"unknown parameter '{name}'")
            sections = [(None, [(name, plugin.parameters[name])])]
        elif group == "all":
            sections = [(heading, plugin.parameter_items(key))
                        for key, heading in groups.items()]
        else:
            heading = groups[group] if master_listing else None
            if track is not None and len(tokens) == 1:
                heading = "Source controls:"
            sections = [(heading, plugin.parameter_items(group))]
        for heading, parameters in sections:
            if heading:
                ctx.emit(heading)
            found = False
            for name, parameter in parameters:
                found = True
                value = plugin.values.get(name, parameter.string_value or "???")
                units = f" {parameter.units}" if parameter.units else ""
                if deck is not None:
                    if name == "loop_bars" and isinstance(value, (int, float)):
                        value = deck_loop_bars_label(value)
                    elif name == "pitch":
                        speed = deck.get("playback_speed")
                        if speed is not None:
                            units += f" (manual; effective {(speed - 1) * 100:+.2f}%)"
                details = ""
                if parameter.valid_values:
                    details = f"  (choices {', '.join(parameter.valid_values)})"
                elif parameter.kind in ("float", "int") and len(parameter.range) >= 2:
                    low, high = parameter.range[:2]
                    if low is not None and high is not None:
                        details = f"  (range {low:.4g} .. {high:.4g})"
                ctx.emit(f"  {name} = {value}{units}{details}")
            if not found:
                ctx.emit("  No parameters")
        if track is not None and listing:
            mixer.list_controls(ctx, track)
            _list_track_assignments(ctx, idx)
    except ValueError as error:
        ctx.emit(f"Error: {error}")
        ctx.emit("Usage: get <track> [fx <index>] [name | <listing flag>] | "
                 "get master [index] [name | <listing flag>] | get cue [name | --all]")
        ctx.emit("Listing flags: --controls, --settings, --midi, --unused, --all")


def set(ctx, arg):
    """Set a source, effect, or mixer parameter."""
    try:
        tokens = shlex.split(arg)
        if _builtin_control(ctx, tokens, writing=True):
            return
        if tokens and tokens[0] == "cue":
            raise ValueError("expected .out, .out_delay, .enabled, .level or .mix for cue")
        idx, fx_idx, plugin, remaining = parameter_target(ctx.host, tokens, require_master_index=True)
        if len(remaining) != 2:
            raise ValueError("expected a parameter name and one value")
        pname, pval = remaining
        parameter = plugin.parameters.get(pname)
        if parameter is None:
            raise ValueError(f"unknown parameter '{pname}'")
        if plugin.parameter_group(pname) == "unused":
            raise ValueError(f"parameter '{pname}' is an unused plugin slot and cannot be set")
        is_deck = (idx is not None and fx_idx is None
                   and ctx.host.engine.tracks[idx].source_type == "deck")
        if is_deck and pname == "loop_bars" and pval in DECK_LOOP_BARS_BY_LABEL:
            pval = DECK_LOOP_BARS_BY_LABEL[pval]
        elif parameter.kind != "enum":
            try:
                pval = float(pval)
            except ValueError:
                if pval.lower() in ("true", "false"):
                    pval = pval.lower() == "true"
        actual = ctx.host.engine.set_parameter(idx, pname, pval, fx_index=fx_idx)
        if is_deck and pname == "index":
            ctx.emit(f"  index request accepted = {actual}; "
                     f"use show {idx + 1} for applied selection")
        elif is_deck and pname == "loop_bars":
            ctx.emit(f"  {pname} = {deck_loop_bars_label(actual)}")
        else:
            ctx.emit(f"  {pname} = {actual}")
    except ValueError as error:
        ctx.emit(f"Error: {error}")
        ctx.emit("Usage: set <track> [fx <index>] <name> <value> | set master .gain <value> | "
                 "set master <index> <name> <value> | set cue <name> <value> | "
                 "set <1-16> .in <endpoint> <left> <right> | set <1-16> .in off | "
                 "set <1-16|master|cue> .out <endpoint> <left> <right> | set <1-16|master|cue> .out off | "
                 "set <1-16|master|cue> .out_delay <ms>")
    except Exception as error:
        ctx.emit(f"Error: {error}")
