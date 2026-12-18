"""Project cached host data into immutable smart-screen page and resource snapshots."""

from __future__ import annotations

from contextlib import nullcontext
from itertools import islice
from math import floor, isfinite, log10
from typing import TYPE_CHECKING, Literal, NamedTuple

import psutil

from vcpi.controllers.akai_midimix import STRIPS_PER_BANK
from vcpi.deck_bank import DECK_GRID_LABELS, current_song_label, deck_loop_display_bars, playlist_by_bpm
from vcpi.models import SourceControl, is_deck_track, is_empty_loop
from vcpi.presentation.health import output_health, stream_health
from vcpi.presentation.screen_session import SessionState, session_state
from vcpi.presentation.screen_signal_check import SignalCheckState, signal_check_state
from vcpi.presentation.status import format_audio_route
from vcpi.timeline import MusicalTimeline, TimelineSnapshot

if TYPE_CHECKING:
    from vcpi.host import VcpiCore
    from vcpi.loop_recording import RecordingProgress

# A sampled value can be missing, out of range, or rejected by the renderer.
# Transport errors must still reach the USB reconnect loop.
SAMPLE_ERRORS = (ArithmeticError, AttributeError, LookupError, TypeError, ValueError, RuntimeError)

BAR_BEATS = int(MusicalTimeline.BAR)
DECK_PROGRESS_STEPS = 512
PLAYLIST_ALREADY_LOADED = "SELECT / LOADED!"
MIXER_PEAK_LABEL_MIN_DB = -60

_CLOCKS = {"internal": "Internal", "link": "Ableton Link", "beatstep": "BeatStep Pro"}
_DECK_LOOP_LABELS = {"looping": "ACTIVE", "resize queued": "RESIZE"}
_UNDERRUN_NOTICE_SECONDS = 5.0
_PLAYLIST_ROWS = 7


class Notice(NamedTuple):
    text: str
    severity: Literal["neutral", "healthy", "warning", "error"]


class OutputRow(NamedTuple):
    device: str
    status: str


class DashboardState(NamedTuple):
    tempo: str
    clock: str
    transport: str
    beat: int | None
    bar_phase: int | None  # Zero-based beat within the bar
    master_output: OutputRow
    cue_output: OutputRow
    cue_volume_percent: int
    cue_mix_percent: int
    clock_health: Notice | None = None
    warning: Notice | None = None


class FeaturedDeck(NamedTuple):
    number: int
    title: str
    playing: bool
    sync: str
    loop: str
    loop_bars: float
    queued_loop_bars: float | None = None


class _DeckTempo(NamedTuple):
    grid_bpm: float | None
    grid_label: str
    playback: float | None
    clock: float
    pitch_percent: float | None
    clock_delta: float | None


class DecksState(NamedTuple):
    featured: FeaturedDeck | None
    timing: tuple[int, int] | None
    adjustment: tuple[float, float] | None  # Phase offset in beats, nudge in [-1, 1]
    tempo: _DeckTempo | None
    progress: int
    waveform: bytes | None  # Interleaved RMS level, bass share, and treble share.
    waveform_progress: int | None = None  # Local playhead in cue view; otherwise use song progress.
    waveform_markers: tuple[float, ...] = ()  # Phrase starts as fractions of the visible waveform.


class MixerControls(NamedTuple):
    fader_db: float | None
    eq: tuple[float, float, float]
    mute: bool
    solo: bool


class MixerStrip(NamedTuple):
    number: int
    focused: bool
    controls: MixerControls | None = None
    peak_db: float | None = None


class MasterStrip(NamedTuple):
    gain_db: float | None
    peak_db: float | None


class MixerState(NamedTuple):
    bank: int
    master: MasterStrip
    running: bool
    strips: tuple[MixerStrip, ...]


class PlaylistRow(NamedTuple):
    slot: int
    title: str
    bpm: float | None
    status: str


class PlaylistState(NamedTuple):
    number: int | None
    loaded: int | None = None
    rows: tuple[PlaylistRow, ...] = ()


class TrackState(NamedTuple):
    number: int
    name: str
    source: str
    midi: str = ""
    control: str = ""
    value: str = ""


ScreenState = DashboardState | DecksState | MixerState | PlaylistState | TrackState | SessionState | SignalCheckState


class ResourceReading(NamedTuple):
    percent: int
    hot: bool

    @classmethod
    def from_percent(cls, percent: float) -> ResourceReading:
        return cls(round(percent), percent > 80)


class ResourceUsage(NamedTuple):
    cpu: ResourceReading | None = None
    memory: ResourceReading | None = None


