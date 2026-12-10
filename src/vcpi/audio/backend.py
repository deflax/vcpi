"""Native audio backend, imported only in audio ownership processes."""

from __future__ import annotations

try:
    from vcpi import _vcpi_native as native
except ImportError:
    native = None

HAS_NATIVE = native is not None


def discover_devices():
    """Enumerate endpoints inside a native audio process or device probe."""
    return native.devices() if native is not None else []


def require_native():
    if native is None:
        raise RuntimeError("native audio backend is not built; run python build_native.py")
    return native
