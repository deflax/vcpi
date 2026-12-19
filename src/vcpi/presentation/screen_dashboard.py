"""Shared tile layout and Pillow/SVG renderers for the performance dashboard."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import chain
from time import monotonic
from typing import TYPE_CHECKING, Generic, NamedTuple, TypeVar

from PIL import Image, ImageColor, ImageDraw, ImageFont

from vcpi._branding import DISPLAY_NAME
from vcpi.controllers.akai_midimix import STRIPS_PER_BANK
from vcpi.deck_bank import deck_loop_bars_label
from vcpi.models import SCREEN_PAGES
from vcpi.presentation.banner import SHORT_REVISION
from vcpi.presentation.logo import logo_colour
from vcpi.presentation.screen_session import SessionColumn, SessionState
from vcpi.presentation.screen_signal_check import SignalCheckState
from vcpi.presentation.screen_state import (
    BAR_BEATS, DECK_PROGRESS_STEPS, MIXER_PEAK_LABEL_MIN_DB, PLAYLIST_ALREADY_LOADED, SAMPLE_ERRORS,
    DashboardState, DecksState, MixerState, MixerStrip, PlaylistState, ResourceUsage,
    ScreenSample, ScreenSampler, ScreenState, TrackState,
)
from vcpi.presentation.screen_svg import SvgTile, svg_wordmark

if TYPE_CHECKING:
    from vcpi.loop_recording import RecordingProgress

_BACKGROUND = "#000000"
_TEXT = "#ffffff"
_MUTED = "#c2bacb"
_ACCENT = "#8404D9"
_TIMING = "#ffe037"
_GREEN = "#00c600"
_AMBER = "#ffc673"
_RED = "#ff8b89"
_STATES = {
    "RUNNING": _GREEN, "ON": _GREEN,
    "STOPPED": _AMBER, "WAITING": _AMBER, "FAILED": _RED,
    "OFF": _MUTED, "CLOSED": _MUTED,
}
_SURFACE = "#16111f"
_LINE = "#51445f"
_NOTICE_COLOURS = {"neutral": _MUTED, "healthy": _GREEN, "warning": _AMBER, "error": _RED}
_HEADER_BASELINE = 33
# Keep each readout in its own packet-aligned update tile.
_RESOURCE_X = (192, 256)
_RESOURCE_Y = 21
_RESOURCE_SIZE = (64, 16)
_RECORDING_ORIGIN = (160, 2)
_RECORDING_SIZE = (192, 18)
_DECK_TITLE_Y = 77
_DECK_CONTROLS_Y, _DECK_STATUS_Y = 120, 176
_DECK_NUDGE_BASELINE = 223
_PITCH_WIDTH, _PITCH_HEIGHT = 96, 110
_WAVEFORM_Y, _WAVEFORM_HEIGHT = 256, 58
_WAVEFORM_CHANNELS = tuple(zip(ImageColor.getrgb(_ACCENT), ImageColor.getrgb(_GREEN), ImageColor.getrgb(_TIMING)))
_CUE_WAVEFORM_CHANNELS = tuple(zip(*(ImageColor.getrgb(colour) for colour in ("#c5a1ff", "#59efa4", "#ffe16b"))))
_CUE_HEAD_RADIUS = 4
_PHRASE_MARKER, _PHRASE_STEM = "#63cfe1", "#367783"
_PITCH_METER_RANGE = 16  # Percent either side of original speed.
_MARQUEE_SPEED = 16  # Pixels per second
_MARQUEE_PAUSE = 1.0
_MARQUEE_GAP = 32
_PLAYLIST_ROW_Y = 80
_PLAYLIST_ROW_HEIGHT = 32
_PLAYLIST_TITLE_X = 96
_MIXER_MASTER_WIDTH = 64
_MIXER_MASTER_CENTER = 38
_MIXER_MASTER_BAR_WIDTH = 12
_MIXER_PEAK_TOP = 86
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
    left, top, right, bottom = font.getbbox(DISPLAY_NAME, anchor="ls")
    width, height = right - left, bottom - top
    mask = Image.new("L", (width, height))
    ImageDraw.Draw(mask).text((-left, -top), DISPLAY_NAME, 255, font=font, anchor="ls")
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
        self._waveform: tuple[bytes, tuple[float, ...], bool, _Tile] | None = None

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
        cell_width = width // BAR_BEATS
        for beat in range(BAR_BEATS):
            x = beat * cell_width
            active = beat == phase
            draw.rounded_rectangle((x, 0, x + cell_width - 5, height - 1), radius=3,
                                   fill=_TIMING if active else _SURFACE, outline=_TIMING if active else _LINE)
        return tile


    def updates(self, state: ScreenState, previous: ScreenState | None = None, *, now: float | None = None,
                full_frame: bool = False, resources: ResourceUsage = ResourceUsage(),
                previous_resources: ResourceUsage | None = None,
                recording: RecordingProgress | None = None,
                previous_recording: RecordingProgress | None = None) -> Iterator[tuple[int, int, _Tile]]:
        """Render a full page on selection, or just changed regions for the USB panel."""
        page_changed = type(state) is not type(previous)
        full = full_frame or page_changed
        if page_changed or not isinstance(state, DecksState):
            self._marquees.clear()

        if isinstance(state, DecksState):
            page = "decks"
            last_decks = previous if isinstance(previous, DecksState) else None
            tiles = self._deck_tiles(state, last_decks, monotonic() if now is None else now, full)
        elif isinstance(state, PlaylistState):
            page = "playlist"
            last_playlist = previous if isinstance(previous, PlaylistState) else None
            tiles = self._playlist_tiles(state, last_playlist, full)
        else:
            if full:
                previous = None
            if isinstance(state, MixerState):
                page = "mixer"
                tiles = self._mixer_tiles(state, previous if isinstance(previous, MixerState) else None)
            elif isinstance(state, TrackState):
                page = "track"
                tiles = self._track_tiles(state, previous if isinstance(previous, TrackState) else None)
            elif isinstance(state, SessionState):
                page = "session"
                tiles = self._session_tiles(state, previous if isinstance(previous, SessionState) else None)
            elif isinstance(state, SignalCheckState):
                page = "signal"
                tiles = self._signal_tiles(state, previous if isinstance(previous, SignalCheckState) else None)
            else:
                page = "overview"
                tiles = self._overview_tiles(state, previous if isinstance(previous, DashboardState) else None)

        updates = chain(self._recording_tiles(recording, previous_recording, full),
                        self._resource_tiles(resources, previous_resources, full), tiles)
        if full:
            image = self._background() if page == "overview" else self._header(page)
            for x, y, tile in updates:
                image.paste(tile, (x, y))
            yield 0, 0, image
        else:
            yield from updates

    def _recording_tiles(self, progress: RecordingProgress | None,
                         previous: RecordingProgress | None, full: bool
                         ) -> Iterator[tuple[int, int, _Tile]]:
        if (full and progress is None) or (not full and progress == previous):
            return
        tile = self._image(_RECORDING_SIZE, _BACKGROUND)
        if progress is not None:
            target = f"T{progress.track:02d}"
            if progress.phase == "recording":
                label, colour = f"REC {target} / {progress.remaining.upper()}", _RED
            elif progress.phase == "armed":
                label, colour = f"ARMED {target} / NEXT BAR", _AMBER
            else:
                label, colour = f"SAVING {target}", _AMBER
            draw = self._draw(tile)
            draw.rounded_rectangle((0, 0, tile.width - 1, tile.height - 1), radius=3,
                                   fill=_SURFACE, outline=colour)
            draw.text((tile.width // 2, tile.height // 2), label, colour, font=self._fonts[13], anchor="mm")
        yield *_RECORDING_ORIGIN, tile

    def _resource_tiles(self, usage: ResourceUsage, previous: ResourceUsage | None, full: bool
                        ) -> Iterator[tuple[int, int, _Tile]]:
        for i, (x, label, reading) in enumerate(zip(_RESOURCE_X, ("CPU", "MEM"), usage)):
            if not full and reading == (previous[i] if previous is not None else None):
                continue
            tile = self._image(_RESOURCE_SIZE, _BACKGROUND)
            text = "--" if reading is None else f"{reading.percent}%"
            hot = reading is not None and reading.hot
            draw = self._draw(tile)
            baseline = _HEADER_BASELINE - _RESOURCE_Y
            font = self._fonts[11]
            draw.text((3, baseline), label, _RED if hot else _MUTED, font=font, anchor="ls")
            draw.text((61, baseline), text, _RED if hot else _TEXT, font=font, anchor="rs")
            yield x, _RESOURCE_Y, tile

    def _overview_tiles(self, state: DashboardState, previous: DashboardState | None
                        ) -> Iterator[tuple[int, int, _Tile]]:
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
            yield x, y, tile
        if previous is None or state.bar_phase != previous.bar_phase:
            x, y, _, _ = self._layout.phase
            yield x, y, self._phase_tile(state.bar_phase)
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
                                      _NOTICE_COLOURS[notice.severity], font=font, anchor="lm")
            yield x, y, tile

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

    def _playlist_tiles(self, state: PlaylistState, previous: PlaylistState | None, full: bool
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

        font = self._fonts[17]
        for i in range(max(len(state.rows), len(old_rows))):
            y = _PLAYLIST_ROW_Y + i * _PLAYLIST_ROW_HEIGHT
            row = state.rows[i] if i < len(state.rows) else None
            old = old_rows[i] if i < len(old_rows) else None
            height = _PLAYLIST_ROW_HEIGHT
            if row is None:
                if not full:
                    yield 32, y, self._image((width, height), _BACKGROUND)
                continue
            if not full and row == old:
                continue
            tile = self._image((width, height), _BACKGROUND)
            draw = self._draw(tile)
            draw.line((0, height - 1, width - 1, height - 1), _LINE)
            draw.text((0, 15), f"#{row.slot}", _MUTED, font=self._fonts[13], anchor="lm")
            draw.text((_PLAYLIST_TITLE_X - 32, 15), _clip(row.title, width - 160, font),
                      _TEXT, font=font, anchor="lm")
            bpm = f"{row.bpm:.1f} BPM" if row.bpm is not None else "-- BPM"
            draw.text((width, 9 if row.status else 15), bpm, _TEXT, font=self._fonts[13], anchor="rm")
            if row.status:
                if row.status == PLAYLIST_ALREADY_LOADED:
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

    def _deck_waveform(self, levels: bytes, markers: tuple[float, ...], cue_view: bool) -> _Tile:
        cached = self._waveform
        if cached is not None and cached[0] == levels and cached[1] == markers and cached[2] == cue_view:
            return cached[3]
        width = self._content_width
        tile = self._image((width, _WAVEFORM_HEIGHT), _BACKGROUND)
        draw = self._draw(tile)
        center = _WAVEFORM_HEIGHT // 2
        draw.line((0, center, width - 1, center), _LINE)
        palette = _CUE_WAVEFORM_CHANNELS if cue_view else _WAVEFORM_CHANNELS
        bin_count = len(levels) // 3
        for i in range(bin_count):
            offset = 3 * i
            level = levels[offset]
            if not level:
                continue
            left = i * width // bin_count
            right = (i + 1) * width // bin_count - 1
            bass, treble = levels[offset + 1], levels[offset + 2]
            mid = 255 - bass - treble
            rgb = tuple((low * bass + middle * mid + high * treble + 127) // 255
                        for low, middle, high in palette)
            ink = "#%02x%02x%02x" % rgb
            if cue_view:
                # Solid bins keep the envelope legible, with room for the playhead caps.
                half = 2 + round(level * (center - 8) / 255)
                draw.rectangle((left, center - half, right, center + half), fill=ink)
            else:
                if right - left >= 2:
                    right -= 1
                half = 1 + round(level * (center - 3) / 255)
                fade = max(1, half // 4)
                glow = "#%02x%02x%02x" % tuple(c // 3 for c in rgb)
                draw.rectangle((left, center - half, right, center + half), fill=glow)
                draw.rectangle((left, center - half + fade, right, center + half - fade), fill=ink)
        for marker in markers:
            x = round(marker * (width - 1))
            draw.line((x, 2, x, _WAVEFORM_HEIGHT - 3), _PHRASE_STEM)
            draw.line((max(0, x - 2), 2, min(width - 1, x + 2), 2), _PHRASE_MARKER)
        self._waveform = levels, markers, cue_view, tile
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
                    (side // 2, f"GRID {tempo.grid_label}", tempo.grid_bpm, _MUTED, 26),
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

        scale = (width - 1) / DECK_PROGRESS_STEPS
        seek = round(state.progress * scale)
        old_seek = round(previous.progress * scale) if previous is not None else 0
        cue_view = state.waveform_progress is not None
        old_progress = previous.waveform_progress if previous is not None else None
        if (reset or state.timing != previous.timing or cue_view != (old_progress is not None)
                or (not cue_view and seek != old_seek)):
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
                    draw.text((width // 2, 8), "CUE ZOOM", _AMBER, font=self._fonts[15], anchor="mm")
            yield 32, 232, tile
        elif seek != old_seek and state.timing is not None:
            # During a scrub, move only the changed part of the song progress bar.
            align = self._layout.alignment
            left = min(seek, old_seek) // align * align
            right = (max(seek, old_seek) // align + 1) * align
            tile = self._image((right - left, 5), _LINE)
            if seek:
                self._draw(tile).rectangle((0, 0, seek - left, 4), fill=_TIMING)
            yield 32 + left, 250, tile

        playhead = round(state.waveform_progress * scale) if state.waveform_progress is not None else seek
        old_playhead = round(old_progress * scale) if old_progress is not None else old_seek
        wave_changed = (reset or (deck is None) != (old_deck is None)
                        or cue_view != (old_progress is not None)
                        or state.waveform != previous.waveform or state.waveform_markers != previous.waveform_markers)
        if wave_changed or (state.waveform and playhead != old_playhead):
            left, right = 0, width
            if not wave_changed:
                align = self._layout.alignment
                radius = _CUE_HEAD_RADIUS if cue_view else 0
                left = max(0, (min(playhead, old_playhead) - radius) // align * align)
                right = min(width, ((max(playhead, old_playhead) + radius) // align + 1) * align)
            tile = self._image((right - left, _WAVEFORM_HEIGHT), _BACKGROUND)
            if state.waveform:
                tile.paste(self._deck_waveform(state.waveform, state.waveform_markers, cue_view), (-left, 0))
                x = playhead - left
                draw = self._draw(tile)
                bottom = _WAVEFORM_HEIGHT - 1
                if cue_view:
                    draw.rectangle((x - 1, 0, x + 1, bottom), fill=_BACKGROUND)
                    draw.rectangle((x - _CUE_HEAD_RADIUS, 0, x + _CUE_HEAD_RADIUS, 2), fill=_TEXT)
                    draw.rectangle((x - _CUE_HEAD_RADIUS, bottom - 2, x + _CUE_HEAD_RADIUS, bottom), fill=_TEXT)
                draw.line((x, 0, x, bottom), _TEXT)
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
        elif level is not None and level < MIXER_PEAK_LABEL_MIN_DB:
            label = f"<{MIXER_PEAK_LABEL_MIN_DB}"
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
        self._previous: ScreenSample | None = None

    def frame(self, state: ScreenState, now: float, *, resources: ResourceUsage = ResourceUsage(),
              recording: RecordingProgress | None = None) -> bytes | None:
        previous = self._previous
        sample = ScreenSample(state, resources, recording)
        if sample == previous and not self.animating:
            return None
        (_, _, image), = self.updates(state, previous.state if previous is not None else None, now=now,
                                     full_frame=True, resources=resources, recording=recording)
        svg = image.to_svg(self._fonts[13])
        self._previous = sample
        return svg


def svg_renderer(sampler: ScreenSampler) -> Callable[[float], tuple[bytes | None, bytes | None]]:
    compact = SvgDashboard()
    wide = SvgDashboard(wide=True)

    def frames(now: float) -> tuple[bytes | None, bytes | None]:
        state, resources, recording = sampler.sample(now)
        try:
            return (compact.frame(state, now, resources=resources, recording=recording),
                    wide.frame(state, now, resources=resources, recording=recording))
        except SAMPLE_ERRORS + (OSError,):
            # Neither layout will be published, even if the first one rendered.
            compact._previous = wide._previous = None
            raise

    return frames


def rgb565(image: Image.Image) -> memoryview:
    """Pack Pillow RGB pixels in the device's little-endian RGB565 format."""
    import numpy as np

    rgb = np.asarray(image)
    pixels = np.left_shift(rgb[..., 0] & 0xF8, 8, dtype=np.uint16)
    pixels |= np.left_shift(rgb[..., 1] & 0xFC, 3, dtype=np.uint16)
    pixels |= rgb[..., 2] >> 3
    return memoryview(pixels.astype("<u2", copy=False)).cast("B")
