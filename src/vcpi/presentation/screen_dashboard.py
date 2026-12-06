"""Pinned performance pages for the 480×320 smart screen."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import islice
from math import floor, isfinite, log10
from typing import TYPE_CHECKING, NamedTuple

from PIL import Image, ImageDraw, ImageFont

from vcpi.controllers.akai_midimix import STRIPS_PER_BANK
from vcpi.timeline import MusicalTimeline, TimelineSnapshot

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

_BACKGROUND = "#101822"
_TEXT = "#f2f6fc"
_MUTED = "#a4b5c8"
_ACCENT = "#63d9fa"
_STATES = {"RUNNING": "#77e4ab", "LIVE": "#77e4ab", "STOPPED": "#ffc673", "FAILED": "#ff8b89"}
_GREEN = _STATES["LIVE"]
_AMBER = _STATES["STOPPED"]
_RED = _STATES["FAILED"]
_SURFACE = "#1a2734"
_LINE = "#36485a"
_CLOCKS = {"internal": "Internal", "link": "Ableton Link", "beatstep": "BeatStep Pro"}
_BAR_BEATS = int(MusicalTimeline.BAR)
_PHASE_STEPS_PER_BEAT = 4
_PHASE_TILE = (160, 194, 288, 16)
_CLOCK_HEALTH_TILE = (320, 101, 128, 19, 13)
_WARNING_TILE = (32, 291, 416, 25, 17)
_UNDERRUN_NOTICE_SECONDS = 5.0
_MIXER_TOP = 87
_MIXER_ROW = 107
_MIXER_STRIP_HEIGHT = 102
_MIXER_PEAK_TOP = 25
_MIXER_PEAK_HEIGHT = 32
_MIXER_PEAK_LABEL_MIN_DB = -60
_MIXER_PEAK_BAR_MIN_DB = -30
_MIXER_PEAK_BAR_WIDTH = 80

# Rev A expects entire 64-byte pixel packets. Each update starts on a
# 32-pixel boundary and has a width divisible by 32 (RGB565).
_TILES = (
    (32, 82, 256, 83, 82),  # BPM
    (320, 75, 128, 26, 20),  # Clock
    (320, 137, 128, 32, 20),  # Transport
    (320, 226, 128, 31, 20),  # Audio state
    (32, 255, 416, 34, 26),  # Output device
    (32, 187, 96, 29, 26),  # Running beat number
)


class Notice(NamedTuple):
    text: str
    colour: str


class DashboardState(NamedTuple):
    tempo: str
    clock: str
    transport: str
    audio: str
    output: str
    beat: int | None
    bar_phase: int | None  # Quarter-beat steps within the bar
    clock_health: Notice | None = None
    warning: Notice | None = None


class FeaturedDeck(NamedTuple):
    number: int
    title: str
    playing: bool
    sync: str
    loop: str


class DecksState(NamedTuple):
    featured: FeaturedDeck | None
    timing: tuple[int, int] | None
    others: tuple[tuple[int, str], ...]
    hidden: int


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


class MixerState(NamedTuple):
    bank: int
    master_db: float | None
    running: bool
    strips: tuple[MixerStrip, ...]


ScreenState = DashboardState | DecksState | MixerState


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


def dashboard_state(host: VcpiCore, *, recent_underrun: bool = False) -> DashboardState:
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
        beat = floor(sample.beat) + 1
        bar_phase = min(_BAR_BEATS * _PHASE_STEPS_PER_BEAT - 1,
                        int((sample.beat % _BAR_BEATS) * _PHASE_STEPS_PER_BEAT))
    return DashboardState(tempo, _CLOCKS[sample.active_source],
                          "RUNNING" if sample.running else "STOPPED", audio, output, beat, bar_phase,
                          _clock_health(host, sample), warning)


def decks_state(host: VcpiCore) -> DecksState:
    focus = host.track_focus.snapshot()[0] + 1
    decks = [(number, track.deck, track.name) for number, track in enumerate(host.engine.tracks, 1)
             if track is not None and track.source_type == "deck"]
    if not decks:
        return DecksState(None, None, (), 0)
    playing = [deck for deck in decks if deck[1].get("play")]
    number, deck, name = next((entry for entry in decks if entry[0] == focus),
                              playing[0] if playing else decks[0])

    def title(status: dict, fallback: str) -> str:
        return " ".join((status.get("track_title") or status.get("track_id") or fallback).split())

    loop = deck.get("loop_state") or "off"
    featured = FeaturedDeck(
        number, title(deck, name), bool(deck.get("play")),
        "ACTIVE" if deck.get("sync_active") else "ARMED" if deck.get("sync") else "OFF",
        "ACTIVE" if loop == "looping" else loop.upper(),
    )
    duration = max(0, int(deck.get("duration", 0)))
    elapsed = max(0, int(deck.get("position", 0)))
    if duration:
        elapsed = min(elapsed, duration)
    others = [(n, status, fallback) for n, status, fallback in playing if n != number]
    return DecksState(featured, (elapsed, duration),
                      tuple((n, title(status, fallback)) for n, status, fallback in others[:3]),
                      max(0, len(others) - 3))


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


def _peak_bar_pixels(db: float) -> int:
    minimum = _MIXER_PEAK_BAR_MIN_DB
    return round(_MIXER_PEAK_BAR_WIDTH * (min(max(db, minimum), 0) - minimum) / -minimum)


_MIXER_PEAK_ZONES = ((_peak_bar_pixels(-12), _GREEN), (_peak_bar_pixels(-3), _AMBER),
                     (_MIXER_PEAK_BAR_WIDTH, _RED))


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
    return MixerState(offset, _gain_db(engine.master_gain), running, tuple(strips))


def screen_state(host: VcpiCore, *, recent_underrun: bool = False) -> ScreenState:
    page = host.screen_pages.page
    if page == "decks":
        return decks_state(host)
    if page == "mixer":
        return mixer_state(host)
    return dashboard_state(host, recent_underrun=recent_underrun)


def _time_label(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


def _clip(text: str, width: int, font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> str:
    if font.getlength(text) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getlength(text[:mid] + "...") <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "..."


class Dashboard:
    def __init__(self, size: tuple[int, int]):
        self.size: tuple[int, int] = size
        self._fonts: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {
            size: ImageFont.load_default(size) for size in (11, 13, 15, 17, 20, 26, 34, 44, 82)
        }

    def _header(self, page: str) -> Image.Image:
        image = Image.new("RGB", self.size, _BACKGROUND)
        draw = ImageDraw.Draw(image)
        draw.text((32, 24), "vcpi", _ACCENT, font=self._fonts[26], anchor="lm")
        draw.text((448, 25), page, _MUTED, font=self._fonts[15], anchor="rm")
        draw.line((32, 46, 447, 46), _LINE)
        return image

    def _background(self) -> Image.Image:
        image = self._header("1/3  OVERVIEW")
        draw = ImageDraw.Draw(image)
        draw.line((296, 62, 296, 165), _LINE)
        draw.line((32, 223, 447, 223), _LINE)
        for position, label in (((32, 70), "TEMPO / BPM"), ((320, 66), "CLOCK"),
                                ((320, 128), "TRANSPORT"), ((32, 179), "BEAT"),
                                ((160, 179), "BAR PHASE"), ((32, 242), "AUDIO OUTPUT")):
            draw.text(position, label, _MUTED, font=self._fonts[15], anchor="lm")
        return image

    def _phase_tile(self, phase: int | None) -> Image.Image:
        _, _, width, height = _PHASE_TILE
        tile = Image.new("RGB", (width, height), _BACKGROUND)
        draw = ImageDraw.Draw(tile)
        cell_width = width // _BAR_BEATS
        for beat in range(_BAR_BEATS):
            x = beat * cell_width
            progress = phase - beat * _PHASE_STEPS_PER_BEAT if phase is not None else -1
            active = 0 <= progress < _PHASE_STEPS_PER_BEAT
            draw.rounded_rectangle((x, 0, x + cell_width - 5, height - 1), radius=3,
                                   fill=_SURFACE, outline=_ACCENT if active else _LINE)
            if progress > 0:
                filled = (cell_width - 8) * min(progress, _PHASE_STEPS_PER_BEAT) // _PHASE_STEPS_PER_BEAT
                draw.rectangle((x + 2, 3, x + 1 + filled, height - 4), fill=_ACCENT)
        return tile


    def updates(self, state: ScreenState, previous: ScreenState | None = None
                ) -> Iterator[tuple[int, int, Image.Image]]:
        """Render a full page on selection, then only its changed regions."""
        if isinstance(state, DecksState):
            last_decks = previous if isinstance(previous, DecksState) else None
            yield from self._compose("2/3  DECKS", self._deck_tiles(state, last_decks), last_decks is None)
            return
        if isinstance(state, MixerState):
            last_mixer = previous if isinstance(previous, MixerState) else None
            yield from self._compose("3/3  MIXER", self._mixer_tiles(state, last_mixer), last_mixer is None)
            return
        previous = previous if isinstance(previous, DashboardState) else None
        full = self._background() if previous is None else None
        for index, ((x, y, width, height, size), value) in enumerate(zip(_TILES, state)):
            if previous is not None and value == previous[index]:
                continue
            text = "--" if value is None else str(value)
            tile = Image.new("RGB", (width, height), _BACKGROUND)
            font = self._fonts[size]
            if index == 0 and font.getlength(text) > width:
                font = self._fonts[44]
            colour = _STATES[text] if index in (2, 3) else _TEXT
            ImageDraw.Draw(tile).text((0, height // 2), _clip(text, width, font),
                                     colour, font=font, anchor="lm")
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        if previous is None or state.bar_phase != previous.bar_phase:
            x, y, _, _ = _PHASE_TILE
            tile = self._phase_tile(state.bar_phase)
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        for (x, y, width, height, size), notice, old in (
            (_CLOCK_HEALTH_TILE, state.clock_health, previous.clock_health if previous else None),
            (_WARNING_TILE, state.warning, previous.warning if previous else None),
        ):
            if notice == old:
                continue
            tile = Image.new("RGB", (width, height), _BACKGROUND)
            if notice is not None:
                font = self._fonts[size]
                ImageDraw.Draw(tile).text((0, height // 2), _clip(notice.text, width, font),
                                         notice.colour, font=font, anchor="lm")
            if full is not None:
                full.paste(tile, (x, y))
            else:
                yield x, y, tile
        if full is not None:
            yield 0, 0, full

    def _compose(self, page: str, tiles: Iterator[tuple[int, int, Image.Image]], full: bool
                 ) -> Iterator[tuple[int, int, Image.Image]]:
        if full:
            image = self._header(page)
            for x, y, tile in tiles:
                image.paste(tile, (x, y))
            yield 0, 0, image
        else:
            yield from tiles

    def _deck_tiles(self, state: DecksState, previous: DecksState | None
                    ) -> Iterator[tuple[int, int, Image.Image]]:
        if previous is None or state.featured != previous.featured:
            tile = Image.new("RGB", (416, 106), _BACKGROUND)
            draw = ImageDraw.Draw(tile)
            deck = state.featured
            if deck is None:
                draw.text((0, 42), "No deck loaded", _TEXT, font=self._fonts[34], anchor="lm")
                draw.text((0, 79), "Load a deck to see playback here", _MUTED, font=self._fonts[17], anchor="lm")
            else:
                draw.text((0, 15), f"TRACK {deck.number:02d}", _ACCENT, font=self._fonts[17], anchor="lm")
                draw.text((415, 15), "PLAYING" if deck.playing else "PAUSED",
                          _GREEN if deck.playing else _AMBER, font=self._fonts[17], anchor="rm")
                title = _clip(deck.title, 416, self._fonts[34])
                draw.text((0, 54), title, _TEXT, font=self._fonts[34], anchor="lm")
                draw.text((0, 92), f"SYNC {deck.sync}", _GREEN if deck.sync == "ACTIVE" else _MUTED,
                          font=self._fonts[15], anchor="lm")
                draw.text((415, 92), f"LOOP {deck.loop}", _GREEN if deck.loop != "OFF" else _MUTED,
                          font=self._fonts[15], anchor="rm")
            yield 32, 54, tile
        if previous is None or state.timing != previous.timing:
            tile = Image.new("RGB", (416, 47), _BACKGROUND)
            draw = ImageDraw.Draw(tile)
            if state.timing is not None:
                elapsed, total = state.timing
                draw.text((0, 13), _time_label(elapsed), _TEXT, font=self._fonts[20], anchor="lm")
                remaining = f"-{_time_label(total - elapsed)}" if total else "--:--"
                draw.text((415, 13), remaining, _MUTED, font=self._fonts[20], anchor="rm")
                draw.rectangle((0, 34, 415, 39), fill=_LINE)
                filled = round(416 * elapsed / total) if total else 0
                if filled:
                    draw.rectangle((0, 34, filled - 1, 39), fill=_ACCENT)
            yield 32, 162, tile
        if previous is None or (state.others, state.hidden) != (previous.others, previous.hidden):
            tile = Image.new("RGB", (416, 96), _BACKGROUND)
            draw = ImageDraw.Draw(tile)
            draw.line((0, 0, 415, 0), _LINE)
            draw.text((0, 16), "OTHER PLAYING DECKS", _MUTED, font=self._fonts[15], anchor="lm")
            if state.hidden:
                draw.text((415, 16), f"+{state.hidden} more", _MUTED, font=self._fonts[15], anchor="rm")
            if not state.others:
                draw.text((0, 44), "None", _MUTED, font=self._fonts[17], anchor="lm")
            for row, (number, title) in enumerate(state.others):
                y = 41 + row * 21
                draw.text((0, y), f"{number:02d}", _ACCENT, font=self._fonts[17], anchor="lm")
                draw.text((32, y), _clip(title, 384, self._fonts[17]), _TEXT, font=self._fonts[17], anchor="lm")
            yield 32, 215, tile

    def _mixer_tiles(self, state: MixerState, previous: MixerState | None
                     ) -> Iterator[tuple[int, int, Image.Image]]:
        running_changed = previous is not None and state.running != previous.running
        if previous is None or running_changed or (state.bank, state.master_db) != (previous.bank, previous.master_db):
            tile = Image.new("RGB", (416, 28), _BACKGROUND)
            draw = ImageDraw.Draw(tile)
            end = state.bank + STRIPS_PER_BANK
            draw.text((0, 14), f"TRACKS {state.bank + 1:02d}-{end:02d}", _MUTED,
                      font=self._fonts[15], anchor="lm")
            draw.text((208, 14), "LIVE" if state.running else "AUDIO OFF",
                      _GREEN if state.running else _AMBER, font=self._fonts[13], anchor="mm")
            draw.text((415, 14), f"MASTER  {_db_label(state.master_db)} dB", _TEXT,
                      font=self._fonts[15], anchor="rm")
            yield 32, 53, tile
        if previous is None:
            rail = Image.new("RGB", (32, _MIXER_ROW + _MIXER_STRIP_HEIGHT), _BACKGROUND)
            draw = ImageDraw.Draw(rail)
            for top in (0, _MIXER_ROW):
                for y, label in ((36, "PEAK"), (71, "EQ"), (92, "FDR")):
                    draw.text((0, top + y), label, _MUTED, font=self._fonts[11], anchor="lm")
            yield 32, _MIXER_TOP, rail
            legend = Image.new("RGB", (416, 18), _BACKGROUND)
            draw = ImageDraw.Draw(legend)
            draw.text((0, 8), f"PEAK BAR {_MIXER_PEAK_BAR_MIN_DB}..0 dBFS  /  EQ & FADER dB", _MUTED,
                      font=self._fonts[11], anchor="lm")
            draw.text((415, 8), "M  MUTE    S  SOLO", _MUTED, font=self._fonts[11], anchor="rm")
            yield 32, 302, legend
        for i, strip in enumerate(state.strips):
            x, y = 64 + i % 4 * 96, _MIXER_TOP + i // 4 * _MIXER_ROW
            old = previous.strips[i] if previous is not None else None
            if (old is None or old.number != strip.number or old.focused != strip.focused
                    or old.controls != strip.controls):
                yield x, y, self._mixer_strip(strip, state.running)
            elif strip.controls is not None and (old.peak_db != strip.peak_db or running_changed):
                yield x, y + _MIXER_PEAK_TOP, self._mixer_peak(strip, state.running)

    def _mixer_strip(self, strip: MixerStrip, running: bool) -> Image.Image:
        tile = Image.new("RGB", (96, _MIXER_STRIP_HEIGHT), _BACKGROUND)
        draw = ImageDraw.Draw(tile)
        draw.rounded_rectangle((2, 0, 93, _MIXER_STRIP_HEIGHT - 1), 6, fill=_SURFACE,
                               outline=_ACCENT if strip.focused else _LINE)
        draw.text((9, 13), f"{strip.number:02d}", _ACCENT if strip.focused else _TEXT,
                  font=self._fonts[20], anchor="lm")
        controls = strip.controls
        if controls is None:
            draw.text((48, 56), "EMPTY", _MUTED, font=self._fonts[13], anchor="mm")
            return tile
        for x, label, active, colour in ((67, "M", controls.mute, _RED),
                                         (82, "S", controls.solo, _AMBER)):
            if active:
                draw.rounded_rectangle((x - 6, 6, x + 6, 20), 2, fill=colour)
            draw.text((x, 13), label, _BACKGROUND if active else _MUTED,
                      font=self._fonts[11], anchor="mm")
        tile.paste(self._mixer_peak(strip, running), (0, _MIXER_PEAK_TOP))
        for x, label, band in zip((19, 48, 77), "LMH", controls.eq):
            draw.text((x, 64), label, _MUTED, font=self._fonts[11], anchor="mm")
            draw.text((x, 77), _db_label(band), _ACCENT if band > 0 else _AMBER if band < 0 else _TEXT,
                      font=self._fonts[11], anchor="mm")
        draw.line((8, 86, 87, 86), _LINE)
        draw.text((48, 94), _db_label(controls.fader_db), _MUTED, font=self._fonts[13], anchor="mm")
        return tile

    def _mixer_peak(self, strip: MixerStrip, running: bool) -> Image.Image:
        tile = Image.new("RGB", (96, _MIXER_PEAK_HEIGHT), _BACKGROUND)
        draw = ImageDraw.Draw(tile)
        draw.rectangle((2, 0, 93, _MIXER_PEAK_HEIGHT - 1), fill=_SURFACE)
        border = _ACCENT if strip.focused else _LINE
        for x in (2, 93):
            draw.line((x, 0, x, _MIXER_PEAK_HEIGHT - 1), border)
        level = strip.peak_db
        over = level is not None and level >= 0
        if not running:
            label = "--"
        elif level is not None and level < _MIXER_PEAK_LABEL_MIN_DB:
            label = f"<{_MIXER_PEAK_LABEL_MIN_DB}"
        else:
            label = _db_label(level)
        draw.text((8, 10), label, _RED if over else _TEXT if level is not None else _MUTED,
                  font=self._fonts[17], anchor="lm")
        if over:
            draw.text((88, 10), "OVER", _RED, font=self._fonts[11], anchor="rm")
        draw.rectangle((8, 22, 7 + _MIXER_PEAK_BAR_WIDTH, 28), fill=_LINE)
        if level is not None:
            filled = _peak_bar_pixels(level)
            start = 0
            for end, colour in _MIXER_PEAK_ZONES:
                stop = min(filled, end)
                if stop == start:
                    break
                draw.rectangle((8 + start, 22, 7 + stop, 28), fill=colour)
                start = stop
        return tile


def rgb565(image: Image.Image) -> memoryview:
    """Pack Pillow RGB pixels in the device's little-endian RGB565 format."""
    import numpy as np

    rgb = np.asarray(image)
    pixels = np.left_shift(rgb[..., 0] & 0xF8, 8, dtype=np.uint16)
    pixels |= np.left_shift(rgb[..., 1] & 0xFC, 3, dtype=np.uint16)
    pixels |= rgb[..., 2] >> 3
    return memoryview(pixels.astype("<u2", copy=False)).cast("B")
