"""Sessions command handlers."""

from vcpi.sessions.restore import RestoreApplyError

from . import assets


def save(ctx, arg):
    """Save session: save [<name>]

    Saves the current session to ~/.config/vcpi/sessions/<name>.json.
    If no name is given, saves to the previously loaded session.
    This is separate from the automatic session at ~/.config/vcpi/session.json.
    """
    parts = ctx.tokens(arg, "save [name]")
    if parts is None:
        return
    if len(parts) > 1 or (parts and not parts[0]):
        ctx.emit("Usage: save [name]; quote names containing spaces")
        return
    if not parts:
        if ctx.host.loaded_session_path is None:
            ctx.emit("Usage: save <name>  (no session loaded)")
            return
        path = ctx.host.loaded_session_path
    else:
        path = assets.resolve_session_path(parts[0])
    try:
        ctx.host.save_session(str(path))
        ctx.emit(f"  Saved to {path}")
    except Exception as e:
        ctx.emit(f"Error: {e}")


def load(ctx, arg):
    """Load session: load <name>

    Loads from ~/.config/vcpi/sessions/<name>.json and sets it as the active
    session (shown in ``status``). The automatic session is also updated;
    the named file is only written when you explicitly run ``save``.
    """
    parts = ctx.tokens(arg, "load <name>")
    if parts is None:
        return
    if len(parts) != 1 or not parts[0]:
        ctx.emit("Usage: load <name>; quote names containing spaces")
        return
    name = parts[0]
    path = assets.resolve_session_path(name)
    try:
        result = load_named_session(ctx.host, name, path, warn=lambda warning: ctx.emit(f"  Warning: {warning}"))
    except Exception as e:
        ctx.emit(f"Error: {e}")
        return
    if result.errors:
        ctx.emit(f"  Loaded from {path} with errors; automatic session was not updated")
        for error in result.errors:
            ctx.emit(f"  Error: {error}")
    else:
        ctx.emit(f"  Loaded from {path}")


def load_named_session(host, name, path, *, expected_revision=..., warn=None):
    """Restore a named set and checkpoint it only after a successful application."""
    try:
        if expected_revision is ...:
            if not path.exists():
                raise FileNotFoundError(f"session not found: {path}")
            result = host.restore_session(str(path))
        else:
            result = host.restore_session(str(path), expected_revision=expected_revision)
    except RestoreApplyError:
        # A partial application no longer represents the previously loaded set.
        host.loaded_session_name = host.loaded_session_path = None
        raise
    if result is None:
        raise FileNotFoundError(f"session not found: {path}")
    host.midi.midimix.refresh_leds()
    if warn is not None:
        for warning in result.warnings:
            warn(warning)
    if result.errors:
        host.loaded_session_name = host.loaded_session_path = None
    else:
        host.loaded_session_name = name
        host.loaded_session_path = path
        host.save_session()
    return result
