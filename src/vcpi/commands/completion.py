"""Finite CLI choices from daemon-owned snapshots and asset discovery.

Completion never executes a command or asks an audio/plugin owner for live state.
The replacement span is measured from the cursor, not from a shell word boundary.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re
import shlex
from typing import TYPE_CHECKING

from vcpi import midi
from vcpi.audio.routes import resolve_endpoint
from vcpi.models import NUM_TRACKS, SCREEN_MODES
from vcpi.sequencer import NUM_SEQ_BANKS
from vcpi.presentation.show_request import SHOW_CONTROLLERS, SHOW_TARGETS
from vcpi.deck_bank import selectable_indexes


from . import assets, mixer
from .devices import MIDI_CONTROLLER_PORTS, MIDI_CONTROLLERS, MIDI_ROLES, quote_endpoint
from .help import HELP_TOPICS, command_entries
from .parameters import (
    INPUT_CONTROL, OUTPUT_CONTROL, OUTPUT_DELAY_CONTROL, TRACK_FOCUS_CONTROL,
    TRACK_MIDI_IN_CONTROL, parameter_target,
)
from .tracks import DECK_ACTIONS, TRACK_TYPES

if TYPE_CHECKING:
    from vcpi.commands.cli import HostCLI


_TRACKS = tuple(str(i) for i in range(1, NUM_TRACKS + 1))
_CHANNELS = tuple(str(i) for i in range(1, 17))
_BANKS = tuple(str(i) for i in range(1, NUM_SEQ_BANKS + 1))


@dataclass(frozen=True)
class _Word:
    value: str
    start: int


def _words(text: str) -> list[_Word] | None:
    """Keep raw replacement offsets while tolerating an unfinished last quote."""
    words = []
    start = None
    quote = None
    escaped = False
    for i, char in enumerate(text):
        if start is None:
            if char.isspace():
                continue
            start = i
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char.isspace():
            try:
                words.append(_Word(shlex.split(text[start:i])[0], start))
            except (ValueError, IndexError):
                return None
            start = None
    if start is not None:
        if escaped:
            return None
        try:
            words.append(_Word(shlex.split(text[start:] + (quote or ""))[0], start))
        except (ValueError, IndexError):
            return None
        # Whitespace inside an open quote belongs to that word.
        return words
    if not words or text[-1:].isspace():
        words.append(_Word("", len(text)))
    return words


def _cached_track(host, target):
    tracks = host.engine.tracks
    index = int(target) - 1
    return tracks[index] if index < len(tracks) else None


def _effects(host, target: str) -> list:
    if target == "master":
        return host.engine.master_effects
    if target not in _TRACKS:
        return []
    track = _cached_track(host, target)
    return track.effects if track is not None else []


def _indexes(items) -> list[str]:
    return [str(i) for i in range(1, len(items) + 1)]


def _port_choices(direction: str) -> list[str]:
    try:
        ports = (midi.list_midi_input_ports() if direction == "input"
                 else midi.list_midi_output_ports())
    except Exception:
        # Hardware backends can be unavailable even when rtmidi is installed.
        # Keep unrelated grammar choices usable without opening any ports.
        return []
    return [name for name, count in Counter(ports).items() if count == 1]


def _filter_prefix(values, prefix):
    wanted = prefix.lower()
    return sorted(value for value in values if value.lower().startswith(wanted))


@dataclass
class _CompletionContext:
    host: object
    before: str
    command: str
    args: list[str]
    words: list[_Word]
    rest: str
    rest_start: int
    prefix: str
    start: int

    def choices(self, values, *, quoted=True, wanted=None, replace=None):
        if wanted is None:
            wanted = self.prefix
        if replace is None:
            replace = self.start
        values = [str(value) for value in values
                  if not any(ord(c) < 32 or ord(c) == 127 for c in str(value))]
        matches = _filter_prefix(sorted(set(values)), wanted)
        return {"start_position": replace - len(self.before),
                "matches": [shlex.quote(value) if quoted else value for value in matches]}


def _complete_general(ctx):
    command, args = ctx.command, ctx.args
    choices = ctx.choices
    empty = {"start_position": 0, "matches": []}
    if command in ("save", "load"):
        return choices(assets.session_names()) if not args else empty
    if command == "help":
        topics = [topic.split() for topic in HELP_TOPICS]
        return choices(parts[len(args)] for parts in topics
                       if len(parts) > len(args) and parts[:len(args)] == args)
    if command == "debug":
        return choices(("on", "off")) if not args else empty
    if command == "focus":
        return choices(_TRACKS) if not args else empty
    if command == "screen":
        return choices(SCREEN_MODES) if not args else empty
    if command == "ps":
        valid = ("--all", "--cpu", "--mem")
        if (any(arg not in valid for arg in args) or len(args) != len(set(args))
                or ("--cpu" in args and "--mem" in args)):
            return empty
        return choices(flag for flag in valid if flag not in args
                       and not (flag in ("--cpu", "--mem") and any(sort in args for sort in ("--cpu", "--mem"))))
    return empty


def _complete_note(ctx):
    args = ctx.args
    empty = {"start_position": 0, "matches": []}
    if not args:
        return ctx.choices(_TRACKS)
    if len(args) >= 2 and args[0] in _TRACKS:
        flags = ("--velocity", "--duration-ms")
        options = args[2:]
        if len(options) % 2 or any(flag not in flags for flag in options[::2]):
            return empty
        if len(options[::2]) != len(set(options[::2])):
            return empty
        return ctx.choices(flag for flag in flags if flag not in options[::2])
    return empty


def _complete_inspection(ctx):
    command, args = ctx.command, ctx.args
    choices = ctx.choices
    empty = {"start_position": 0, "matches": []}
    if command == "show":
        if not args:
            return choices(SHOW_TARGETS)
        if args == ["midi"]:
            return choices(SHOW_CONTROLLERS)
        if args[0] in (*_TRACKS, "master"):
            if len(args) == 1:
                options = ["fx"] if _effects(ctx.host, args[0]) else []
                if args[0] != "master":
                    track = _cached_track(ctx.host, args[0])
                    if track is not None and track.source_type == "deck":
                        options.append("playlist")
                return choices(options)
            if len(args) == 2 and args[1] == "fx":
                return choices(_indexes(_effects(ctx.host, args[0])))
        return empty
    if command == "audio" and not args:
        return choices(("input", "output"))
    return empty


def _complete_audio_route(ctx, direction):
    args = ctx.args
    empty = {"start_position": 0, "matches": []}
    if len(args) > 4:
        return empty
    devices = ctx.host.outputs.devices(direction)  # cached only; never refresh on Tab
    channel_limit = f"max_{direction}_channels"
    if len(args) == 2:
        endpoints = (device["selector"] for device in devices
                     if device["selector"] is not None and device[channel_limit] >= 2)
        return ctx.choices(("off", *endpoints))
    try:
        count = resolve_endpoint(devices, args[2])[channel_limit]
    except ValueError:
        return empty
    if count < 2:
        return empty
    if len(args) == 3:
        return ctx.choices(range(1, count + 1))
    if args[3].isdecimal() and 1 <= (left := int(args[3])) <= count:
        return ctx.choices(ch for ch in range(1, count + 1) if ch != left)
    return empty


def _complete_midi(ctx):
    args = ctx.args
    choices = ctx.choices
    empty = {"start_position": 0, "matches": []}
    if not args:
        return choices(("input", "output", *MIDI_ROLES))
    role = args[0]
    if role not in MIDI_ROLES:
        return empty
    direction = "input"
    if role in MIDI_CONTROLLERS:
        if len(args) == 1:
            return choices(MIDI_CONTROLLER_PORTS)
        if len(args) != 2 or args[1] not in MIDI_CONTROLLER_PORTS:
            return empty
        direction = MIDI_CONTROLLER_PORTS[args[1]]
    elif len(args) != 1:
        if args == ["generic", "stop"] and ctx.rest.split(None, 2)[1] == "stop":
            return choices(ctx.host.midi.input_names)
        return empty
    ports = _port_choices(direction)
    result = choices(("stop", *ports))
    if "stop" in ports and "stop" in result["matches"]:
        result["matches"].append(quote_endpoint("stop"))
    return result


def _complete_sequencing(ctx):
    command, args = ctx.command, ctx.args
    choices = ctx.choices
    empty = {"start_position": 0, "matches": []}
    if command == "clock":
        if not args:
            return choices(("source", "start", "stop", "continue", "align"))
        return choices(("auto", "internal", "link", "beatstep")) if args == ["source"] else empty
    if command == "ableton":
        return choices(("link", "cut")) if not args else empty
    if command == "seq":
        if not args:
            return choices((*_BANKS, "link", "cut", "clear"))
        if len(args) == 1 and args[0] in ("link", "clear", "cut"):
            return choices(_TRACKS if args[0] == "cut" else _BANKS)
        if len(args) == 2 and args[0] == "link" and args[1] in _BANKS:
            return choices(_TRACKS)
        return empty
    return empty


def _complete_track(ctx):
    command, args = ctx.command, ctx.args
    words, rest, rest_start = ctx.words, ctx.rest, ctx.rest_start
    before = ctx.before
    choices = ctx.choices
    empty = {"start_position": 0, "matches": []}
    if command == "track":
        if not args:
            return choices((*_TRACKS, "master"))
        target = args[0]
        if target not in (*_TRACKS, "master"):
            return empty
        if len(args) == 1:
            return choices(("fx",) if target == "master" else TRACK_TYPES)
        mode = args[1].lower()
        if mode == "fx" and len(args) == 3 and args[2].lower() == "clear":
            return choices(_indexes(_effects(ctx.host, target)))
        if mode == "fx" and len(args) > 2 and args[2].lower() == "clear":
            return empty
        if mode in ("fx", "pd") and (target != "master" or mode == "fx"):
            # Plugin and PD patch parsers join shell tokens, so replace the
            # complete name fragment, including already typed words.
            plugin_start = words[2].start if len(words) > 2 else len(rest)
            fragment = rest[plugin_start:]
            plugin_words = _words(fragment)
            if plugin_words is None:
                return empty
            tokens = [word.value for word in plugin_words]
            if "--name" in tokens:
                return empty
            if len(tokens) > 1 and tokens[-1].startswith("--"):
                if any(tokens[:-1]):
                    return choices(("--name",), quoted=True, wanted=tokens[-1],
                                   replace=rest_start + plugin_start + plugin_words[-1].start)
                return empty
            names = assets.pd_patch_names(ctx.host) if mode == "pd" else assets.vst_names()
            plugin_prefix = " ".join(tokens).rstrip()
            if fragment[-1:].isspace() and plugin_prefix in names:
                return choices(("--name",), quoted=True, wanted="", replace=len(before))
            values = [*names, "clear"] if mode == "fx" else names
            return choices(values, quoted=True, wanted=plugin_prefix,
                           replace=rest_start + plugin_start)
        if target == "master":
            return empty
        if mode == "deck":
            if len(args) == 2:
                return choices(DECK_ACTIONS)
            if args[2:] == ["cue"]:
                return choices(("set",))
            if args[2:] == ["phase"]:
                return choices(("reset",))
            if args[2:] == ["phrase"]:
                return choices(("next", "previous"))
            if args[2:] == ["sort"]:
                return choices(("bpm",))
            if len(args) >= 3 and args[2] not in DECK_ACTIONS:
                flags = ("--name", "--bpm-hint", "--no-sync-filter")
                path_end = next((i for i in range(2, len(args)) if args[i].startswith("--")),
                                len(args))
                if path_end == 2:
                    return empty
                options, used, offset = args[path_end:], set(), 0
                while offset < len(options):
                    flag = options[offset]
                    if flag not in flags or flag in used:
                        return empty
                    used.add(flag)
                    if flag == "--no-sync-filter":
                        offset += 1
                    else:
                        if offset + 1 >= len(options) or options[offset + 1].startswith("--"):
                            return empty
                        offset += 2
                return choices(flag for flag in flags if flag not in used)
            return empty
        if mode == "vcv":
            if len(args) == 2:
                return choices(assets.vcv_patch_names(ctx.host))
            if len(args) == 3:
                return choices(("--name",))
        return empty
    return empty


def _complete_midi_channels(ctx, track_index):
    routes = ctx.host.engine.channel_map
    head, sep, _ = ctx.prefix.rpartition(",")
    used = head.split(",") if sep else ()
    available = [channel for index, channel in enumerate(_CHANNELS)
                 if routes.get(index, track_index) == track_index]
    if any(channel not in available for channel in used):
        return ctx.choices(())
    channels = [f"{head}{sep}{channel}" for channel in available if channel not in used]
    if not sep:
        channels.append("off")
    return ctx.choices(channels)


def _complete_parameters(ctx):
    command, args = ctx.command, ctx.args
    choices = ctx.choices
    empty = {"start_position": 0, "matches": []}
    if command in ("get", "set"):
        if not args:
            return choices((*_TRACKS, "master", "cue"))
        target = args[0]
        if target not in (*_TRACKS, "master", "cue"):
            return empty
        if command == "set" and len(args) > 1:
            if args[1] == OUTPUT_CONTROL:
                return _complete_audio_route(ctx, "output")
            if args[1] == INPUT_CONTROL and target in _TRACKS:
                return _complete_audio_route(ctx, "input")
        if target == "cue":
            if len(args) == 1:
                names = [OUTPUT_CONTROL, OUTPUT_DELAY_CONTROL, *mixer.CUE_CONTROLS]
                if command == "get":
                    names.append("--all")
                return choices(names)
            if command == "set" and args == ["cue", ".enabled"]:
                return choices(mixer.SWITCH_VALUES)
            return empty
        master = target == "master"
        track = None if master else _cached_track(ctx.host, target)
        mixer_names = ((mixer.MASTER_CONTROL,) if master
                       else mixer.CONTROLS if track is not None else ())
        if len(args) > 1 and args[1].startswith("."):
            if command == "set" and len(args) == 2:
                if not master and args[1] == TRACK_FOCUS_CONTROL:
                    return choices(("on",))
                if not master and args[1] == TRACK_MIDI_IN_CONTROL:
                    return _complete_midi_channels(ctx, int(target) - 1)
                if args[1] in mixer_names and mixer.CONTROLS[args[1]][1] is None:
                    return choices(mixer.SWITCH_VALUES)
            return empty
        effects = ctx.host.engine.master_effects if master else track.effects if track is not None else ()
        indexes = _indexes(effects)
        if master and len(args) == 1:
            target_choices = [*indexes, *mixer_names, OUTPUT_CONTROL, OUTPUT_DELAY_CONTROL]
            if command == "set":
                return choices(target_choices)
            if not effects:
                return choices((*target_choices, "--all"))
        elif not master and len(args) == 1:
            target_choices = [*mixer_names, TRACK_FOCUS_CONTROL, TRACK_MIDI_IN_CONTROL,
                              INPUT_CONTROL, OUTPUT_CONTROL, OUTPUT_DELAY_CONTROL]
            if track is None:
                if command == "get":
                    target_choices.append("--all")
                return choices(target_choices)
            if effects:
                target_choices.append("fx")
        elif not master and args[1] == "fx" and len(args) == 2:
            return choices(indexes)
        else:
            target_choices = []
        try:
            index, fx_index, plugin, remaining = parameter_target(
                ctx.host, args, require_master_index=command == "set")
        except (ValueError, IndexError):
            return choices(target_choices)
        if not remaining:
            names = [name for name, _ in plugin.parameter_items()]
            if command == "set":
                names.extend(name for name, _ in plugin.parameter_items("settings"))
            if len(args) == 1:
                if target == "master":
                    # These strings select an effect index before a parameter.
                    names = [name for name in names if not name.lstrip("+-").isdigit()]
                else:
                    # Quoting cannot escape the instrument-target fx keyword.
                    names = [name for name in names if name != "fx"]
            if command == "get":
                flags = ("--controls", "--settings", "--midi", "--unused", "--all")
                names = [name for name in names if name not in flags]
                names.extend(flags)
            return choices([*target_choices, *names])
        if command == "set" and len(remaining) == 1:
            parameter = plugin.parameters.get(remaining[0])
            if parameter is not None and plugin.parameter_group(remaining[0]) == "unused":
                return empty
            if parameter is not None:
                if remaining[0] == "index" and index is not None and fx_index is None:
                    if track.source_type == "deck":
                        return choices(str(index) for index in selectable_indexes(track.deck))
                if parameter.kind == "bool":
                    return choices(("true", "false"))
                if parameter.valid_values:
                    return choices(parameter.valid_values)
        return empty
    return empty


_GROUP_HANDLERS = {
    **dict.fromkeys(("save", "load", "help", "debug", "ps", "focus", "screen"), _complete_general),
    "note": _complete_note,
    **dict.fromkeys(("show", "audio"), _complete_inspection),
    "midi": _complete_midi,
    **dict.fromkeys(("seq", "ableton", "clock"), _complete_sequencing),
    "track": _complete_track,
    **dict.fromkeys(("get", "set"), _complete_parameters),
}


def complete_line(cli: HostCLI, before: str) -> dict:
    """Return ready-to-insert choices and their cursor-relative replacement span."""
    empty = {"start_position": 0, "matches": []}
    if not isinstance(before, str) or any(
            (ord(c) < 32 and c != "\t") or ord(c) == 127 for c in before):
        return empty
    head = re.match(r"\s*(\S+)(\s*)", before)
    commands = [name for name, _ in command_entries(cli)]
    if head is None:
        return {"start_position": 0, "matches": commands}
    command = head.group(1)
    if not head.group(2):
        return {"start_position": -len(command),
                "matches": _filter_prefix(commands, command)}
    if command not in commands:
        return empty

    rest_start = head.end()
    rest = before[rest_start:]
    words = _words(rest)
    if words is None:
        return empty
    args = [word.value for word in words[:-1]]
    current = words[-1]
    prefix = current.value
    start = rest_start + current.start
    # Match the case handling of each existing execution parser.
    if args and command == "seq":
        args[0] = args[0].lower()

    handler = _GROUP_HANDLERS.get(command)
    if handler is None:
        return empty
    context = _CompletionContext(cli.host, before, command, args, words, rest,
                                 rest_start, prefix, start)
    return handler(context)