class ScreenSample(NamedTuple):
    state: ScreenState
    resources: ResourceUsage
    recording: RecordingProgress | None = None


class UnderrunMonitor:
    """Track recent increases, not the lifetime count reported by the audio owner."""

    def __init__(self) -> None:
        self._count: int | None = None
        self._until: float | None = None

    def observe(self, count: int, now: float) -> bool:
        previous = self._count
        self._count = count
        if previous is not None and count > previous:
            self._until = now + _UNDERRUN_NOTICE_SECONDS
        elif previous is not None and count < previous:
            self._until = None
        return self._until is not None and now < self._until


def _clock_health(sample: TimelineSnapshot) -> Notice | None:
    if sample.active_source == "link":
        peers = sample.link_peers or 0
        return Notice(f"{peers} {'PEER' if peers == 1 else 'PEERS'}", "healthy" if peers else "neutral")
    if sample.active_source == "beatstep":
        return Notice("LOCKED", "healthy") if sample.position_confirmed else Notice("UNCONFIRMED", "warning")
    if "; acquiring " in sample.status:
        return Notice("SYNC AT BAR", "warning")
    if sample.source in ("auto", "beatstep"):
        if sample.status.startswith("holdover"):
            return Notice("HOLDOVER", "warning")
        if sample.status.startswith("waiting for clock"):
            return Notice("WAITING", "warning")
    if sample.source == "link":
        return Notice("LINK OFF", "warning")
    return None


def dashboard_state(host: VcpiCore, *, recent_underrun: bool = False) -> DashboardState:
    """Read display values from the control process, without polling audio owners."""
    sample = host.timeline.cached_snapshot
    bpm = sample.bpm
    tempo = f"{bpm:.1f}" if 0.1 <= bpm < 1000 else f"{bpm:.3g}"
    engine = host.engine
    health = output_health(host)
    failure, running = health.stream.failure, health.stream.running
    master_on = health.master is not None
    master_status = "FAILED" if failure else "ON" if master_on else "STOPPED"
    output = format_audio_route(health.master) if master_on else "No device open"
    warning = None
    if failure:
        warning = Notice(f"Audio: {' '.join(failure.split())}", "error")
    else:
        for index, track in enumerate(engine.tracks, 1):
            if track is not None and track.worker_failure:
                reason = " ".join(track.worker_failure.split())
                warning = Notice(f"Track {index:02d} failed: {reason}", "error")
                break
        if warning is None and running and recent_underrun:
            warning = Notice("Recent audio underrun", "warning")
    beat = bar_phase = None
    if isfinite(sample.beat):
        whole_beat = floor(sample.beat)
        beat = whole_beat + 1
        bar_phase = whole_beat % BAR_BEATS
    cue = health.cue
    cue_route = cue.route or cue.preferred_route
    cue_status = health.cue_state.upper()
    cue_device = format_audio_route(cue_route) if cue_route else "No device open"
    return DashboardState(tempo, _CLOCKS[sample.active_source],
                          "RUNNING" if sample.running else "STOPPED", beat, bar_phase,
                          OutputRow(output, master_status), OutputRow(cue_device, cue_status),
                          round(cue.level * 100), round(cue.mix * 100),
                          _clock_health(sample), warning)


def decks_state(host: VcpiCore) -> DecksState:
    index = host.track_focus.snapshot()[0]
    engine = host.engine
    with getattr(engine, "state_lock", nullcontext()):
        tracks = engine.tracks
        track = tracks[index] if index < len(tracks) else None
        if not is_deck_track(track):
            fallback = None
            for i, candidate in enumerate(tracks):
                if is_deck_track(candidate):
                    if candidate.deck.get("play"):
                        fallback = i, candidate
                        break
                    if fallback is None:
                        fallback = i, candidate
            if fallback is None:
                return DecksState(None, None, None, None, 0, None)
            index, track = fallback
        name = "Empty loop" if is_empty_loop(track) else track.name
        deck = track.deck.copy()

    loop = deck.get("loop_state") or "off"
    featured = FeaturedDeck(
        index + 1, current_song_label(deck, name), bool(deck.get("play")),
        "ACTIVE" if deck.get("sync_active") else "ARMED" if deck.get("sync") else "OFF",
        _DECK_LOOP_LABELS.get(loop) or loop.upper(),
        deck_loop_display_bars(deck),
        deck.get("loop_bars") if loop == "resize queued" else None,
    )
    duration = max(0, deck.get("duration", 0))
    elapsed = max(0, deck.get("position", 0))
    if duration:
        elapsed = min(elapsed, duration)
    progress = round(elapsed / duration * DECK_PROGRESS_STEPS) if duration else 0
    adjustment = (round(deck.get("phase_offset", 0.0), 3) or 0.0,
                  round(deck.get("nudge", 0.0), 2) or 0.0)
    grid_bpm = deck.get("bpm") or None
    speed = deck.get("playback_speed")
    clock = host.timeline.cached_snapshot.bpm
    playback = grid_bpm * speed if grid_bpm is not None and speed is not None else None
    tempo = _DeckTempo(
        round(grid_bpm, 1) if grid_bpm is not None else None,
        DECK_GRID_LABELS[deck.get("grid_octave", 0)],
        round(playback, 1) if playback is not None else None,
        round(clock, 1),
        (round((speed - 1) * 100, 2) or 0.0) if speed is not None else None,
        (round(playback - clock, 1) or 0.0) if playback is not None else None,
    )
    waveform, waveform_progress = deck.get("waveform"), None
    if not featured.playing and (detail := deck.get("waveform_detail")) is not None:
        waveform, head = detail
        waveform_progress = round(head * DECK_PROGRESS_STEPS)
    return DecksState(featured, (int(elapsed), int(duration)), adjustment, tempo,
                      progress, waveform, waveform_progress, deck.get("waveform_markers", ()))


