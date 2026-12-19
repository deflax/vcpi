"""Project information shown when the daemon starts or a client connects."""

from pathlib import Path
import re
import subprocess

from vcpi._branding import DISPLAY_NAME
from vcpi.presentation.logo import LOGO
from vcpi.resources import repo_root


def _read_build_revision(root: Path, *, snapshot: bool) -> str | None:
    try:
        if snapshot:
            revision = (root / ".vcpi-revision").read_text(encoding="ascii").strip()
        else:
            revision = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                stderr=subprocess.DEVNULL, text=True, timeout=1,
            ).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
        return None
    return revision


def _build_startup_info(root: Path) -> tuple[str, str | None]:
    snapshot = not (root / ".git").exists()
    revision = _read_build_revision(root, snapshot=snapshot)
    label = revision or "unknown"
    if revision and snapshot:
        label += " (image snapshot; may include local changes)"
    banner = (
        f"{LOGO}\n\n"
        f"{DISPLAY_NAME} - Native VST3 host with Ableton Link tempo sync\n"
        f"Revision: {label}\n"
        "License: AGPL-3.0 (see LICENSE); no warranty.\n"
        "Redistribution is permitted under the license.\n"
        "Source: https://github.com/deflax/vcpi"
    )
    return banner, revision[:7] if revision else None


# Capture the checkout the daemon loaded, not a later HEAD or the client's checkout.
STARTUP_BANNER, SHORT_REVISION = _build_startup_info(repo_root())
