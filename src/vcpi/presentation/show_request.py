"""Shared target parsing and section selection for cached inspection."""

import shlex

from vcpi.models import NUM_TRACKS


SHOW_TARGETS = ("all", "midi", "audio",
                *(str(index) for index in range(1, NUM_TRACKS + 1)), "master")
SHOW_CONTROLLERS = ("midimix", "beatstep", "xonek2")
SHOW_USAGE = ("Usage: show [all|midi|audio|1-16|master] | "
              "show midi [midimix|beatstep|xonek2] | "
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
    if len(tokens) == 2 and target == "midi" and tokens[1] in SHOW_CONTROLLERS:
        return f"midi{tokens[1]}"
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


def select_flow_sections(snapshot: dict, target: str | None) -> list[dict]:
    """Select a view and its groups, or all sections except opt-in details."""
    if target is None:
        return [section for section in snapshot["sections"] if not section.get("detail_only")]
    sections = [section for section in snapshot["sections"]
                if section["id"] == target or section.get("parent") == target]
    if not sections:
        raise ValueError(f"No loaded show target: {target}")
    if target == "midi" or (target.startswith("track") and target[5:].isdecimal()):
        sections.sort(key=lambda section: section["id"] == target)
    return sections