def _playlist_state(host: VcpiCore, index: int) -> PlaylistState:
    engine = host.engine
    with getattr(engine, "state_lock", nullcontext()):
        track = engine.tracks[index]
        if not is_deck_track(track):
            return PlaylistState(None)
        # Updates replace deck fields in place. Sort outside the publication lock.
        deck = track.deck.copy()
    current = deck.get("track_id")
    pending = deck.get("requested_track_id") if deck.get("loading") else None
    browsed = host.midi.xonek2.browsed_song_id(index, track)
    songs = playlist_by_bpm(deck, selectable_only=True)
    position = None
    if pending:
        position = next((i for i, (_, entry, _) in enumerate(songs) if entry["id"] == pending), None)
        if position is None:
            # Direct requests can load unanalyzed songs the controller skips.
            for slot, entry in enumerate(deck.get("tracks", ()), 1):
                if entry["id"] == pending:
                    position = len(songs)
                    songs.append((slot, entry, None))
                    break
    if browsed and browsed != pending:
        position = next((i for i, (_, entry, _) in enumerate(songs) if entry["id"] == browsed), position)
    if position is None:
        position = next((i for i, (_, entry, _) in enumerate(songs) if entry["id"] == current), 0)
    start = position // _PLAYLIST_ROWS * _PLAYLIST_ROWS
    labels = deck.get("song_labels", {})
    rows = []
    for i in range(start, min(start + _PLAYLIST_ROWS, len(songs))):
        slot, entry, bpm = songs[i]
        song_id = entry["id"]
        if song_id == current:
            status = PLAYLIST_ALREADY_LOADED if song_id == browsed else "LOADED"
        elif song_id == pending:
            status = "LOADING"
        else:
            status = "SELECT" if song_id == browsed else ""
        title = labels.get(song_id) or " ".join(entry["title"].split())
        rows.append(PlaylistRow(slot, title, round(bpm, 1) if bpm and bpm > 0 else None, status))
    return PlaylistState(index + 1, deck.get("index"), tuple(rows))


def _track_state(host: VcpiCore, index: int, control: SourceControl | None) -> TrackState:
    track = host.engine.tracks[index]
    channel_map = host.channel_map
    midi = ", ".join(str(ch + 1) for ch in range(16) if channel_map.get(ch) == index)
    if track is None:
        return TrackState(index + 1, "Empty track", "NO SOURCE", midi)
    if is_deck_track(track):
        title = current_song_label(track.deck, "Empty loop" if is_empty_loop(track) else "No song loaded")
        return TrackState(index + 1, title, track.source_type.upper(), midi)
    name = " ".join(track.name.split())
    source = {"pd": "PURE DATA", "vcv": "VCV RACK"}[track.source_type]
    plugin = track.plugin
    if control is not None and control.generation == track.generation and plugin is not None:
        parameter = plugin.parameters.get(control.name)
        if parameter is not None:
            value = plugin.values.get(control.name)
            display = parameter.string_value
            if not display and value is not None:
                display = f"{value:.6g}" if isinstance(value, float) else str(value)
                if parameter.units:
                    display += f" {parameter.units}"
            return TrackState(index + 1, name, source, midi,
                              " ".join((parameter.label or control.name).split()),
                              " ".join(display.split()) or "--")
    return TrackState(index + 1, name, source, midi)


def _gain_db(amplitude: float) -> float | None:
    return round(20 * log10(amplitude), 1) if amplitude > 0 else None


