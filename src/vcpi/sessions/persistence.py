"""Session persistence -- save and restore host state to a JSON file.

Saved state includes:
  - Per-track: source kind (deck/loop/vcv/pd), backend path, name, gain,
    enabled, muted, solo, insert effect paths/names, and opaque native VST3 state
  - Master effects: paths, names, and opaque native VST3 state
  - Decks: inline playlist with optional per-entry BPM hints, stable active ID,
    position/play, sync-ready filtering and durable per-song cue, pitch, sync
    and phase correction, plus per-song loop state, start and length;
    no derived analysis, transient nudge or VST chunk
  - Loops: empty or a recorded take with its exact BPM and deck transport
  - Shared track focus (one-based)
  - Master gain
  - Preferred direct outputs by track, including unoccupied tracks
  - Headphone cue device, arm state, level and cue/master mix
  - MIDI channel -> track routing
  - Shared timeline BPM and source selection, Link enabled state
  - Audio/MIDI device connection targets

The session file is human-readable JSON so it can be hand-edited if needed.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from vcpi.paths import config_dir

from .plan import parse_session
from .restore import RestoreResult, apply_session
from .snapshot import snapshot as _snapshot

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

DEFAULT_SESSION_PATH = config_dir() / "session.json"

logger = logging.getLogger(__name__)


def _sync_directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_directory(path: Path):
    if not path.is_dir():
        _make_directory(path.parent)
        path.mkdir(exist_ok=True)
        _sync_directory(path.parent)


def save(host: VcpiCore, path: Optional[Path] = None):
    """Capture the current session and durably replace its JSON file."""
    path = Path(path) if path else DEFAULT_SESSION_PATH
    native_states = host.engine.sync_state()
    try:
        data = _snapshot(host, native_states)
    finally:
        # A failed snapshot can leave unconsumed chunks in its traceback.
        if native_states is not None:
            native_states.clear()
    destination = path.resolve()
    _make_directory(destination.parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=".vcpi-session-", delete=False,
        ) as output:
            temporary = Path(output.name)
            json.dump(data, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(destination)
        temporary = None
        _sync_directory(destination.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    logger.debug("[Session] Saved to %s", path)


def restore(host: VcpiCore, path: Optional[Path] = None, *,
            start_audio: bool = True, skip_settings=()) -> RestoreResult | None:
    """Read, validate, and apply a session; a missing file is not a restore."""
    path = Path(path) if path else DEFAULT_SESSION_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.info("[Session] No session file at %s", path)
        return None

    result = apply_session(host, parse_session(data, skip_settings), start_audio=start_audio)
    if issues := (*result.errors, *result.warnings):
        logger.warning("[Session] Restored with %d issue(s):", len(issues))
        for issue in issues:
            logger.warning("  - %s", issue)
    else:
        logger.info("[Session] Restored from %s", path)
    return result
