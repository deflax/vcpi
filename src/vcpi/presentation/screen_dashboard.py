"""Shared layout and state for the performance dashboard."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import islice
from math import floor, isfinite, log10
from time import monotonic
from typing import TYPE_CHECKING, Generic, NamedTuple, TypeVar

import psutil
from PIL import Image, ImageColor, ImageDraw, ImageFont

from vcpi.controllers.akai_midimix import STRIPS_PER_BANK
from vcpi.deck_bank import current_song_label, deck_loop_bars_label, deck_loop_display_bars, playlist_by_bpm
from vcpi.models import SCREEN_PAGES, SourceControl
from vcpi.presentation.banner import SHORT_REVISION
from vcpi.presentation.logo import logo_colour
from vcpi.presentation.screen_session import SessionColumn, SessionState, session_state
from vcpi.presentation.screen_signal_check import SignalCheckState, signal_check_state
from vcpi.presentation.screen_svg import SvgTile, svg_wordmark
from vcpi.timeline import MusicalTimeline, TimelineSnapshot

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

_BACKGROUND = "#000000"
_TEXT = "#ffffff"
_MUTED = "#c2bacb"
_ACCENT = "#8404D9"
_TIMING = "#ffe037"
_GREEN = "#00c600"
_AMBER = "#ffc673"
_RED = "#ff8b89"
_STATES = {
    "RUNNING": _GREEN, "LIVE": _GREEN, "ARMED": _GREEN,
    "STOPPED": _AMBER, "WAITING": _AMBER, "FAILED": _RED,
    "OFF": _MUTED, "CLOSED": _MUTED,
}
_SURFACE = "#16111f"
_LINE = "#51445f"
_CLOCKS = {"internal": "Internal", "link": "Ableton Link", "beatstep": "BeatStep Pro"}
_DECK_LOOP_LABELS = {"looping": "ACTIVE", "resize queued": "RESIZE"}
_BAR_BEATS = int(MusicalTimeline.BAR)
_HEADER_BASELINE = 33
# Keep each readout in its own packet-aligned update tile.
_RESOURCE_X = (192, 256)
_RESOURCE_Y = 21
_RESOURCE_SIZE = (64, 16)
_UNDERRUN_NOTICE_SECONDS = 5.0
_DECK_TITLE_Y = 77
_DECK_CONTROLS_Y, _DECK_STATUS_Y = 120, 176
_DECK_NUDGE_BASELINE = 223
_PITCH_WIDTH, _PITCH_HEIGHT = 96, 110
_DECK_PROGRESS_STEPS = 512
_WAVEFORM_Y, _WAVEFORM_HEIGHT = 256, 58
_WAVEFORM_CHANNELS = tuple(zip(ImageColor.getrgb(_ACCENT), ImageColor.getrgb(_GREEN), ImageColor.getrgb(_TIMING)))
_PITCH_METER_RANGE = 16  # Percent either side of original speed.
_MARQUEE_SPEED = 16  # Pixels per second
_MARQUEE_PAUSE = 1.0
_MARQUEE_GAP = 32
_PLAYLIST_ROWS = 7
_PLAYLIST_ROW_Y = 80
_PLAYLIST_ROW_HEIGHT = 32
_PLAYLIST_TITLE_X = 96
_PLAYLIST_ALREADY_LOADED = "SELECT / LOADED!"
_MIXER_MASTER_WIDTH = 64
_MIXER_MASTER_CENTER = 38
_MIXER_MASTER_BAR_WIDTH = 12
_MIXER_PEAK_TOP = 86
_MIXER_PEAK_LABEL_MIN_DB = -60
_MIXER_PEAK_BAR_MIN_DB = -30
_MIXER_PEAK_BAR_HEIGHT = 138
_MIXER_READOUT_TOP = _MIXER_PEAK_TOP + _MIXER_PEAK_BAR_HEIGHT
_MIXER_CONTROLS_TOP = _MIXER_READOUT_TOP + 18


class _Layout(NamedTuple):
    size: tuple[int, int]
    alignment: int
    mixer_inset: int
    meter_width: int
    dividers: tuple[tuple[int, int, int, int], ...]
    labels: tuple[tuple[int, int, str], ...]
    timing: tuple[tuple[int, int, int, int, int], ...]  # BPM, clock, transport, beat; last field is font size.
    phase: tuple[int, int, int, int]
    clock_health: tuple[int, int, int, int, int]
    master_output: tuple[int, int, int, int]
    cue_output: tuple[int, int, int, int]
    device_text: tuple[int, int, int]  # x, y and available width within an output row.
    cue_settings: tuple[int, int, int, int]
    warning: tuple[int, int, int, int, int]


# Rev A expects entire 64-byte pixel packets: x and width are multiples of 32 RGB565 pixels.
_COMPACT = _Layout(
    size=(480, 320), alignment=32, mixer_inset=0, meter_width=18,
    dividers=((296, 62, 296, 165), (32, 223, 447, 223)),
    labels=((32, 70, "TEMPO / BPM"), (320, 66, "CLOCK"), (320, 128, "TRANSPORT"),
            (32, 179, "BEAT"), (160, 179, "BAR PHASE")),
    timing=((32, 82, 256, 83, 82), (320, 75, 128, 26, 20),
            (320, 137, 128, 32, 20), (32, 187, 96, 29, 26)),
    phase=(160, 194, 288, 16), clock_health=(320, 101, 128, 19, 13),
    master_output=(32, 228, 416, 21), cue_output=(32, 249, 416, 21), device_text=(96, 10, 240),
    cue_settings=(128, 270, 160, 20), warning=(32, 291, 416, 25, 17),
)

# Wide overview: performance timing on the left, clock and stacked output rows on the right.
_WIDE = _Layout(
    size=(576, 324), alignment=1, mixer_inset=24, meter_width=26,
    dividers=((300, 62, 300, 279), (320, 137, 543, 137), (320, 201, 543, 201), (32, 289, 543, 289)),
    labels=((32, 70, "TEMPO / BPM"), (320, 70, "CLOCK"), (32, 177, "TRANSPORT"),
            (190, 177, "BEAT"), (32, 239, "BAR PHASE")),
    timing=((32, 82, 248, 83, 82), (320, 80, 224, 31, 26),
            (32, 188, 148, 32, 26), (190, 188, 98, 32, 26)),
    phase=(32, 257, 248, 18), clock_health=(320, 112, 224, 19, 13),
    master_output=(320, 149, 224, 45), cue_output=(320, 211, 224, 45), device_text=(0, 33, 224),
    cue_settings=(320, 259, 224, 22), warning=(32, 294, 512, 26, 17),
)


class Notice(NamedTuple):
    text: str
    colour: str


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
    cpu_percent: int | None = None
    mem_percent: int | None = None


class FeaturedDeck(NamedTuple):
    number: int
    title: str
    playing: bool
    sync: str
    loop: str
    loop_bars: float
    queued_loop_bars: float | None = None


class _DeckTempo(NamedTuple):
    detected: float | None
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


def _clock_health(host: VcpiCore, sample: TimelineSnapshot) -> Notice | None:
    if sample.active_source == "link":
        peers = host.link.num_peers
        return Notice(f"{peers} {'PEER' if peers == 1 else 'PEERS'}", _GREEN if peers else _MUTED)
    if sample.active_source == "beatstep":
        return Notice("LOCKED", _GREEN) if sample.position_confirmed else Notice("UNCONFIRMED", _AMBER)
    if "; acquiring " in sample.status:
        return Notice("SYNC AT BAR", _AMBER)
    if sample.source in ("auto", "beatstep"):
        if sample.status.startswith("holdover"):
            return Notice("HOLDOVER", _AMBER)
        if sample.status.startswith("waiting for clock"):
            return Notice("WAITING", _AMBER)
    if sample.source == "link":
        return Notice("LINK OFF", _AMBER)
    return None


def dashboard_state(host: VcpiCore, *, recent_underrun: bool = False,
                    cpu_percent: int | None = None, mem_percent: int | None = None) -> DashboardState:
    """Read display values from the control process, without polling audio owners."""
    sample = host.timeline.cached_snapshot
    bpm = sample.bpm
    tempo = f"{bpm:.1f}" if 0.1 <= bpm < 1000 else f"{bpm:.3g}"
    engine = host.engine
    name = engine.audio_output_name
    failure = engine.failure
    running = engine.running and not failure
    audio = "FAILED" if failure else "LIVE" if running else "STOPPED"
    output = " ".join(name.split()) if name else "No device open"
    if name and not running:
        output = f"Last: {output}"
    warning = None
    if failure:
        warning = Notice(f"Audio: {' '.join(failure.split())}", _RED)
    else:
        for index, track in enumerate(engine.tracks, 1):
            if track is not None and track.worker_failure:
                reason = " ".join(track.worker_failure.split())
                warning = Notice(f"Track {index:02d} failed: {reason}", _RED)
                break
        if warning is None and running and recent_underrun:
            warning = Notice("Recent audio underrun", _AMBER)
    beat = bar_phase = None
    if isfinite(sample.beat):
        whole_beat = floor(sample.beat)
        beat = whole_beat + 1
        bar_phase = whole_beat % _BAR_BEATS
    cue = host.cue.snapshot()
    cue_name = cue.name or cue.preferred_device
    if cue.error:
        cue_status = "FAILED"
    elif cue_name and not running:
        cue_status = "WAITING"
    elif cue.index is None:
        cue_status = "CLOSED"
    else:
        cue_status = "ARMED" if cue.armed else "OFF"
    cue_device = " ".join(cue_name.split()) if cue_name else "No device open"
    return DashboardState(tempo, _CLOCKS[sample.active_source],
                          "RUNNING" if sample.running else "STOPPED", beat, bar_phase,
                          OutputRow(output, audio), OutputRow(cue_device, cue_status),
                          round(cue.level * 100), round(cue.mix * 100),
                          _clock_health(host, sample), warning, cpu_percent, mem_percent)


def decks_state(host: VcpiCore) -> DecksState:
    index = host.track_focus.snapshot()[0]
    tracks = host.engine.tracks
    track = tracks[index] if index < len(tracks) else None
    if track is None or track.source_type != "deck":
        fallback = None
        for i, candidate in enumerate(tracks):
            if candidate is not None and candidate.source_type == "deck":
                if candidate.deck.get("play"):
                    fallback = i, candidate
                    break
                if fallback is None:
                    fallback = i, candidate
        if fallback is None:
            return DecksState(None, None, None, None, 0, None)
        index, track = fallback
    deck = track.deck

    loop = deck.get("loop_state") or "off"
    featured = FeaturedDeck(
        index + 1, current_song_label(deck, track.name), bool(deck.get("play")),
        "ACTIVE" if deck.get("sync_active") else "ARMED" if deck.get("sync") else "OFF",
        _DECK_LOOP_LABELS.get(loop) or loop.upper(),
        deck_loop_display_bars(deck),
        deck.get("loop_bars") if loop == "resize queued" else None,
    )
    duration = max(0, deck.get("duration", 0))
    elapsed = max(0, deck.get("position", 0))
    if duration:
        elapsed = min(elapsed, duration)
    progress = round(elapsed / duration * _DECK_PROGRESS_STEPS) if duration else 0
    adjustment = (round(deck.get("phase_offset", 0.0), 3) or 0.0,
                  round(deck.get("nudge", 0.0), 2) or 0.0)
    detected = deck.get("bpm") or None
    speed = deck.get("playback_speed")
    clock = host.timeline.cached_snapshot.bpm
    playback = detected * speed if detected is not None and speed is not None else None
    tempo = _DeckTempo(
        round(detected, 1) if detected is not None else None,
        round(playback, 1) if playback is not None else None,
        round(clock, 1),
        (round((speed - 1) * 100, 2) or 0.0) if speed is not None else None,
        (round(playback - clock, 1) or 0.0) if playback is not None else None,
    )
    waveform, waveform_progress = deck.get("waveform"), None
    if not featured.playing and (detail := deck.get("waveform_detail")) is not None:
        waveform, head = detail
        waveform_progress = round(head * _DECK_PROGRESS_STEPS)
    return DecksState(featured, (int(elapsed), int(duration)), adjustment, tempo,
                      progress, waveform, waveform_progress)


def _playlist_state(host: VcpiCore, index: int) -> PlaylistState:
    track = host.engine.tracks[index]
    if track is None or track.source_type != "deck":
        return PlaylistState(None)
    deck = track.deck
    current = deck.get("track_id")
    pending = deck.get("requested_track_id") if deck.get("loading") else None
    browsed = host.xonek2.browsed_song_id(index, track)
    songs = playlist_by_bpm(deck, selectable_only=True)
    target = browsed or pending or current
    position = next((i for i, (_, entry, _) in enumerate(songs) if entry["id"] == target), None)
    if position is None:
        target = pending or current
        position = next((i for i, (_, entry, _) in enumerate(songs) if entry["id"] == target), 0)
    start = position // _PLAYLIST_ROWS * _PLAYLIST_ROWS
    labels = deck.get("song_labels", {})
    rows = []
    for i in range(start, min(start + _PLAYLIST_ROWS, len(songs))):
        slot, entry, bpm = songs[i]
        song_id = entry["id"]
        if song_id == current:
            status = _PLAYLIST_ALREADY_LOADED if song_id == browsed else "LOADED"
        elif song_id == pending:
            status = "LOADING"
        else:
            status = "SELECT" if song_id == browsed else ""
        title = labels.get(song_id) or " ".join(entry["title"].split())
        rows.append(PlaylistRow(slot, title, round(bpm, 1) if bpm and bpm > 0 else None, status))
    return PlaylistState(index + 1, deck.get("index"), tuple(rows))


def _track_state(host: VcpiCore, index: int, control: SourceControl | None) -> TrackState:
    track = host.engine.tracks[index]
    if track is None:
        return TrackState(index + 1, "Empty track", "NO SOURCE")
    midi = ", ".join(str(channel + 1) for channel in sorted(track.midi_channels))
    if track.source_type == "deck":
        return TrackState(index + 1, current_song_label(track.deck, "No song loaded"), "DECK", midi)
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
    if level < _MIXER_PEAK_LABEL_MIN_DB:
        return _MIXER_PEAK_LABEL_MIN_DB - 0.1
    rounded = round(level, 1)
    # Keep peaks below full scale visibly distinct from overload.
    return min(-0.1, rounded) if amplitude < 1 else rounded


def _peak_bar_pixels(db: float | None) -> int:
    if db is None:
        return 0
    minimum = _MIXER_PEAK_BAR_MIN_DB
    return round(_MIXER_PEAK_BAR_HEIGHT * (min(max(db, minimum), 0) - minimum) / -minimum)


_MIXER_PEAK_ZONES = ((_peak_bar_pixels(-12), _GREEN), (_peak_bar_pixels(-3), _AMBER),
                     (_MIXER_PEAK_BAR_HEIGHT, _RED))


def _db_label(level: float | None) -> str:
    if level is None:
        return "-inf"
    return "0.0" if level == 0 else f"{level:+.1f}"


def mixer_state(host: VcpiCore) -> MixerState:
    focus = host.track_focus.snapshot()[0]
    offset = (host.midimix.bank_offset if host.midimix.input_port_name
              else focus // STRIPS_PER_BANK * STRIPS_PER_BANK)
    engine = host.engine
    running = engine.running
    peaks = engine.track_peaks if running else ()
    strips = []
    for index, track in enumerate(islice(engine.tracks, offset, offset + STRIPS_PER_BANK), offset):
        controls = None if track is None else MixerControls(
            _gain_db(track.gain),
            (round(track.eq_low, 1), round(track.eq_mid, 1), round(track.eq_high, 1)),
            track.muted, track.solo,
        )
        peak = _peak_db(peaks[index]) if running and track is not None else None
        strips.append(MixerStrip(index + 1, index == focus, controls, peak))
    master = MasterStrip(_gain_db(engine.master_gain), _peak_db(engine.master_peak) if running else None)
    return MixerState(offset, master, running, tuple(strips))


def screen_state(host: VcpiCore, *, recent_underrun: bool = False,
                 cpu_percent: int | None = None, mem_percent: int | None = None) -> ScreenState:
    page, target, control = host.screen_pages.display(host.track_focus.snapshot()[0])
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
    return dashboard_state(host, recent_underrun=recent_underrun, cpu_percent=cpu_percent, mem_percent=mem_percent)


class ScreenSampler:
    """Read the dashboard's cached host state and sample resource usage once per second."""

    def __init__(self, host: VcpiCore) -> None:
        self._host = host
        self._underruns = UnderrunMonitor()
        self._next_resource_poll: float | None = None
        self._cpu_primed = False
        self._cpu_percent: int | None = None
        self._mem_percent: int | None = None

    def sample(self, now: float) -> ScreenState:
        if self._next_resource_poll is None or now >= self._next_resource_poll:
            self._next_resource_poll = now + 1
            try:
                usage = psutil.cpu_percent(interval=None)
            except OSError:
                self._cpu_percent = None
                self._cpu_primed = False
            else:
                # The first nonblocking call only establishes a baseline.
                self._cpu_percent = round(usage) if self._cpu_primed else None
                self._cpu_primed = True
            try:
                self._mem_percent = round(psutil.virtual_memory().percent)
            except OSError:
                self._mem_percent = None
        return screen_state(
            self._host, recent_underrun=self._underruns.observe(self._host.engine.underruns, now),
            cpu_percent=self._cpu_percent, mem_percent=self._mem_percent,
        )