def _peak_db(amplitude: float) -> float | None:
    if amplitude <= 0:
        return None
    level = 20 * log10(amplitude)
    if level < MIXER_PEAK_LABEL_MIN_DB:
        return MIXER_PEAK_LABEL_MIN_DB - 0.1
    rounded = round(level, 1)
    # Keep peaks below full scale visibly distinct from overload.
    return min(-0.1, rounded) if amplitude < 1 else rounded


def mixer_state(host: VcpiCore) -> MixerState:
    focus = host.track_focus.snapshot()[0]
    offset = (host.midi.midimix.bank_offset if host.midi.midimix.input_port_name
              else focus // STRIPS_PER_BANK * STRIPS_PER_BANK)
    engine = host.engine
    stream = stream_health(engine)
    running = stream.running
    strips = []
    for index, track in enumerate(islice(engine.tracks, offset, offset + STRIPS_PER_BANK), offset):
        controls = None if track is None else MixerControls(
            _gain_db(track.gain),
            (round(track.eq_low, 1), round(track.eq_mid, 1), round(track.eq_high, 1)),
            track.muted, track.solo,
        )
        peak = _peak_db(stream.track_peak(index)) if running and track is not None else None
        strips.append(MixerStrip(index + 1, index == focus, controls, peak))
    master = MasterStrip(_gain_db(engine.master_gain), _peak_db(stream.master_peak) if running else None)
    return MixerState(offset, master, running, tuple(strips))


def performance_snapshot(host: VcpiCore) -> dict[str, object]:
    """Sample all tracks for the terminal mixer, regardless of controller bank."""
    engine = host.engine
    stream = stream_health(engine)
    clock = host.timeline.cached_snapshot
    tracks = []
    for index, track in enumerate(engine.tracks):
        if track is None:
            tracks.append(None)
            continue
        name = track.name
        if is_deck_track(track):
            name = current_song_label(track.deck, name)
        tracks.append({
            "name": name, "source": track.source_type, "mute": track.muted, "solo": track.solo,
            "gain": _gain_db(track.gain),
            "peak": _peak_db(stream.track_peak(index)) if stream.running else None,
        })
    return {
        "bpm": clock.bpm, "playing": clock.running,
        "focus": host.track_focus.snapshot()[0] + 1,
        "master_peak": _peak_db(stream.master_peak) if stream.running else None,
        "tracks": tracks,
    }


def screen_state(host: VcpiCore, *, recent_underrun: bool = False) -> ScreenState:
    page, target, control = host.screen_pages.display(host.track_focus.snapshot()[0])
    return _page_state(host, page, target, control, recent_underrun=recent_underrun)


def terminal_screen_state(host: VcpiCore) -> tuple[str, ScreenState | dict[str, object]]:
    """Follow the shared page selection, with both track banks on the terminal mixer."""
    page, target, control = host.screen_pages.display(host.track_focus.snapshot()[0])
    state = performance_snapshot(host) if page == "mixer" else _page_state(host, page, target, control)
    return page, state


def _page_state(host: VcpiCore, page: str, target: int, control: SourceControl | None,
                *, recent_underrun: bool = False) -> ScreenState:
    if page == "decks":
        return decks_state(host)
    if page == "mixer":
        return mixer_state(host)
    if page == "playlist":
        return _playlist_state(host, target)
    if page == "track":
        return _track_state(host, target, control)
    if page == "session":
        return session_state(host, target)
    if page == "signal":
        return signal_check_state(host)
    return dashboard_state(host, recent_underrun=recent_underrun)


class ScreenSampler:
    """Read the dashboard's cached host state and sample resource usage once per second."""

    def __init__(self, host: VcpiCore) -> None:
        self._host = host
        self._underruns = UnderrunMonitor()
        self._next_resource_poll: float | None = None
        self._cpu_primed = False
        self._resources = ResourceUsage()

    def sample(self, now: float) -> ScreenSample:
        if self._next_resource_poll is None or now >= self._next_resource_poll:
            self._next_resource_poll = now + 1
            cpu = None
            try:
                usage = psutil.cpu_percent(interval=None)
            except OSError:
                self._cpu_primed = False
            else:
                # The first nonblocking call only establishes a baseline.
                if self._cpu_primed:
                    cpu = ResourceReading.from_percent(usage)
                self._cpu_primed = True
            try:
                memory = ResourceReading.from_percent(psutil.virtual_memory().percent)
            except OSError:
                memory = None
            self._resources = ResourceUsage(cpu, memory)
        recent_underrun = self._underruns.observe(self._host.engine.underruns, now)
        return ScreenSample(screen_state(self._host, recent_underrun=recent_underrun),
                            self._resources, self._host.loop_recorder.progress)
