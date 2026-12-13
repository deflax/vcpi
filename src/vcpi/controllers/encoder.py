"""Reconcile relative gestures with an asynchronously published parameter cache."""

from collections import deque
from dataclasses import dataclass, field
from math import isclose
from typing import Protocol


def _same(a, b):
    # Native parameter caches can come back at single precision.
    return a == b or (isinstance(a, float) and isinstance(b, float)
                      and isclose(a, b, rel_tol=1e-6, abs_tol=1e-9))


class _Receipt(Protocol):
    applied: bool | None


@dataclass(slots=True)
class _Request:
    observed: object
    latest: object
    receipt: _Receipt | None
    echoes: deque[object] = field(default_factory=deque)

    def acknowledge(self, observed):
        # A completed receipt settles all earlier detents, even when their
        # echoes were coalesced or an external edit restored the old value.
        if self.receipt is not None:
            applied = self.receipt.applied
            if applied is False:
                return False
            if applied is True:
                expected = self.echoes[-1] if self.echoes else self.observed
                if not _same(expected, observed):
                    return False
                self.observed = observed
                self.echoes.clear()
                self.receipt = None
                return True
        if _same(self.observed, observed):
            return True
        # Snapshots can skip requests. Consume through the first matching
        # publication, retaining later targets (even when the knob reversed).
        while self.echoes:
            if _same(self.echoes.popleft(), observed):
                self.observed = observed
                return True
        return False


class EncoderRequests(dict):
    def current(self, key, observed, normalized=None):
        request = self.get(key)
        if request is not None:
            if request.acknowledge(observed):
                return request.latest
            del self[key]  # An external edit, not an echo of our gestures.
        return observed if normalized is None else normalized

    def remember(self, key, observed, target, *, echo=None, receipt=None):
        request = self.get(key)
        if request is None or not request.acknowledge(observed):
            request = self[key] = _Request(observed, target, receipt)
        else:
            request.latest = target
            request.receipt = receipt
        # For discrete plugins retain the unrounded knob fraction, but match
        # acknowledgments against the bool/enum/integer actually sent to DSP.
        expected = target if echo is None else echo
        if not _same(request.echoes[-1] if request.echoes else request.observed, expected):
            request.echoes.append(expected)
