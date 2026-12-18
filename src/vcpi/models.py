"""Shared data models and constants."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Generic, Literal, NamedTuple, TypeVar

NUM_TRACKS = 16
MIXER_EQ_BANDS = ("eq_low", "eq_mid", "eq_high")
MIXER_EQ_MIN_DB = -24.0
MIXER_EQ_MAX_DB = 6.0
MIXER_TRIM_MAX_DB = 6.0
MAX_DELAY_MS = 1000.0
_AUTO_SCREEN_PAGES = ("overview", "decks", "mixer", "playlist", "track", "session")
SCREEN_PAGES = (*_AUTO_SCREEN_PAGES, "signal")
SCREEN_MODES = (*SCREEN_PAGES, "auto", "follow")
_SCREEN_PAGE_SECONDS = 10
ScreenMode = Literal["pinned", "auto", "follow"]


class TrackFocus:
    """Application-wide track selection, independent of routing and playback."""

    def __init__(self, *, on_reselect: Callable[[], None] | None = None):
        self._lock = Lock()
        self._state = (0, 0)
        self._listeners = []
        self._on_reselect = on_reselect

    def snapshot(self) -> tuple[int, int]:
        """Return zero-based track index and selection revision atomically."""
        with self._lock:
            return self._state

    def add_listener(self, callback) -> None:
        with self._lock:
            self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def select(self, index: int, *, reselect: bool = False) -> None:
        """Change focus, or explicitly repeat it without a focus-change event."""
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < NUM_TRACKS:
            raise ValueError(f"track must be between 1 and {NUM_TRACKS}")
        with self._lock:
            current, revision = self._state
            if index != current:
                self._state = (index, revision + 1)
                listeners = tuple(self._listeners)
            else:
                listeners = None
        if listeners is not None:
            for callback in listeners:
                callback()
        elif reselect and self._on_reselect is not None:
            self._on_reselect()


class SourceControl(NamedTuple):
    generation: int
    name: str


class ScreenPages:
    """Daemon-local display selection, independent of track focus and MIDI banks."""

    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self._index = 0
        self._clock = clock
        self._mode: ScreenMode = "pinned"
        self._auto_since = 0.0
        self._activity_track: int | None = None
        self._source_controls: dict[int, SourceControl] = {}
        self._lock = Lock()

    def _current_index(self) -> int:
        if self._mode != "auto":
            return self._index
        steps = int((self._clock() - self._auto_since) // _SCREEN_PAGE_SECONDS)
        return (self._index + steps) % len(_AUTO_SCREEN_PAGES)

    @property
    def page(self) -> str:
        with self._lock:
            return SCREEN_PAGES[self._current_index()]

    def snapshot(self) -> tuple[str, ScreenMode]:
        """Return the current page and its selection mode."""
        with self._lock:
            return SCREEN_PAGES[self._current_index()], self._mode

    def display(self, focused: int) -> tuple[str, int, SourceControl | None]:
        """Return the visible page, its target, and that track's last touched source control."""
        with self._lock:
            track = self._activity_track if self._mode == "follow" else None
            track = focused if track is None else track
            page = SCREEN_PAGES[self._current_index()]
            return page, track, self._source_controls.get(track) if page == "track" else None

    def enable_auto(self) -> None:
        with self._lock:
            if self._mode != "auto":
                self._auto_since = self._clock()
                self._mode = "auto"

    def enable_follow(self) -> None:
        with self._lock:
            self._index = self._current_index()
            if self._mode != "follow":
                self._activity_track = None
            self._mode = "follow"

    def activity(self, page: str, track: int | None = None, control: SourceControl | None = None) -> None:
        """Remember touched controls and follow gestures only in Follow mode."""
        with self._lock:
            if track is not None and control is not None:
                self._source_controls[track] = control
            if self._mode == "follow":
                self._index = SCREEN_PAGES.index(page)
                self._activity_track = track

    def select(self, page: str) -> str:
        index = SCREEN_PAGES.index(page)
        with self._lock:
            self._index = index
            self._mode = "pinned"
        return page

    def step(self, offset: int) -> str:
        with self._lock:
            self._index = (self._current_index() + offset) % len(SCREEN_PAGES)
            self._mode = "pinned"
            return SCREEN_PAGES[self._index]


_Plugin = TypeVar("_Plugin")


def is_deck_track(track) -> bool:
    """Whether a live or published track uses native deck transport."""
    return track is not None and track.source_type in ("deck", "loop")


def is_empty_loop(track) -> bool:
    return track is not None and track.source_type == "loop" and not track.deck.get("track_id")


@dataclass(slots=True)
class TrackFields(Generic[_Plugin]):
    """Source, routing and mixer fields shared by live and published tracks."""

    name: str
    path: str
    plugin: _Plugin
    effects: list[_Plugin] = field(default_factory=list)
    midi_channels: set[int] = field(default_factory=set)  # routed MIDI channels (0-15)
    gain: float = 0.8
    muted: bool = False
    solo: bool = False
    enabled: bool = True
    source_type: str = field(kw_only=True)  # vcv | pd | deck | loop
    vcv_patch_path: str = ""     # .vcv patch file (when source_type == "vcv")
    pd_patch_path: str = ""      # .pd patch file (when source_type == "pd")
    deck: dict = field(default_factory=dict)  # control-side transport/catalog cache
    generation: int = 0  # protects queued inputs from instrument replacement
    worker_pid: int | None = None
    worker_failure: str | None = None
    worker_misses: int = 0
    worker_realtime: dict = field(default_factory=dict)
    buffering_samples: int = 0
    eq_low: float = 0.0  # mixer EQ, in dB
    eq_mid: float = 0.0
    eq_high: float = 0.0
    trim_db: float = 0.0  # independent of the track fader
    delay_ms: float = 0.0  # signed relative to the other loaded tracks

    @property
    def display_label(self) -> str:
        """Qualified label shown in status/tracks output.

        Format:
          deck::<playlist>:<song> for deck sources
          loop::<take or name>    for recorded loops
          vcv::<patch stem>       for VCV/Cardinal patches
          pd::<patch stem>        for Pure Data/plugdata patches
        """
        if self.source_type == "loop":
            return f"loop::{self.deck.get('track_title') or self.name}"
        if self.source_type == "deck":
            return f"deck::{self.deck.get('bank_id', '?')}:{self.deck.get('track_title', self.name)}"
        if self.source_type == "vcv":
            patch_stem = Path(self.vcv_patch_path).stem if self.vcv_patch_path else self.name
            return f"vcv::{patch_stem}"
        if self.source_type == "pd":
            patch_stem = Path(self.pd_patch_path).stem if self.pd_patch_path else self.name
            return f"pd::{patch_stem}"
        raise ValueError(f"unsupported track source kind: {self.source_type!r}")


@dataclass(slots=True)
class InstrumentTrack(TrackFields[object]):
    """Live audio-owner track, with an optional isolated render worker."""

    render_owner: object | None = field(default=None, repr=False, compare=False)
