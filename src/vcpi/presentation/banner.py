"""Project information shown when the daemon starts or a client connects."""

from pathlib import Path
import re
import subprocess

from vcpi.resources import repo_root

_LOGO = r"""
                                 ███
                                ░░░
 █████ █████  ██████  ████████  ████
░░███ ░░███  ███░░███░░███░░███░░███
 ░███  ░███ ░███ ░░░  ░███ ░███ ░███
 ░░███ ███  ░███  ███ ░███ ░███ ░███
  ░░█████   ░░██████  ░███████  █████
   ░░░░░     ░░░░░░   ░███░░░  ░░░░░
                      ░███
                      █████
                     ░░░░░
""".strip("\n")


def _read_build_revision(root: Path) -> str:
    snapshot = not (root / ".git").exists()
    try:
        if snapshot:
            revision = (root / ".vcpi-revision").read_text(encoding="ascii").strip()
        else:
            revision = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                stderr=subprocess.DEVNULL, text=True, timeout=1,
            ).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return "unknown"
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
        return "unknown"
    return f"{revision} (image snapshot; may include local changes)" if snapshot else revision


def _build_startup_banner(root: Path) -> str:
    return (
        f"{_LOGO}\n\n"
        "vcpi - Native VST3 host with Ableton Link tempo sync\n"
        f"Revision: {_read_build_revision(root)}\n"
        "License: AGPL-3.0 (see LICENSE); no warranty.\n"
        "Redistribution is permitted under the license.\n"
        "Source: https://github.com/deflax/vcpi"
    )


# Capture the checkout the daemon loaded, not a later HEAD or the client's checkout.
STARTUP_BANNER = _build_startup_banner(repo_root())
