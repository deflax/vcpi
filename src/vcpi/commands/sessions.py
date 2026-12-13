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
    if len(parts) > 1:
        ctx.emit("Usage: save [name]; quote names containing spaces")
        return
    name = parts[0] if parts else ""
    if not name:
        if ctx.host.loaded_session_path is None:
            ctx.emit("Usage: save <name>  (no session loaded)")
            return
        path = ctx.host.loaded_session_path
    else:
        path = assets.resolve_session_path(name)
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
    if not path.exists():
        ctx.emit(f"Error: session not found: {path}")
        return
    try:
        result = ctx.host.restore_session(str(path))
        if result is None:
            ctx.emit(f"Error: session not found: {path}")
            return
        ctx.host.midi.midimix.refresh_leds()
        for warning in result.warnings:
            ctx.emit(f"  Warning: {warning}")
        if result.errors:
            ctx.host.loaded_session_name = ctx.host.loaded_session_path = None
            ctx.emit(f"  Loaded from {path} with errors; automatic session was not updated")
            for error in result.errors:
                ctx.emit(f"  Error: {error}")
            return
        # Track the loaded session for save-without-args and status.
        ctx.host.loaded_session_name = name
        ctx.host.loaded_session_path = path
        # Checkpoint the loaded state immediately.
        ctx.host.save_session()
        ctx.emit(f"  Loaded from {path}")
    except RestoreApplyError as e:
        # A partial application no longer represents the previously loaded set.
        ctx.host.loaded_session_name = ctx.host.loaded_session_path = None
        ctx.emit(f"Error: {e}")
    except Exception as e:
        ctx.emit(f"Error: {e}")
