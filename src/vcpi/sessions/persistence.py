"""Session persistence -- save and restore host state to a JSON file.

Saved state includes:
  - Per-track: source kind (deck/vcv/pd), backend path, name, gain,
    enabled, muted, solo, insert effect paths/names, and opaque native VST3 state
  - Master effects: paths, names, and opaque native VST3 state
  - Decks: inline playlist with optional per-entry BPM hints, stable active ID,
    position/play, sync-ready filtering and durable per-song cue, pitch, sync
    and phase correction, plus per-song loop state, start and length;
    no derived analysis, transient nudge or VST chunk
  - Shared track focus (one-based)
  - Master gain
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

from vcpi.audio.cue import DEFAULT_CUE_STATUS
from vcpi.audio.routes import AudioRoute
from vcpi.link import validate_bpm
from vcpi.models import NUM_TRACKS
from vcpi.paths import config_dir

from . import restore as _restore_phases
from .snapshot import SESSION_VERSION, snapshot as _snapshot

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
    host.engine.sync_state()
    data = _snapshot(host)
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


def _saved_route(value, field):
    try:
        return AudioRoute.from_saved(value)
    except ValueError as exc:
        raise ValueError(f"{field}: {exc}") from exc


def restore(host: VcpiCore, path: Optional[Path] = None, *,
            start_audio: bool = True, skip_settings=()):
    """Restore a session from a JSON file.

    Loads instruments, effects, native plugin state, routing, gains, tempo,
    and previously connected audio/MIDI device targets.
    Set start_audio=False to restore setup without opening an audio device.
    skip_settings contains startup option destinations explicitly overridden by
    the caller, so saved connections and Link are not opened transiently.
    """
    path = Path(path) if path else DEFAULT_SESSION_PATH
    if not path.exists():
        logger.info("[Session] No session file at %s", path)
        return

    data = json.loads(path.read_text())
    version = data.get("version")
    if type(version) is not int or version != SESSION_VERSION:
        raise ValueError(f"Unsupported session version {version!r}; only format {SESSION_VERSION} is supported")

    # Validate before changing live state, including pausing a running output.
    focus = data.get("focus", 1)
    if type(focus) is not int or not 1 <= focus <= NUM_TRACKS:
        raise ValueError(f"focus must be an integer between 1 and {NUM_TRACKS}")
    bpm = None
    if "bpm" in data and "bpm" not in skip_settings:
        bpm = validate_bpm(data["bpm"])
    clock_source = data.get("clock_source", "auto")
    if "clock_source" not in skip_settings and clock_source not in ("auto", "internal", "link", "beatstep"):
        raise ValueError("clock_source must be auto, internal, link, or beatstep")
    cue = data.get("headphone_cue", {})
    if not isinstance(cue, dict):
        raise ValueError("headphone_cue must be an object")
    cue_level = cue.get("level", DEFAULT_CUE_STATUS.level)
    cue_mix = cue.get("mix", DEFAULT_CUE_STATUS.mix)
    for name, value in (("level", cue_level), ("mix", cue_mix)):
        if type(value) not in (int, float) or not 0 <= value <= 1:
            raise ValueError(f"headphone_cue.{name} must be a number between 0 and 1")
    cue_device = _saved_route(cue.get("device"), "headphone_cue.device")
    connections = data.get("connections", {})
    if not isinstance(connections, dict):
        raise ValueError("connections must be an object")
    cue_armed = cue.get("armed", False)
    if type(cue_armed) is not bool or (cue_armed and cue_device is None):
        raise ValueError("headphone_cue.armed must be a boolean and needs a device when true")
    for track in data.get("tracks", []):
        if track is not None and track.get("kind") == "deck":
            deck = track.get("deck", {})
            if isinstance(deck, dict) and type(deck.get("sync_filter", True)) is not bool:
                raise ValueError("deck sync_filter must be a boolean")

    master = None
    if "output" not in skip_settings:
        master = (_saved_route(connections["audio_output"], "connections.audio_output")
                  if "audio_output" in connections else host.master_route)
    if master and cue_device and master.conflicts(cue_device):
        raise ValueError("headphone_cue.device channels overlap connections.audio_output")

    # Native loading and every restored control happen while audio is paused.
    host.pause_outputs()

    errors = []

    # -- BPM / Link ----------------------------------------------------------
    if bpm is not None:
        host.timeline.bpm = bpm

    if "link" not in skip_settings:
        try:
            if data.get("link_enabled", False):
                host.start_link()
            else:
                host.stop_link()
        except Exception as exc:
            errors.append(f"link state: {exc}")
    if "clock_source" not in skip_settings:
        host.timeline.select_source(clock_source)

    # -- Master gain ---------------------------------------------------------
    mg = data.get("master_gain")
    if mg is not None:
        host.engine.set_master_gain(mg)
    host.preferred_master_route = master
    host.cue.restore_settings(level=cue_level, mix=cue_mix, route=cue_device, armed=cue_armed)

    _restore_phases._restore_tracks(host, data, errors)
    _restore_phases._restore_master_effects(host, data, errors)
    _restore_phases._restore_routing(host, data, errors)
    _restore_phases._restore_sequences(host, data)
    host.track_focus.select(focus - 1)
    _restore_phases._restore_connections(
        host, data, errors,
        start_audio=start_audio and "output" not in skip_settings,
        skip_settings=skip_settings,
    )

    # -- Report --------------------------------------------------------------
    if errors:
        logger.warning("[Session] Restored with %d error(s):", len(errors))
        for err in errors:
            logger.warning("  - %s", err)
    else:
        logger.info("[Session] Restored from %s", path)
