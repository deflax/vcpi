"""Capture stereo loop takes off the render thread; publish on the daemon thread."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event
import time
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import numpy as np

from vcpi.audio.backend import require_native
from vcpi.deck_bank import audio_entry, make_catalog
from vcpi.resources import repo_root

if TYPE_CHECKING:
    from vcpi.host import VcpiCore

logger = logging.getLogger(__name__)
_BARS = 4
_BEATS = 4 * _BARS
_STALL_SECONDS = 2


def valid_loop_tempo(bpm: float) -> bool:
    return 20 <= bpm <= 400


@dataclass(frozen=True, slots=True)
class RecordingProgress:
    track: int  # 1-based, for display
    phase: Literal["armed", "recording", "saving"]
    bars_left: int = 0

    @property
    def remaining(self) -> str:
        unit = "bar" if self.bars_left == 1 else "bars"
        return f"{self.bars_left} {unit} left"


@dataclass(frozen=True, slots=True)
class _Input:
    index: int
    generation: int
    path: str


class LoopRecorder:
    def __init__(self, host: "VcpiCore"):
        self._host = host
        self.directory = repo_root() / "loops"
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vcpi-loop")
        self._stop = Event()
        self._midi: Queue[int] = Queue(maxsize=1)
        self._take: tuple[_Input, Future[tuple[Path, float] | None]] | None = None
        self._queued: tuple[int, int] | None = None
        self._progress: RecordingProgress | None = None
        self._status = "Idle."

    def request_from_midi(self):
        # Pin focus at the button press; leave route checks and disk I/O to the daemon.
        index, _ = self._host.track_focus.snapshot()
        try:
            self._midi.put_nowait(index)
        except Full:
            pass

    @property
    def progress(self) -> RecordingProgress | None:
        """Latest immutable snapshot, safe for the dashboard's reader thread."""
        return self._progress

    @property
    def queued_track(self) -> int | None:
        """One-based destination of the next take, if any."""
        return self._queued[0] + 1 if self._queued is not None else None

    @property
    def status(self):
        progress = self.progress
        message = self._status
        if progress is not None:
            if progress.phase == "armed":
                message = f"Four-bar take armed for track {progress.track}; starts on the next bar."
            elif progress.phase == "recording":
                message = f"Recording track {progress.track}: {progress.remaining}."
            else:
                message = f"Saving loop for track {progress.track}."
        if (queued := self.queued_track) is not None:
            return f"{message} Next take queued for track {queued}."
        return message

    def start(self, *, expected_focus: tuple[int, int] | None = None):
        focus = self._host.track_focus.snapshot()
        if expected_focus is not None and focus != expected_focus:
            raise ValueError("Focus changed. Check the target before recording.")
        index, _ = focus
        return self._request(index)

    def _request(self, index: int, generation: int | None = None):
        host = self._host
        track = host.engine.tracks[index]
        if generation is not None and (track is None or track.generation != generation):
            raise ValueError(f"Track {index + 1} changed; its queued take was canceled.")
        if track is None or track.source_type != "loop":
            raise ValueError(f"Focused track {index + 1} is not a loop track.")
        path = host.outputs.loop_capture_path(index)
        if path is None:
            raise ValueError(f"Loop track {index + 1} has no active input. Assign .in and open an audio output.")
        if self._take is not None:
            if (queued := self.queued_track) is not None:
                return f"Next take is already queued for track {queued}."
            self._queued = index, track.generation
            return f"Next take queued for track {index + 1}; the current take will finish all four bars."
        clock = host.timeline.clock_timeline()
        if not valid_loop_tempo(clock[0]):
            raise ValueError("Loop recording requires a clock tempo between 20 and 400 BPM")
        target = _Input(index, track.generation, path)
        self._progress = RecordingProgress(index + 1, "armed")
        message = self.status
        self._take = target, self._worker.submit(self._record, target, clock, self.directory)
        return message

    def _record(self, target: _Input, clock: tuple[float, float, float], directory: Path):
        native = require_native()
        rate, block = self._host.sample_rate, self._host.buffer_size
        bpm, beat, sampled_at = clock
        start = sampled_at + (4 - beat % 4) * 60 / bpm
        frames = round(_BEATS * 60 * rate / bpm)
        recorded_bpm = _BEATS * 60 * rate / frames
        directory.mkdir(parents=True, exist_ok=True)
        reader = native.CueBuffer(target.path, block, False)
        reader.begin_recording(max(0, round((start - time.monotonic()) * rate)))
        samples = np.empty((frames, 2), dtype=np.float32)
        position = 0
        bars_left = None
        deadline = start + _STALL_SECONDS
        interval = min(0.005, block / (2 * rate))
        while position < frames:
            if self._stop.is_set():
                return None
            count = reader.read_recording(samples[position:])
            if count:
                position += count
                # Count the partial bar as remaining, using delivered audio rather than wall time.
                remaining = (_BARS * (frames - position) + frames - 1) // frames
                if remaining and remaining != bars_left:
                    bars_left = remaining
                    self._progress = RecordingProgress(target.index + 1, "recording", bars_left)
                deadline = time.monotonic() + _STALL_SECONDS
            else:
                if time.monotonic() >= deadline:
                    raise RuntimeError("audio input stopped delivering samples")
                self._stop.wait(interval)

        self._progress = RecordingProgress(target.index + 1, "saving")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = directory / f"{stamp}-track-{target.index + 1}-{uuid4().hex}.wav"
        temporary = path.with_suffix(".part")
        try:
            native.save_loop(str(temporary), samples, rate, recorded_bpm)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return path, recorded_bpm

    def _publish(self, target: _Input, path: Path, bpm: float):
        track = self._host.engine.tracks[target.index]
        if track is None or track.generation != target.generation or track.source_type != "loop":
            return f"Saved {path.name} (track changed; not loaded)."
        try:
            entry = {**audio_entry(path), "loop_bpm": bpm}
            catalog = make_catalog(path.stem, [entry], loop_source=True, play=True, sync=True)
            self._host._replace_track("update_deck_catalog", target.index, catalog=catalog)
        except (RuntimeError, ValueError) as error:
            return f"Saved {path.name}, but playback could not start: {error}"
        return f"Track {target.index + 1} playing {path.name}."

    def poll(self):
        if self._take is not None and self._take[1].done():
            target, take = self._take
            self._take = None
            try:
                result = take.result()
                if result is not None:
                    self._status = self._publish(target, *result)
            except Exception as error:
                self._status = f"Track {target.index + 1} recording failed: {error}"
            self._progress = None
            logger.info("[Loop] %s", self._status)
            if self._queued is not None:
                queued, self._queued = self._queued, None
                self._start_from_button(*queued)
        try:
            index = self._midi.get_nowait()
        except Empty:
            return
        self._start_from_button(index)

    def _start_from_button(self, index: int, generation: int | None = None):
        try:
            logger.info("[Loop] %s", self._request(index, generation))
        except (RuntimeError, ValueError) as error:
            if self._take is None:
                self._status = str(error)
            logger.warning("[Loop] %s", error)

    def close(self):
        self._stop.set()
        self._worker.shutdown(wait=True, cancel_futures=True)
