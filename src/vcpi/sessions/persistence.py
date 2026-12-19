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

from contextlib import contextmanager
import hashlib
import json
import logging
import os
import stat
import tempfile
from pathlib import Path
from types import EllipsisType
from typing import Optional, TYPE_CHECKING

from vcpi.paths import config_dir

from .plan import RestorePlan, parse_session
from .restore import RestoreResult, apply_session
from .snapshot import snapshot as _snapshot

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

DEFAULT_SESSION_PATH = config_dir() / "session.json"

logger = logging.getLogger(__name__)

SessionRevision = str
_UNCHECKED = ...


@contextmanager
def _named_file(path: Path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Choose a regular session file, not a directory or link.")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("Choose a regular session file, not a directory or link.")
        yield source


def session_revision(path: Path) -> SessionRevision | None:
    """Fingerprint a named file without following a symlink."""
    try:
        with _named_file(path) as source:
            digest = hashlib.sha256()
            buffer = memoryview(bytearray(1024 * 1024))
            while size := source.readinto(buffer):
                digest.update(buffer[:size])
            return digest.hexdigest()
    except FileNotFoundError:
        return None


def _check_revision(path: Path, expected: SessionRevision | None) -> None:
    if expected is None:
        if os.path.lexists(path):
            raise ValueError("The session name is now in use. Choose Overwrite to replace it.")
    elif session_revision(path) != expected:
        raise ValueError("The session file changed. Reload Sessions and review it again.")


def _read_plan(path: Path, skip_settings=(), *, expected_revision=_UNCHECKED) -> RestorePlan:
    if expected_revision is _UNCHECKED:
        with path.open(encoding="utf-8") as source:
            return parse_session(json.load(source), skip_settings)
    with _named_file(path) as source:
        data = source.read()
    if hashlib.sha256(data).hexdigest() != expected_revision:
        raise ValueError("The session file changed. Reload Sessions and review it again.")
    return parse_session(json.loads(data.decode("utf-8")), skip_settings)


def inspect_session(path: Path) -> tuple[SessionRevision, RestorePlan | str]:
    """Return a content revision and either a parsed preview or its validation error."""
    with _named_file(path) as source:
        data = source.read()
    revision = hashlib.sha256(data).hexdigest()
    try:
        return revision, parse_session(json.loads(data.decode("utf-8")))
    except (ValueError, RecursionError) as exc:
        return revision, str(exc)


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


def save(host: VcpiCore, path: Optional[Path] = None, *,
         expected_revision: SessionRevision | EllipsisType | None = _UNCHECKED):
    """Capture and durably publish a session; None requires a new file."""
    path = Path(path) if path else DEFAULT_SESSION_PATH
    destination = path.resolve() if expected_revision is _UNCHECKED else path.parent.resolve() / path.name
    if expected_revision is not _UNCHECKED:
        _check_revision(destination, expected_revision)
    native_states = host.engine.sync_state()
    try:
        data = _snapshot(host, native_states)
    finally:
        # A failed snapshot can leave unconsumed chunks in its traceback.
        if native_states is not None:
            native_states.clear()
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
        if expected_revision is None:
            try:
                # Publish without replacing a file that appeared during native capture.
                os.link(temporary, destination)
            except FileExistsError as exc:
                raise ValueError("The session name is now in use. Choose Overwrite to replace it.") from exc
            temporary.unlink()
        else:
            if expected_revision is not _UNCHECKED:
                _check_revision(destination, expected_revision)
            temporary.replace(destination)
        temporary = None
        _sync_directory(destination.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    logger.debug("[Session] Saved to %s", path)


def restore(host: VcpiCore, path: Optional[Path] = None, *,
            start_audio: bool = True, skip_settings=(),
            expected_revision: SessionRevision | EllipsisType = _UNCHECKED) -> RestoreResult | None:
    """Read, validate, and apply a session; a missing file is not a restore."""
    path = Path(path) if path else DEFAULT_SESSION_PATH
    try:
        plan = _read_plan(path, skip_settings, expected_revision=expected_revision)
    except FileNotFoundError:
        logger.info("[Session] No session file at %s", path)
        return None

    result = apply_session(host, plan, start_audio=start_audio)
    if issues := (*result.errors, *result.warnings):
        logger.warning("[Session] Restored with %d issue(s):", len(issues))
        for issue in issues:
            logger.warning("  - %s", issue)
    else:
        logger.info("[Session] Restored from %s", path)
    return result
