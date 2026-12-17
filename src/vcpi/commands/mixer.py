"""Built-in mixer controls exposed through get and set."""

from vcpi.models import MAX_DELAY_MS, MIXER_EQ_MAX_DB, MIXER_EQ_MIN_DB

from .context import track_index


_EQ_RANGE = (MIXER_EQ_MIN_DB, MIXER_EQ_MAX_DB)
SWITCH_VALUES = ("on", "off")
MASTER_CONTROL = ".gain"
CONTROLS = {
    ".gain": ("gain", (0.0, 1.0), ""),
    ".low": ("eq_low", _EQ_RANGE, " dB"),
    ".mid": ("eq_mid", _EQ_RANGE, " dB"),
    ".high": ("eq_high", _EQ_RANGE, " dB"),
    ".delay": ("delay_ms", (-MAX_DELAY_MS, MAX_DELAY_MS), " ms"),
    ".mute": ("muted", None, ""),
    ".solo": ("solo", None, ""),
}
CUE_CONTROLS = {
    ".enabled": ("armed", None, ""),
    ".level": ("level", (0.0, 1.0), ""),
    ".mix": ("mix", (0.0, 1.0), ""),
}


def _emit_control(emit, name, value, bounds, units, *, describe):
    details = ""
    if bounds is None:
        value = "on" if value else "off"
        if describe:
            details = "  (choices on, off)"
    elif describe:
        low, high = bounds
        details = f"  (range {low:g} .. {high:g})"
    emit(f"  {name} = {value}{units}{details}")


def list_controls(ctx, track):
    ctx.emit("Mixer:")
    for name, (field, bounds, units) in CONTROLS.items():
        _emit_control(ctx.emit, name, getattr(track, field), bounds, units, describe=True)


def list_cue_controls(ctx):
    state = ctx.host.outputs.cue.snapshot()
    for name, (field, bounds, units) in CUE_CONTROLS.items():
        _emit_control(ctx.emit, name, getattr(state, field), bounds, units, describe=True)


def _parse_value(name, raw_value, bounds):
    if bounds is None:
        if raw_value not in SWITCH_VALUES:
            raise ValueError(f"{name} must be on or off")
        return raw_value == "on"
    low, high = bounds
    value = float(raw_value)
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return value


def _cue_value(ctx, name, field, value):
    cue = ctx.host.outputs.cue
    if value is not None:
        if name == ".enabled":
            cue.arm(value)
        elif name == ".level":
            cue.set_level(value)
        else:
            cue.set_mix(value)
    state = cue.snapshot()
    if value is not None:
        if state.error:
            raise RuntimeError(state.error)
        ctx.host.screen_pages.activity("overview")
    return getattr(state, field)


def control(ctx, target, name, raw_value=None):
    """Read the applied cache, or write through the existing mixer setters."""
    master = target == "master"
    controls = CUE_CONTROLS if target == "cue" else CONTROLS
    if name not in controls or (master and name != MASTER_CONTROL):
        raise ValueError(f"unknown mixer control '{name}' for {target}")
    field, bounds, units = controls[name]
    value = None if raw_value is None else _parse_value(name, raw_value, bounds)
    if target == "cue":
        value = _cue_value(ctx, name, field, value)
    elif master:
        if value is not None:
            ctx.host.engine.set_master_gain(value)
        value = ctx.host.engine.master_gain
    else:
        index = track_index(int(target))
        track = ctx.host.engine.tracks[index]
        if track is None:
            raise ValueError(f"Track {target} is empty")
        if value is not None:
            track = ctx.host.engine.set_track_state(index, **{field: value})
            if bounds is None:
                ctx.host.midi.midimix.refresh_leds([index])
        value = getattr(track, field)
    _emit_control(ctx.emit, name, value, bounds, units, describe=raw_value is None)
