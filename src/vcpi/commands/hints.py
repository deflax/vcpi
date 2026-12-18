"""Short syntax hints for the argument at the cursor, without daemon requests."""

from vcpi.models import NUM_TRACKS

from . import mixer
from ._words import COMMAND_HEAD, shell_words
from .parameters import (
    INPUT_CONTROL, OUTPUT_CONTROL, OUTPUT_DELAY_CONTROL, TRACK_FOCUS_CONTROL,
    TRACK_MIDI_IN_CONTROL,
)
from .tracks import DECK_ACTIONS


_TRACK = f"track 1–{NUM_TRACKS}"
_FX_INDEX = "Enter a 1-based effect index"
_PARAMETER = "Choose a parameter · Tab lists choices"
_TRACKS = {str(n) for n in range(1, NUM_TRACKS + 1)}


def _parameter_hint(command: str, args: list[str]) -> str:
    if not args:
        return f"Choose a target: {_TRACK}, master, or cue"
    target, *parts = args
    if target not in _TRACKS and target not in ("master", "cue"):
        return ""
    if not parts:
        if target == "master":
            return "Choose a master control or effect index · Tab lists choices"
        return _PARAMETER
    name = parts[0]
    if target in _TRACKS and name == "fx":
        if len(parts) == 1:
            return _FX_INDEX
        if not parts[1].isdigit():
            return ""
        parts = parts[2:]
    elif target == "master" and name.isdigit():
        parts = parts[1:]
    elif name.startswith("."):
        return _control_hint(target, parts) if command == "set" else ""
    elif target == "cue" or (target == "master" and command == "set"):
        return ""
    if not parts:
        return _PARAMETER
    if command == "set" and len(parts) == 1:
        return "Enter a value · Tab lists choices when available"
    return ""


def _control_hint(target: str, parts: list[str]) -> str:
    name = parts[0]
    is_track = target in _TRACKS
    if name == OUTPUT_CONTROL or (name == INPUT_CONTROL and is_track):
        if len(parts) == 1:
            return "Enter an audio endpoint or off · Tab lists choices"
        if parts[1] and parts[1] != "off":
            if len(parts) == 2:
                return "Enter the left channel (1-based on this endpoint)"
            if len(parts) == 3 and parts[2].isdigit():
                return "Enter a different right channel (1-based on this endpoint)"
        return ""
    if len(parts) != 1:
        return ""
    if name == OUTPUT_DELAY_CONTROL:
        return "Enter an output delay in milliseconds (0–1000)"
    if is_track and name == TRACK_FOCUS_CONTROL:
        return "Enter on to select this track for controllers and cue"
    if is_track and name == TRACK_MIDI_IN_CONTROL:
        return "Enter MIDI channels 1–16, separated by commas, or off"
    if target == "master" and name != mixer.MASTER_CONTROL:
        return ""
    control = (mixer.CUE_CONTROLS if target == "cue" else mixer.CONTROLS).get(name)
    if control is None:
        return ""
    _, bounds, units = control
    if bounds is None:
        return f"Set {name[1:]}: {' or '.join(mixer.SWITCH_VALUES)}"
    low, high = bounds
    return f"Enter {name[1:]} ({low:g} to {high:g}{units})"


_DECK_HINTS = {
    "seek": "Enter an absolute position in seconds",
    "phrase": "Choose next or previous",
    "cue": "Enter set to store the cue; omit it to recall",
    "phase": "Enter reset to clear the deck’s phase offset",
    "sort": "Enter bpm to sort the playlist by tempo",
}
_SOURCE_HINTS = {
    "deck": "Enter an audio file, directory, or deck action · Tab lists actions",
    "loop": "Create a loop track; assign .in and focus it before Rec",
    "vcv": "Enter a VCV patch name or path · Tab lists patches",
    "pd": "Enter a Pure Data patch name or path · Tab lists patches",
    "fx": "Enter an effect name or path, or clear · Tab lists choices",
}


def _track_hint(args: list[str]) -> str:
    if not args:
        return f"Choose a target: {_TRACK} or master"
    target, *parts = args
    if target not in _TRACKS and target != "master":
        return ""
    if not parts:
        if target == "master":
            return "Enter fx to manage master effects"
        return "Choose a source or action · Tab lists choices"
    mode, *source = parts
    mode = mode.lower()
    if target == "master" and mode != "fx":
        return ""
    if not source:
        return _SOURCE_HINTS.get(mode, "")
    if mode in ("deck", "loop") and source[0] in DECK_ACTIONS:
        return _DECK_HINTS.get(source[0], "") if len(source) == 1 else ""
    if mode == "fx" and source[0].lower() == "clear":
        return _FX_INDEX if len(source) == 1 else ""
    if mode == "loop" and source == ["--name"]:
        return "Enter a display label; quote spaces"
    if mode in _SOURCE_HINTS and len(source) > 1:
        if source[-1] == "--name" and "--name" not in source[:-1]:
            return "Enter a display label; quote spaces"
        if mode == "deck" and source[-1] == "--bpm-hint" and "--bpm-hint" not in source[:-1]:
            return "Enter the expected tempo (60–200 BPM)"
    return ""


_HINTS: dict[tuple[str, ...], str] = {
    ("audio",): "Choose input or output to list audio endpoints",
    ("midi",): "Choose a direction or controller role · Tab lists choices",
    ("clock",): "Enter a tempo in BPM or a clock action · Tab lists actions",
    ("clock", "source"): "Choose the timing source · Tab lists choices",
    ("ableton",): "Choose link to enable Ableton Link or cut to disable it",
    ("ableton", "link"): "Optional: enter a tempo in BPM",
    ("show",): "Choose what to inspect · Tab lists views",
    ("show", "midi"): "Optional: choose a controller · Tab lists choices",
    ("focus",): f"Choose a {_TRACK} for controllers and cue",
    ("rec",): "Arm the focused loop track, or enter status",
    ("save",): "Enter a session name or path; quote spaces",
    ("load",): "Enter a session name or path · Tab lists saved sessions",
    ("note",): f"Choose a target: {_TRACK}",
    ("seq",): "Choose a sequence bank or action · Tab lists choices",
    ("help",): "Enter a command or topic · Tab lists choices",
    ("debug",): "Set debug logging: on or off",
    ("screen",): "Choose a dashboard page or mode · Tab lists choices",
    ("ps",): "Optional: --all, or sort by --cpu or --mem",
}


def command_hint(before: str) -> str:
    """Describe the current argument using only the text before the cursor."""
    head = COMMAND_HEAD.match(before)
    if head is None or not head.group(2):
        return ""
    command = head.group(1)
    words = shell_words(before[head.end():])
    if words is None:
        return ""
    args = [word.value for word in words[:-1]]
    if command in ("get", "set"):
        return _parameter_hint(command, args)
    if command == "track":
        return _track_hint(args)
    if command == "note" and len(args) == 1 and args[0] in _TRACKS:
        return "Enter a MIDI note number (0–127)"
    return _HINTS.get((command, *args), "")
