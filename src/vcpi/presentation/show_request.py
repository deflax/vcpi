"""Shared parsing for cached inspection in plain and terminal clients."""

import shlex

from vcpi.models import NUM_TRACKS


SHOW_TARGETS = ("all", "midi", "controls", "audio",
                *(str(index) for index in range(1, NUM_TRACKS + 1)), "master")
SHOW_CONTROLLERS = ("midimix", "beatstep")
SHOW_USAGE = ("Usage: show [all|midi|controls|audio|1-16|master] | "
              "show controls [midimix|beatstep] | "
              "show <1-16> playlist | "
              "show <1-16|master> fx <fx_index>")


def parse_show(argument: str) -> str:
    """Return the requested view for either renderer."""
    tokens = shlex.split(argument)
    if not tokens:
        return "overview"
    target = tokens[0]
    if len(tokens) == 1 and target in SHOW_TARGETS:
        return f"track{target}" if target.isdecimal() else target
    if len(tokens) == 2 and target == "controls" and tokens[1] in SHOW_CONTROLLERS:
        return f"controls{tokens[1]}"
    if len(tokens) == 2 and target.isdecimal() and target in SHOW_TARGETS and tokens[1] == "playlist":
        return f"track{target}playlist"
    if (len(tokens) == 3 and target in (*map(str, range(1, NUM_TRACKS + 1)), "master")
            and tokens[1] == "fx"):
        try:
            index = int(tokens[2])
        except ValueError:
            raise ValueError("fx_index must be a positive integer") from None
        if index < 1:
            raise ValueError("fx_index must be a positive integer")
        prefix = "master" if target == "master" else f"track{target}"
        return f"{prefix}fx{index}"
    raise ValueError(SHOW_USAGE)