def _time_label(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


def _fitting_prefix(text: str, width: int, font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
                    suffix: str) -> int:
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getlength(text[:mid] + suffix) <= width:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _clip(text: str, width: int, font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> str:
    if font.getlength(text) <= width:
        return text
    return text[:_fitting_prefix(text, width, font, "...")] + "..."


def _wrapped_lines(text: str, width: int, font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
                   limit: int) -> Iterator[str]:
    for _ in range(limit - 1):
        if font.getlength(text) <= width:
            yield text
            return
        end = max(1, _fitting_prefix(text, width, font, ""))
        space = text.rfind(" ", 0, end + 1)
        if space > 0:
            end = space
        yield text[:end]
        text = text[end:].lstrip()
    yield _clip(text, width, font)


def _wordmark(font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> tuple[Image.Image, tuple[int, int]]:
    text = "vcpi"
    left, top, right, bottom = font.getbbox(text, anchor="ls")
    width, height = right - left, bottom - top
    mask = Image.new("L", (width, height))
    ImageDraw.Draw(mask).text((-left, -top), text, 255, font=font, anchor="ls")
    gradient = Image.new("RGB", mask.size)
    gradient.putdata([logo_colour(x, y, width, height) for y in range(height) for x in range(width)])
    tile = Image.new("RGB", mask.size, _BACKGROUND)
    tile.paste(gradient, mask=mask)
    return tile, (left, top)


_Font = ImageFont.FreeTypeFont | ImageFont.ImageFont
_Tile = TypeVar("_Tile", Image.Image, SvgTile)
_Draw = ImageDraw.ImageDraw | SvgTile


def _rgb_tile(size: tuple[int, int], colour: str) -> Image.Image:
    return Image.new("RGB", size, colour)


@dataclass(slots=True)
class _Marquee(Generic[_Tile]):
    image: _Tile
    started: float
    offset: int = -1

    def frame(self, now: float, width: int, repaint: bool,
              image: Callable[[tuple[int, int], str], _Tile]) -> _Tile | None:
        span = self.image.width + _MARQUEE_GAP
        period = _MARQUEE_PAUSE + span / _MARQUEE_SPEED
        phase = (now - self.started) % period
        offset = int(max(0.0, phase - _MARQUEE_PAUSE) * _MARQUEE_SPEED)
        if not repaint and offset == self.offset:
            return None
        self.offset = offset
        tile = image((width, self.image.height), _BACKGROUND)
        tile.paste(self.image, (-offset, 0))
        if span - offset < width:
            tile.paste(self.image, (span - offset, 0))
        return tile


class _Dashboard(Generic[_Tile]):
    def __init__(self, size: tuple[int, int], image: Callable[[tuple[int, int], str], _Tile],
                 draw: Callable[[_Tile], _Draw],
                 wordmark: Callable[[_Font], tuple[_Tile, tuple[int, int]]], layout: _Layout = _COMPACT):
        self.size = size
        self._layout = layout
        self._content_width = layout.size[0] - 64  # Shared page margins: 32 px each.
        self._mixer_tracks_width = layout.size[0] - 2 * layout.mixer_inset - _MIXER_MASTER_WIDTH
        self._master_x = layout.mixer_inset + self._mixer_tracks_width
        self._strip_width = self._mixer_tracks_width // STRIPS_PER_BANK
        self._image = image
        self._draw = draw
        self._fonts: dict[int, _Font] = {
            size: ImageFont.load_default(size) for size in (10, 11, 13, 15, 17, 20, 26, 34, 44, 82)
        }
        self._wordmark, (left, top) = wordmark(self._fonts[26])
        self._wordmark_position = (32 + left, _HEADER_BASELINE + top)
        self._marquees: dict[int, _Marquee[_Tile]] = {}
        self._waveform: tuple[bytes, _Tile] | None = None

    @property
    def animating(self) -> bool:
        return bool(self._marquees)

    def _header(self, page: str) -> _Tile:
        image = self._image(self.size, _BACKGROUND)
        draw = self._draw(image)
        image.paste(self._wordmark, self._wordmark_position)
        if SHORT_REVISION is not None:
            revision_x = self._wordmark_position[0] + self._wordmark.width + 10
            draw.text((revision_x, _HEADER_BASELINE), SHORT_REVISION, _ACCENT, font=self._fonts[13], anchor="ls")
        name = "TRACK FOCUS" if page == "track" else "SIGNAL CHECK" if page == "signal" else page.upper()
        label = f"{SCREEN_PAGES.index(page) + 1}/{len(SCREEN_PAGES)}  {name}"
        right = 32 + self._content_width
        draw.text((right, _HEADER_BASELINE), label, _ACCENT, font=self._fonts[13], anchor="rs")
        draw.line((32, 46, right - 1, 46), _LINE)
        return image

    def _background(self) -> _Tile:
        image = self._header("overview")
        draw = self._draw(image)
        for line in self._layout.dividers:
            draw.line(line, _LINE)
        for x, y, label in self._layout.labels:
            draw.text((x, y), label, _MUTED, font=self._fonts[15], anchor="lm")
        return image

    def _phase_tile(self, phase: int | None) -> _Tile:
        _, _, width, height = self._layout.phase
        tile = self._image((width, height), _BACKGROUND)
        draw = self._draw(tile)
        cell_width = width // _BAR_BEATS
        for beat in range(_BAR_BEATS):
            x = beat * cell_width
            active = beat == phase
            draw.rounded_rectangle((x, 0, x + cell_width - 5, height - 1), radius=3,
                                   fill=_TIMING if active else _SURFACE, outline=_TIMING if active else _LINE)
        return tile


    def updates(self, state: ScreenState, previous: ScreenState | None = None, *, now: float | None = None,
                full_frame: bool = False) -> Iterator[tuple[int, int, _Tile]]:
        """Render a full page on selection, or just changed regions for the USB panel."""
        if isinstance(state, DecksState):
            last_decks = previous if isinstance(previous, DecksState) else None
            if last_decks is None:
                self._marquees.clear()
            yield from self._compose(
                "decks", self._deck_tiles(state, last_decks, monotonic() if now is None else now, full_frame),
                full_frame or last_decks is None,
            )
            return
        if isinstance(state, PlaylistState):
            last_playlist = previous if isinstance(previous, PlaylistState) else None
            if last_playlist is None:
                self._marquees.clear()
            yield from self._compose(
                "playlist", self._playlist_tiles(state, last_playlist, monotonic() if now is None else now,
                                                full_frame),
                full_frame or last_playlist is None,
            )
            return
        self._marquees.clear()
        if full_frame:
            previous = None
        if isinstance(state, MixerState):
            last_mixer = previous if isinstance(previous, MixerState) else None
            yield from self._compose("mixer", self._mixer_tiles(state, last_mixer), last_mixer is None)
            return
        if isinstance(state, TrackState):
            last_track = previous if isinstance(previous, TrackState) else None
            yield from self._compose("track", self._track_tiles(state, last_track), last_track is None)
            return
        if isinstance(state, SessionState):
            last_session = previous if isinstance(previous, SessionState) else None
            yield from self._compose("session", self._session_tiles(state, last_session), last_session is None)
            return
        if isinstance(state, SignalCheckState):
            last_signal = previous if isinstance(previous, SignalCheckState) else None
            yield from self._compose("signal", self._signal_tiles(state, last_signal), last_signal is None)
            return
        previous = previous if isinstance(previous, DashboardState) else None
        full = self._background() if previous is None else None
        for x, label, value, old in (
            (_RESOURCE_X[0], "CPU", state.cpu_percent, previous.cpu_percent if previous else None),
            (_RESOURCE_X[1], "MEM", state.mem_percent, previous.mem_percent if previous else None),
        ):
            if previous is not None and value == old:
                continue
            tile = self._image(_RESOURCE_SIZE, _BACKGROUND)
            text = "--" if value is None else f"{value}%"
            draw = self._draw(tile)
            baseline = _HEADER_BASELINE - _RESOURCE_Y
            font = self._fonts[11]
            draw.text((3, baseline), label, _MUTED, font=font, anchor="ls")
            draw.text((61, baseline), text, _TEXT, font=font, anchor="rs")
            if full is not None:
                full.paste(tile, (x, _RESOURCE_Y))
            else:
                yield x, _RESOURCE_Y, tile
        for index, ((x, y, width, height, size), value) in enumerate(zip(self._layout.timing, state)):
            if previous is not None and value == previous[index]:
                continue
            text = "--" if value is None else str(value)
            tile = self._image((width, height), _BACKGROUND)
            font = self._fonts[size]
            if index == 0 and font.getlength(text) > width:
                font = self._fonts[44]
            if index == 2:
                colour = _STATES[text]
            else:
                colour = _TIMING if index in (0, 3) and value is not None else _TEXT
            self._draw(tile).text((0, height // 2), _clip(text, width, font), colour, font=font, anchor="lm")
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        for (x, y, width, height), label, row, old in (
            (self._layout.master_output, "MASTER OUT", state.master_output, previous.master_output if previous else None),
            (self._layout.cue_output, "CUE OUT", state.cue_output, previous.cue_output if previous else None),
        ):
            if row == old:
                continue
            tile = self._image((width, height), _BACKGROUND)
            draw = self._draw(tile)
            draw.text((0, 10), label, _MUTED, font=self._fonts[13], anchor="lm")
            font = self._fonts[17]
            dx, dy, available = self._layout.device_text
            draw.text((dx, dy), _clip(row.device, available, font), _TEXT, font=font, anchor="lm")
            draw.text((width - 1, 10), row.status, _STATES[row.status],
                      font=self._fonts[15], anchor="rm")
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        if (previous is None or state.cue_volume_percent != previous.cue_volume_percent
                or state.cue_mix_percent != previous.cue_mix_percent):
            x, y, width, height = self._layout.cue_settings
            tile = self._image((width, height), _BACKGROUND)
            draw = self._draw(tile)
            font = self._fonts[13]
            half = width // 2
            for left, right, label, value in ((0, half - 17, "VOL", state.cue_volume_percent),
                                              (half, width - 16, "MIX", state.cue_mix_percent)):
                draw.text((left, height // 2), label, _MUTED, font=font, anchor="lm")
                draw.text((right, height // 2), f"{value}%", _TEXT, font=font, anchor="rm")
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        if previous is None or state.bar_phase != previous.bar_phase:
            x, y, _, _ = self._layout.phase
            tile = self._phase_tile(state.bar_phase)
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        for (x, y, width, height, size), notice, old in (
            (self._layout.clock_health, state.clock_health, previous.clock_health if previous else None),
            (self._layout.warning, state.warning, previous.warning if previous else None),
        ):
            if notice == old:
                continue
            tile = self._image((width, height), _BACKGROUND)
            if notice is not None:
                font = self._fonts[size]
                self._draw(tile).text((0, height // 2), _clip(notice.text, width, font),
                                      notice.colour, font=font, anchor="lm")
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        if full is not None:
            yield 0, 0, full

    def _compose(self, page: str, tiles: Iterator[tuple[int, int, _Tile]], full: bool
                 ) -> Iterator[tuple[int, int, _Tile]]:
        if full:
            image = self._header(page)
            for x, y, tile in tiles:
                image.paste(tile, (x, y))
            yield 0, 0, image
        else:
            yield from tiles

    def _signal_tiles(self, state: SignalCheckState, previous: SignalCheckState | None
                      ) -> Iterator[tuple[int, int, _Tile]]:
        width = self._content_width
        if previous is None or state.number != previous.number or state.name != previous.name:
            tile = self._image((width, 33), _BACKGROUND)
            draw = self._draw(tile)
            draw.text((0, 16), f"TRACK {state.number:02d}", _ACCENT, font=self._fonts[15], anchor="lm")
            font = self._fonts[20]
            draw.text((104, 16), _clip(" ".join(state.name.split()), width - 104, font), _TEXT, font=font, anchor="lm")
            yield 32, 54, tile
        if previous is None or state.notice != previous.notice or state.severity != previous.severity:
            tile = self._image((width, 69), _SURFACE)
            draw = self._draw(tile)
            colour = _RED if state.severity == "error" else _AMBER if state.severity == "warning" else _TEXT
            draw.rectangle((0, 0, 2, 68), fill=colour)
            label = "KNOWN ISSUE" if state.severity != "neutral" else "CACHED CHECK"
            draw.text((12, 12), label, _MUTED, font=self._fonts[11], anchor="lm")
            font = self._fonts[20]
            for i, line in enumerate(_wrapped_lines(state.notice, width - 24, font, 2)):
                draw.text((12, 33 + i * 21), line, colour, font=font, anchor="lm")
            yield 32, 90, tile
        for i, (label, text) in enumerate(state.stages):
            if previous is not None and (label, text) == previous.stages[i]:
                continue
            tile = self._image((width, 29), _BACKGROUND)
            draw = self._draw(tile)
            draw.text((0, 12), label.upper(), _MUTED, font=self._fonts[11], anchor="lm")
            font = self._fonts[13]
            lines = tuple(_wrapped_lines(" ".join(text.split()), width - 104, font, 2))
            for line_index, line in enumerate(lines):
                draw.text((104, (7 + line_index * 13) if len(lines) > 1 else 12), line, _TEXT,
                          font=font, anchor="lm")
            draw.line((0, 28, width - 1, 28), _LINE)
            yield 32, 165 + i * 29, tile

    def _session_tiles(self, state: SessionState, previous: SessionState | None
                       ) -> Iterator[tuple[int, int, _Tile]]:
        row_width = self._content_width
        count = len(state.columns)
        old = previous.columns if previous is not None else ()
        if previous is None or state.total != previous.total or state.start != previous.start:
            tile = self._image((row_width, 28), _BACKGROUND)
            draw = self._draw(tile)
            draw.text((0, 14), "DECK LOOPS", _MUTED, font=self._fonts[15], anchor="lm")
            label = (f"{state.start + 1}-{state.start + count} / {state.total}" if state.total > count
                     else str(state.total))
            draw.text((row_width - 1, 14), label, _TEXT, font=self._fonts[15], anchor="rm")
            yield 32, 54, tile

        if count == 0:
            if previous is None or old:
                tile = self._image((row_width, 215), _BACKGROUND)
                draw = self._draw(tile)
                draw.text((0, 77), "No decks loaded", _TEXT, font=self._fonts[34], anchor="lm")
                draw.text((0, 118), "Load a deck to see its loop size.", _MUTED, font=self._fonts[17], anchor="lm")
                yield 32, 86, tile
            return

        width = row_width // max(2, count)
        width -= width % self._layout.alignment
        if count != len(old):
            tile = self._image((row_width, 215), _BACKGROUND)
            for i, column in enumerate(state.columns):
                tile.paste(self._session_column(column, width), (i * width, 0))
            yield 32, 86, tile
        else:
            for i, column in enumerate(state.columns):
                if column != old[i]:
                    yield 32 + i * width, 86, self._session_column(column, width)

    def _session_column(self, column: SessionColumn, width: int) -> _Tile:
        tile = self._image((width, 215), _BACKGROUND)
        draw = self._draw(tile)
        colour = _GREEN if column.status == "LOOPING" else _MUTED if column.status == "OFF" else _AMBER
        draw.rounded_rectangle((0, 0, width - 5, 210), radius=5, fill=_SURFACE,
                               outline=_ACCENT if column.focused else _LINE)
        draw.text((7, 23), f"{column.number:02d}", _ACCENT if column.focused else _TEXT,
                  font=self._fonts[20], anchor="lm")
        draw.text((7, 48), column.length, _TEXT, font=self._fonts[11 if width == 64 else 13], anchor="lm")
        if column.selected:
            draw.text((7, 66), f"SET {column.selected}", _ACCENT, font=self._fonts[11], anchor="lm")
        draw.line((7, 81, width - 12, 81), _LINE)
        font = self._fonts[13 if width == 64 else 15]
        for i, line in enumerate(_wrapped_lines(column.title, width - 12, font, 3)):
            draw.text((6, 102 + i * 19), line, _TEXT, font=font, anchor="lm")
        font = self._fonts[10]
        status = "NEXT BAR" if column.status == "NEXT DOWNBEAT" else column.status.replace(" / ", " ")
        for i, line in enumerate(_wrapped_lines(status, width - 10, font, 3)):
            draw.text((5, 166 + i * 14), line, colour, font=font, anchor="lm")
        return tile

    def _track_tiles(self, state: TrackState, previous: TrackState | None
                     ) -> Iterator[tuple[int, int, _Tile]]:
        width = self._content_width
        if (previous is None or state.number != previous.number or state.name != previous.name
                or state.source != previous.source or state.midi != previous.midi):
            tile = self._image((width, 106), _BACKGROUND)
            draw = self._draw(tile)
            draw.text((0, 15), f"TRACK {state.number:02d}", _ACCENT, font=self._fonts[17], anchor="lm")
            draw.text((width - 1, 15), state.source, _MUTED, font=self._fonts[15], anchor="rm")
            font = self._fonts[34]
            draw.text((0, 54), _clip(state.name, width, font), _TEXT, font=font, anchor="lm")
            routes = f"GENERIC MIDI  CH {state.midi}" if state.midi else "GENERIC MIDI  —"
            font = self._fonts[15]
            draw.text((0, 88), _clip(routes, width, font), _MUTED, font=font, anchor="lm")
            yield 32, 54, tile
        if previous is None or state.control != previous.control or state.value != previous.value:
            tile = self._image((width, 139), _SURFACE)
            draw = self._draw(tile)
            draw.text((16, 20), "LAST SOURCE CONTROL", _MUTED, font=self._fonts[13], anchor="lm")
            font = self._fonts[26]
            if state.control:
                draw.text((16, 53), _clip(state.control, width - 32, font), _TEXT, font=font, anchor="lm")
                font = self._fonts[44]
                if font.getlength(state.value) > width - 32:
                    font = self._fonts[26]
                draw.text((16, 100), _clip(state.value, width - 32, font), _ACCENT, font=font, anchor="lm")
            else:
                draw.text((16, 76), "No control moved", _MUTED, font=font, anchor="lm")
            yield 32, 166, tile

    def _playlist_tiles(self, state: PlaylistState, previous: PlaylistState | None, now: float, full: bool
                        ) -> Iterator[tuple[int, int, _Tile]]:
        width = self._content_width
        old_rows = previous.rows if previous is not None else ()
        if (full or previous is None or state.number != previous.number or state.loaded != previous.loaded
                or bool(state.rows) != bool(old_rows)):
            heading = self._image((width, 28), _BACKGROUND)
            draw = self._draw(heading)
            label = ("SELECT A DECK TRACK" if state.number is None else
                     f"TRACK {state.number:02d}" if state.rows else
                     f"TRACK {state.number:02d}  /  NO SELECTABLE SONGS")
            draw.text((0, 14), label, _TEXT, font=self._fonts[15], anchor="lm")
            if state.loaded:
                draw.text((width, 14), f"LOADED  #{state.loaded}", _GREEN, font=self._fonts[13], anchor="rm")
            yield 32, 49, heading

        for i in range(max(len(state.rows), len(old_rows))):
            y = _PLAYLIST_ROW_Y + i * _PLAYLIST_ROW_HEIGHT
            row = state.rows[i] if i < len(state.rows) else None
            old = old_rows[i] if i < len(old_rows) else None
            height = _PLAYLIST_ROW_HEIGHT
            if row is None:
                self._marquees.pop(y, None)
                if not full:
                    yield 32, y, self._image((width, height), _BACKGROUND)
                continue
            changed = full or row != old
            title = self._scrolling_text(
                y=y, width=width - 160, height=height - 1, size=17,
                label=(row.slot, row.title), old=(old.slot, old.title) if old else None, now=now,
                repaint=changed,
            )
            if not changed:
                if title is not None:
                    yield _PLAYLIST_TITLE_X, y, title
                continue
            tile = self._image((width, height), _BACKGROUND)
            if title is not None:
                tile.paste(title, (_PLAYLIST_TITLE_X - 32, 0))
            draw = self._draw(tile)
            draw.line((0, height - 1, width - 1, height - 1), _LINE)
            draw.text((0, 15), f"#{row.slot}", _MUTED, font=self._fonts[13], anchor="lm")
            bpm = f"{row.bpm:.1f} BPM" if row.bpm is not None else "-- BPM"
            draw.text((width, 9 if row.status else 15), bpm, _TEXT, font=self._fonts[13], anchor="rm")
            if row.status:
                if row.status == _PLAYLIST_ALREADY_LOADED:
                    colour = _RED
                else:
                    colour = _GREEN if row.status == "LOADED" else _AMBER
                draw.text((width, 23), row.status, colour, font=self._fonts[10], anchor="rm")
            yield 32, y, tile

    def _scrolling_text(self, *, y: int, width: int, height: int, size: int,
                   label: tuple[int, str], old: tuple[int, str] | None,
                   now: float, repaint: bool) -> _Tile | None:
        marquee = self._marquees.get(y) if label == old else None
        if marquee is None:
            if not repaint:
                return None
            self._marquees.pop(y, None)
            font = self._fonts[size]
            text = label[1]
            left, _, right, _ = font.getbbox(text, anchor="lm")
            left = min(left, 0)
            image = self._image((max(width, right - left), height), _BACKGROUND)
            self._draw(image).text((-left, height // 2), text, _TEXT, font=font, anchor="lm")
            if image.width == width:
                return image
            marquee = self._marquees[y] = _Marquee(image, now)
        return marquee.frame(now, width, repaint, self._image)

    @staticmethod
    def _centered_meter(draw: _Draw, center: int, y: int, position: float) -> None:
        half_width = 64
        left, right = center - half_width, center + half_width
        draw.line((left, y, right, y), _LINE, width=3)
        for x, half_height in ((left, 3), (center, 7), (right, 3)):
            draw.line((x, y - half_height, x, y + half_height), _MUTED)
        marker = center + round(position * half_width)
        draw.line((center, y, marker, y), _ACCENT, width=3)
        draw.ellipse((marker - 4, y - 4, marker + 4, y + 4), fill=_ACCENT)

    def _deck_pitch_tile(self, pitch: float | None) -> _Tile:
        tile = self._image((_PITCH_WIDTH, _PITCH_HEIGHT), _BACKGROUND)
        draw = self._draw(tile)
        x, top, half = _PITCH_WIDTH - 19, 22, 33
        draw.line((x, top, x, top + 2 * half), _LINE, width=3)
        for y in (top, top + half, top + 2 * half):
            draw.line((x - 6, y, x + 6, y), _MUTED)
        font = self._fonts[13]
        draw.text((x, 8), f"-{_PITCH_METER_RANGE}%", _MUTED, font=font, anchor="mm")
        draw.text((x, _DECK_NUDGE_BASELINE - _DECK_CONTROLS_Y), f"+{_PITCH_METER_RANGE}%",
                  _MUTED, font=font, anchor="ms")
        draw.text((x - 14, top + half), "--" if pitch is None else f"{pitch:+.2f}%",
                  _MUTED if pitch is None else _ACCENT, font=font, anchor="rm")
        if pitch is not None:
            position = max(-1, min(1, pitch / _PITCH_METER_RANGE))
            y = top + half + round(position * half)
            draw.rounded_rectangle((x - 10, y - 4, x + 10, y + 4), radius=3, fill=_ACCENT)
            draw.line((x - 6, y, x + 6, y), _TEXT)
        return tile

    def _deck_waveform(self, levels: bytes) -> _Tile:
        if self._waveform is not None and self._waveform[0] == levels:
            return self._waveform[1]
        width = self._content_width
        tile = self._image((width, _WAVEFORM_HEIGHT), _BACKGROUND)
        draw = self._draw(tile)
        center = _WAVEFORM_HEIGHT // 2
        draw.line((0, center, width - 1, center), _LINE)
        bin_count = len(levels) // 3
        for i in range(bin_count):
            offset = 3 * i
            level = levels[offset]
            if not level:
                continue
            left = i * width // bin_count
            end = (i + 1) * width // bin_count
            right = end - (2 if end - left >= 3 else 1)
            half = 1 + round(level * (center - 3) / 255)
            fade = max(1, half // 4)
            bass, treble = levels[offset + 1], levels[offset + 2]
            mid = 255 - bass - treble
            rgb = tuple((purple * bass + green * mid + yellow * treble + 127) // 255
                        for purple, green, yellow in _WAVEFORM_CHANNELS)
            glow = "#%02x%02x%02x" % tuple(c // 3 for c in rgb)
            ink = "#%02x%02x%02x" % rgb
            draw.rectangle((left, center - half, right, center + half), fill=glow)
            draw.rectangle((left, center - half + fade, right, center + half - fade), fill=ink)
        self._waveform = levels, tile
        return tile

    def _deck_tiles(self, state: DecksState, previous: DecksState | None, now: float, full: bool
                    ) -> Iterator[tuple[int, int, _Tile]]:
        width = self._content_width
        info_width = width - _PITCH_WIDTH
        deck = state.featured
        old_deck = previous.featured if previous is not None else None
        reset = full or previous is None
        header_changed = (reset or (deck is None) != (old_deck is None)
                          or (deck is not None and old_deck is not None and
                              (deck.number != old_deck.number or deck.title != old_deck.title
                               or deck.playing != old_deck.playing)))
        title = None
        if deck is None:
            self._marquees.pop(_DECK_TITLE_Y, None)
        else:
            title = self._scrolling_text(
                y=_DECK_TITLE_Y, width=width, height=40, size=34, label=(deck.number, deck.title),
                old=(old_deck.number, old_deck.title) if old_deck is not None else None,
                now=now, repaint=header_changed,
            )
        if header_changed:
            tile = self._image((width, 64), _BACKGROUND)
            draw = self._draw(tile)
            if deck is None:
                draw.text((0, 42), "No deck loaded", _TEXT, font=self._fonts[34], anchor="lm")
            else:
                draw.text((0, 10), f"TRACK {deck.number:02d}", _ACCENT, font=self._fonts[17], anchor="lm")
                draw.text((width - 1, 10), "PLAYING" if deck.playing else "PAUSED",
                          _GREEN if deck.playing else _AMBER, font=self._fonts[17], anchor="rm")
                if title is not None:
                    tile.paste(title, (0, _DECK_TITLE_Y - 54))
            yield 32, 54, tile
        elif title is not None:
            yield 32, _DECK_TITLE_Y, title

        tempo = state.tempo
        old_tempo = previous.tempo if previous is not None else None
        if reset or tempo != old_tempo:
            tile = self._image((info_width, 56), _BACKGROUND)
            if tempo is not None:
                draw = self._draw(tile)
                center = info_width // 2
                side = info_width * 3 // 10
                draw.rounded_rectangle((side, 0, info_width - side - 1, 55), radius=6, fill=_SURFACE)
                for x, label, value, colour, size in (
                    (side // 2, "DETECTED", tempo.detected, _MUTED, 26),
                    (center, "DECK BPM", tempo.playback, _TEXT, 34),
                    (info_width - side // 2, "CLOCK", tempo.clock, _TIMING, 26),
                ):
                    draw.text((x, 7), label, _ACCENT if x == center else _MUTED,
                              font=self._fonts[13], anchor="mm")
                    draw.text((x, 39), "--" if value is None else f"{value:.1f}", colour,
                              font=self._fonts[size], anchor="ms")
                delta = "--" if tempo.clock_delta is None else f"{tempo.clock_delta:+.1f}"
                draw.text((center, 48), f"{delta} BPM vs CLOCK", _MUTED, font=self._fonts[11], anchor="mm")
            yield 32, _DECK_CONTROLS_Y, tile
        pitch = tempo.pitch_percent if tempo is not None else None
        old_pitch = old_tempo.pitch_percent if old_tempo is not None else None
        if reset or pitch != old_pitch or (tempo is None) != (old_tempo is None):
            tile = (self._deck_pitch_tile(pitch) if tempo is not None
                    else self._image((_PITCH_WIDTH, _PITCH_HEIGHT), _BACKGROUND))
            yield 32 + info_width, _DECK_CONTROLS_Y, tile

        if full or previous is None or deck != old_deck or state.adjustment != previous.adjustment:
            tile = self._image((info_width, 54), _BACKGROUND)
            draw = self._draw(tile)
            if deck is None:
                draw.text((0, 12), "Load a deck to see playback here", _MUTED, font=self._fonts[17], anchor="lm")
            else:
                bars = deck.loop_bars
                length = f"{deck_loop_bars_label(bars)} {'BARS' if bars > 1 else 'BAR'}"
                if (queued := deck.queued_loop_bars) is not None:
                    length += f" TO {deck_loop_bars_label(queued)} {'BARS' if queued > 1 else 'BAR'}"
                draw.text((0, 8), f"LOOP {deck.loop} / {length}",
                          _GREEN if deck.loop != "OFF" else _MUTED,
                          font=self._fonts[15], anchor="lm")
                draw.text((0, 25), f"SYNC {deck.sync}", _GREEN if deck.sync == "ACTIVE" else _MUTED,
                          font=self._fonts[15], anchor="lm")
                if state.adjustment is not None:
                    phase, nudge = state.adjustment
                    nudge_label = f"NUDGE {nudge:+.2f}" if nudge else "NUDGE OFF"
                    draw.text((0, _DECK_NUDGE_BASELINE - _DECK_STATUS_Y), nudge_label,
                              _ACCENT if nudge else _MUTED, font=self._fonts[15], anchor="ls")
                    draw.text((width // 2, 25), f"PHASE {phase:+.3f} beats", _TEXT,
                              font=self._fonts[15], anchor="mm")
                    self._centered_meter(draw, width // 2, 43, phase * 2)  # ±0.5 beat.
            yield 32, _DECK_STATUS_Y, tile

        scale = (width - 1) / _DECK_PROGRESS_STEPS
        seek = round(state.progress * scale)
        old_seek = round(previous.progress * scale) if previous is not None else 0
        cue_view = state.waveform_progress is not None
        old_progress = previous.waveform_progress if previous is not None else None
        if reset or state.timing != previous.timing or seek != old_seek or cue_view != (old_progress is not None):
            tile = self._image((width, 24), _BACKGROUND)
            if state.timing is not None:
                draw = self._draw(tile)
                elapsed, total = state.timing
                draw.text((0, 8), _time_label(elapsed), _TEXT, font=self._fonts[17], anchor="lm")
                remaining = f"-{_time_label(total - elapsed)}" if total else "--:--"
                draw.text((width - 1, 8), remaining, _MUTED, font=self._fonts[17], anchor="rm")
                draw.rectangle((0, 18, width - 1, 22), fill=_LINE)
                if seek:
                    draw.rectangle((0, 18, seek, 22), fill=_TIMING)
                if cue_view:
                    draw.text((width // 2, 8), "CUE ZOOM", _ACCENT, font=self._fonts[13], anchor="mm")
            yield 32, 232, tile

        playhead = round(state.waveform_progress * scale) if state.waveform_progress is not None else seek
        old_playhead = round(old_progress * scale) if old_progress is not None else old_seek
        wave_changed = (reset or (deck is None) != (old_deck is None)
                        or state.waveform != previous.waveform)
        if wave_changed or (state.waveform and playhead != old_playhead):
            left, right = 0, width
            if not wave_changed:
                align = self._layout.alignment
                left = min(playhead, old_playhead) // align * align
                right = (max(playhead, old_playhead) // align + 1) * align
            tile = self._image((right - left, _WAVEFORM_HEIGHT), _BACKGROUND)
            if state.waveform:
                tile.paste(self._deck_waveform(state.waveform), (-left, 0))
                x = playhead - left
                self._draw(tile).line((x, 0, x, _WAVEFORM_HEIGHT - 1), _TEXT)
            elif deck is not None:
                draw = self._draw(tile)
                draw.line((0, 28, width - 1, 28), _LINE)
                label = "WAVEFORM PENDING" if state.waveform is None else "WAVEFORM UNAVAILABLE"
                position = (width // 2, 28)
                font = self._fonts[13]
                half = round(font.getlength(label) / 2) + 10
                draw.rectangle((position[0] - half, 18, position[0] + half, 38), fill=_BACKGROUND)
                draw.text(position, label, _MUTED, font=font, anchor="mm")
            yield 32 + left, _WAVEFORM_Y, tile

    def _mixer_tiles(self, state: MixerState, previous: MixerState | None
                     ) -> Iterator[tuple[int, int, _Tile]]:
        inset = self._layout.mixer_inset
        running_changed = previous is not None and state.running != previous.running
        if previous is None or running_changed or state.bank != previous.bank:
            tile = self._image((self._master_x - 32, 28), _BACKGROUND)
            draw = self._draw(tile)
            end = state.bank + STRIPS_PER_BANK
            draw.text((0, 14), f"TRACKS {state.bank + 1:02d}-{end:02d}", _MUTED,
                      font=self._fonts[15], anchor="lm")
            draw.text((self._mixer_tracks_width // 2, 14), "LIVE" if state.running else "AUDIO OFF",
                      _GREEN if state.running else _AMBER, font=self._fonts[13], anchor="mm")
            yield 32, 53, tile
        if previous is None:
            title = self._image((_MIXER_MASTER_WIDTH, 28), _BACKGROUND)
            self._draw(title).text((_MIXER_MASTER_CENTER, 14), "MASTER", _ACCENT,
                                   font=self._fonts[13], anchor="mm")
            yield self._master_x, 53, title
            yield self._master_x, _MIXER_PEAK_TOP, self._mixer_scale()
            legend = self._image((self._content_width, 14), _BACKGROUND)
            draw = self._draw(legend)
            draw.text((0, 7), "PEAK dBFS  /  EQ & F (FADER) dB", _MUTED, font=self._fonts[11], anchor="lm")
            draw.text((self._content_width - 1, 7), "M  MUTE    S  SOLO", _MUTED, font=self._fonts[11], anchor="rm")
            yield 32, 306, legend

        if previous is None or any(
                strip.number != old.number or strip.focused != old.focused or strip.controls != old.controls
                for strip, old in zip(state.strips, previous.strips)):
            yield inset, _MIXER_CONTROLS_TOP, self._mixer_controls(state.strips)
        if previous is None or running_changed or any(
                strip.peak_db != old.peak_db or (strip.controls is None) != (old.controls is None)
                for strip, old in zip(state.strips, previous.strips)):
            yield inset, _MIXER_READOUT_TOP, self._mixer_readouts(state)
        for i, strip in enumerate(state.strips):
            old = previous.strips[i] if previous is not None else None
            empty = strip.controls is None
            width = self._layout.meter_width
            left = inset + i * self._strip_width + (self._strip_width - width) // 2
            meter = self._mixer_meter(left, strip.peak_db, old.peak_db if old is not None else None,
                                      reset=old is None or empty != (old.controls is None), empty=empty, width=width)
            if meter is not None:
                yield meter

        old_master = previous.master if previous is not None else None
        if old_master is None or old_master.gain_db != state.master.gain_db:
            yield self._master_x, _MIXER_CONTROLS_TOP, self._mixer_master_gain(state.master.gain_db)
        if old_master is None or running_changed or old_master.peak_db != state.master.peak_db:
            tile = self._image((_MIXER_MASTER_WIDTH, 18), _BACKGROUND)
            self._draw_mixer_readout(self._draw(tile), _MIXER_MASTER_CENTER - 24, 48,
                                     state.master.peak_db, state.running)
            yield self._master_x, _MIXER_READOUT_TOP, tile
        meter = self._mixer_meter(
            self._master_x + _MIXER_MASTER_CENTER - _MIXER_MASTER_BAR_WIDTH // 2,
            state.master.peak_db, old_master.peak_db if old_master is not None else None,
            reset=old_master is None, width=_MIXER_MASTER_BAR_WIDTH,
        )
        if meter is not None:
            yield meter

    def _mixer_scale(self) -> _Tile:
        tile = self._image((32, _MIXER_PEAK_BAR_HEIGHT), _BACKGROUND)
        draw = self._draw(tile)
        for db in (0, -6, -12, -18, -24, _MIXER_PEAK_BAR_MIN_DB):
            y = min(tile.height - _peak_bar_pixels(db), tile.height - 1)
            draw.line((26, y, 31, y), _LINE)
            draw.text((23, min(max(y, 5), tile.height - 6)), str(db), _MUTED,
                      font=self._fonts[11], anchor="rm")
        return tile

    def _mixer_controls(self, strips: tuple[MixerStrip, ...]) -> _Tile:
        width = self._strip_width
        tile = self._image((self._mixer_tracks_width, 64), _BACKGROUND)
        draw = self._draw(tile)
        small = self._fonts[11]
        for i, strip in enumerate(strips):
            x = i * width
            draw.rounded_rectangle((x + 2, 0, x + width - 3, 63), 4, fill=_SURFACE,
                                   outline=_ACCENT if strip.focused else _LINE)
            draw.text((x + 5, 9), f"{strip.number:02d}", _ACCENT if strip.focused else _TEXT,
                      font=self._fonts[15], anchor="lm")
            controls = strip.controls
            if controls is None:
                draw.text((x + width // 2, 34), "EMPTY", _MUTED, font=small, anchor="mm")
                continue
            for dx, label, active, colour in ((width - 21, "M", controls.mute, _RED),
                                               (width - 10, "S", controls.solo, _AMBER)):
                if active:
                    draw.rounded_rectangle((x + dx - 5, 3, x + dx + 5, 15), 2, fill=colour)
                draw.text((x + dx, 9), label, _BACKGROUND if active else _MUTED, font=small, anchor="mm")
            for y, label, band in zip((22, 33, 44), "HML", reversed(controls.eq)):
                colour = _RED if band > 0 else _AMBER if band < 0 else _TEXT
                draw.text((x + 5, y), label, _MUTED, font=small, anchor="lm")
                draw.text((x + width - 7, y), _db_label(band), colour, font=small, anchor="rm")
            self._draw_mixer_fader(draw, x + 5, x + width - 7, controls.fader_db)
        return tile

    def _draw_mixer_fader(self, draw: _Draw, left: int, right: int, db: float | None) -> None:
        font = self._fonts[11]
        width = right - left - 8  # Leave room for the F label and a gap.
        draw.line((left, 50, right, 50), _LINE)
        draw.text((left, 57), "F", _MUTED, font=font, anchor="lm")
        draw.text((right, 57), _clip(_db_label(db), width, font), _TEXT, font=font, anchor="rm")

    def _mixer_master_gain(self, db: float | None) -> _Tile:
        tile = self._image((_MIXER_MASTER_WIDTH, 64), _BACKGROUND)
        draw = self._draw(tile)
        center = _MIXER_MASTER_CENTER
        draw.rounded_rectangle((center - 22, 0, center + 21, 63), 4, fill=_SURFACE, outline=_ACCENT)
        self._draw_mixer_fader(draw, center - 19, center + 17, db)
        return tile

    def _mixer_readouts(self, state: MixerState) -> _Tile:
        tile = self._image((self._mixer_tracks_width, 18), _BACKGROUND)
        draw = self._draw(tile)
        for i, strip in enumerate(state.strips):
            if strip.controls is not None:
                self._draw_mixer_readout(draw, i * self._strip_width, self._strip_width,
                                         strip.peak_db, state.running)
        return tile

    def _draw_mixer_readout(self, draw: _Draw, x: int, width: int,
                            level: float | None, running: bool) -> None:
        if not running:
            label = "--"
        elif level is not None and level < _MIXER_PEAK_LABEL_MIN_DB:
            label = f"<{_MIXER_PEAK_LABEL_MIN_DB}"
        else:
            label = _db_label(level)
        if level is not None and level >= 0:
            badge = x + width - 24
            font = self._fonts[10]
            draw.text((x + 1, 9), _clip(label, badge - x - 2, font), _RED, font=font, anchor="lm")
            draw.rounded_rectangle((badge, 3, x + width - 1, 14), 2, fill=_RED)
            draw.text((badge + 12, 9), "OVER", _BACKGROUND, font=font, anchor="mm")
        else:
            draw.text((x + width // 2, 9), label, _TEXT if level is not None else _MUTED,
                      font=self._fonts[13], anchor="mm")

    def _mixer_meter(self, left: int, level: float | None, old_level: float | None, *,
                     reset: bool, width: int, empty: bool = False
                     ) -> tuple[int, int, _Tile] | None:
        if not reset and level == old_level:
            return None
        filled = _peak_bar_pixels(level)
        if reset:
            low, high = 0, _MIXER_PEAK_BAR_HEIGHT
        else:
            # Only send rows whose fill changes. The scale and readout are separate tiles.
            previous = _peak_bar_pixels(old_level)
            low, high = min(previous, filled), max(previous, filled)
            if low == high:
                return None
        alignment = self._layout.alignment
        x = left - left % alignment
        start = left - x
        end = start + width - 1
        # A patch can cross an alignment boundary, but never reaches the next meter.
        tile = self._image(((end // alignment + 1) * alignment, high - low), _BACKGROUND)
        draw = self._draw(tile)
        draw.rectangle((start, 0, end, tile.height - 1), fill=_SURFACE if empty else _LINE)
        bottom = 0
        for top, colour in _MIXER_PEAK_ZONES:
            first, last = max(bottom, low), min(top, high, filled)
            if first < last:
                draw.rectangle((start, high - last, end, high - first - 1), fill=colour)
            if top >= filled:
                break
            bottom = top
        return x, _MIXER_READOUT_TOP - high, tile


class Dashboard(_Dashboard[Image.Image]):
    def __init__(self, size: tuple[int, int]):
        super().__init__(size, _rgb_tile, ImageDraw.Draw, _wordmark)


class SvgDashboard(_Dashboard[SvgTile]):
    def __init__(self, *, wide: bool = False):
        layout = _WIDE if wide else _COMPACT
        super().__init__(layout.size, SvgTile, lambda tile: tile, svg_wordmark, layout)
        self._previous: ScreenState | None = None

    def frame(self, state: ScreenState, now: float) -> bytes | None:
        if state == self._previous and not self.animating:
            return None
        (_, _, image), = self.updates(state, self._previous, now=now, full_frame=True)
        self._previous = state
        return image.to_svg(self._fonts[13])


def rgb565(image: Image.Image) -> memoryview:
    """Pack Pillow RGB pixels in the device's little-endian RGB565 format."""
    import numpy as np

    rgb = np.asarray(image)
    pixels = np.left_shift(rgb[..., 0] & 0xF8, 8, dtype=np.uint16)
    pixels |= np.left_shift(rgb[..., 1] & 0xFC, 3, dtype=np.uint16)
    pixels |= rgb[..., 2] >> 3
    return memoryview(pixels.astype("<u2", copy=False)).cast("B")
