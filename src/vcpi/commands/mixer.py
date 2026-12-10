"""Built-in mixer controls exposed through get and set."""

from vcpi.models import MIXER_EQ_MAX_DB, MIXER_EQ_MIN_DB

from .context import track_index


_EQ_RANGE = (MIXER_EQ_MIN_DB, MIXER_EQ_MAX_DB)
SWITCH_VALUES = ("on", "off")
MASTER_CONTROL = ".gain"
CONTROLS = {
    ".gain": ("gain", (0.0, 1.0), ""),
    ".low": ("eq_low", _EQ_RANGE, " dB"),
    ".mid": ("eq_mid", _EQ_RANGE, " dB"),
    ".high": ("eq_high", _EQ_RANGE, " dB"),
    ".mute": ("muted", None, ""),
    ".solo": ("solo", None, ""),
}


def _emit_control(emit, name, value, *, describe):
    _, bounds, units = CONTROLS[name]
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
    for name, (field, _, _) in CONTROLS.items():
        _emit_control(ctx.emit, name, getattr(track, field), describe=True)


def control(ctx, target, name, raw_value=None):
    """Read the applied cache, or write through the existing mixer setters."""
    master = target == "master"
    if name not in CONTROLS or (master and name != MASTER_CONTROL):
        raise ValueError(f"unknown mixer control '{name}' for {target}")
    field, bounds, _ = CONTROLS[name]
    engine = ctx.host.engine
    if not master:
        index = track_index(int(target))
        track = engine.tracks[index]
        if track is None:
            raise ValueError(f"Track {target} is empty")
    if raw_value is not None:
        if bounds is None:
            if raw_value not in SWITCH_VALUES:
                raise ValueError(f"{name} must be on or off")
            value = raw_value == "on"
        else:
            low, high = bounds
            value = float(raw_value)
            if not low <= value <= high:
                raise ValueError(f"{name} must be between {low:g} and {high:g}")
        if master:
            engine.set_master_gain(value)
        else:
            track = engine.set_track_state(index, **{field: value})
            if bounds is None:
                ctx.host.midi.midimix.refresh_leds([index])
    value = engine.master_gain if master else getattr(track, field)
    _emit_control(ctx.emit, name, value, describe=raw_value is None)
