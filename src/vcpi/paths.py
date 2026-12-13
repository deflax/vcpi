"""Path helpers for runtime defaults."""

from __future__ import annotations

import os
import socket
import stat
import struct
import sys
from pathlib import Path

APP_NAME = "vcpi"
_FALLBACK_DIR = Path("/tmp") / f"{APP_NAME}-{os.getuid()}"
_SYSTEM_DIR = Path("/run") / APP_NAME


def config_dir() -> Path:
    """Return vcpi's per-user configuration directory."""
    return Path.home() / ".config" / APP_NAME


def default_socket_path() -> Path:
    """Return a writable default Unix socket path for this user."""
    xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime_dir:
        return Path(xdg_runtime_dir) / APP_NAME / f"{APP_NAME}.sock"

    if os.geteuid() == 0:
        return _SYSTEM_DIR / f"{APP_NAME}.sock"

    return _FALLBACK_DIR / f"{APP_NAME}.sock"


DEFAULT_SOCK_PATH = default_socket_path()


def socket_directory_owner(path: Path, *, create: bool = False) -> int | None:
    """Prepare/check a per-user endpoint. Custom and system paths can be shared."""
    directory = path.parent
    if directory != _FALLBACK_DIR and (path != DEFAULT_SOCK_PATH or directory == _SYSTEM_DIR):
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return None

    uid = os.geteuid()
    # A shared /tmp is safe only when its sticky bit protects our directory
    # from replacement. The parent owner can always rename its entries.
    base = directory.parent.stat()
    if base.st_uid not in (0, uid) or (base.st_mode & 0o022 and not base.st_mode & stat.S_ISVTX):
        raise PermissionError(f"unsafe socket directory parent '{directory.parent}'")
    if create:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass  # Inspect the existing entry without following a symlink.
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
        raise PermissionError(f"unsafe socket directory '{directory}'")
    return uid


def _peer_uid(sock: socket.socket) -> int | None:
    getpeereid = getattr(sock, "getpeereid", None)
    if getpeereid is not None:
        return getpeereid()[0]
    if sys.platform == "linux" and hasattr(socket, "SO_PEERCRED"):
        credentials = struct.Struct("iII")  # Linux struct ucred: pid, uid, gid
        data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
        return credentials.unpack(data)[1]
    return None


def connect_socket(sock: socket.socket, path: Path) -> None:
    """Validate the endpoint before connecting and its peer before reading."""
    owner = socket_directory_owner(path)
    # Explicit shared paths may be aliases and need not belong to this client.
    entry = path.stat() if owner is None else path.lstat()
    if not stat.S_ISSOCK(entry.st_mode) or (owner is not None and entry.st_uid != owner):
        raise PermissionError(f"unsafe socket '{path}'")
    sock.connect(str(path))
    peer = _peer_uid(sock)
    if peer is not None and peer != entry.st_uid:
        raise PermissionError(f"socket peer does not match owner of '{path}'")
