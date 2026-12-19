"""vcpi core - the central coordinator for all subsystems."""

from __future__ import annotations

import logging
import importlib
import os
import threading
import time
from pathlib import Path
from typing import Literal, Optional

from vcpi import deps
from vcpi.midi_ports import MidiPorts
from vcpi.audio.client import RemoteAudioEngine, validate_track_index
from vcpi.audio.outputs import OutputRouting
from vcpi.audio.protocol import AudioProcessError
from vcpi.link import LinkSync
from vcpi.loop_recording import LoopRecorder
from vcpi.timeline import MusicalTimeline
from vcpi.audio_state import TrackSnapshot
from vcpi.models import NUM_TRACKS, ScreenPages, TrackFocus, is_deck_track
from vcpi.resources import configured_patches_root
from vcpi.sessions.restore import RestoreApplyError


logger = logging.getLogger(__name__)


class VcpiCore:
    def __init__(self, sample_rate: int = 44100, buffer_size: int = 512,
                 session_path: Optional[str] = None):
        self.sample_rate = sample_rate
        self.buffer_size = buffer_size
        session_module = importlib.import_module("vcpi.sessions.persistence")
        self.session_path = Path(session_path) if session_path else session_module.DEFAULT_SESSION_PATH
        self._checkpoint_blocked = False
        self.loaded_session_name: Optional[str] = None
        self.loaded_session_path: Optional[Path] = None
        self.patches_dir = configured_patches_root()
        self.track_focus = TrackFocus(on_reselect=self._follow_track_focus)
        self.screen_pages = pages = ScreenPages()
        self._shutdown_lock = threading.Lock()
        self._shutdown = False
        self._note_lock = threading.Lock()
        self._note_timers: dict[threading.Timer, tuple[int, object, int]] = {}
        self._deck_clock_stop = threading.Event()
        self._deck_clock_thread: threading.Thread | None = None
        self.engine = RemoteAudioEngine(sample_rate, buffer_size)
        try:
            self.outputs = OutputRouting(self.engine, self.track_focus)
            self.engine.on_control_activity = pages.activity
            self.link = LinkSync()
            self.link_requested = False
            self.timeline = MusicalTimeline(self.link)
            self.timeline.on_clock_activity = lambda: pages.activity("overview")
            self.loop_recorder = LoopRecorder(self)
            self.midi = MidiPorts(self.engine, self.timeline, self.track_focus, pages, self.outputs.cue,
                                  on_record=self.loop_recorder.request_from_midi)
            self.engine.on_deck_jump = self.midi.xonek2.flash_jump
            self.track_focus.add_listener(self.outputs.cue.follow_focus)
            self.track_focus.add_listener(self._follow_track_focus)
            self.engine.add_state_listener(self.midi.midimix.refresh_leds)
            self.track_focus.add_listener(self.midi.xonek2.refresh_leds)
            self.engine.add_state_listener(self.midi.xonek2.refresh_leds)
            sequencer_module = importlib.import_module("vcpi.sequencer")
            self.sequencer = sequencer_module.Sequencer(self)
            self._deck_clock_thread = threading.Thread(
                target=self._run_deck_clock, name="vcpi-deck-clock", daemon=True)
            self._deck_clock_thread.start()
            self.midi.start_monitor()
        except BaseException:
            self._shutdown = True
            self._close_resources()
            raise

    def _follow_track_focus(self):
        index, _ = self.track_focus.snapshot()
        track = self.engine.tracks[index]
        self.screen_pages.activity("decks" if is_deck_track(track) else "track")

    def _feed_deck_clock(self, bpm, beat, sampled_at):
        decks = [(index, track.generation)
                 for index, track in enumerate(self.engine.tracks)
                 if is_deck_track(track)]
        for index, generation in decks:
            if self._deck_clock_stop.is_set():
                return
            self.engine.enqueue_deck_clock(
                index, bpm, beat, sampled_at, generation=generation)

    def _run_deck_clock(self):
        failed = False
        next_feed = 0.0
        next_controller_poll = 0.0
        last_bpm = None
        while not self._deck_clock_stop.is_set():
            try:
                now = time.monotonic()
                bpm, beat, sampled_at = self.timeline.clock_timeline()
                if now >= next_controller_poll:
                    self.midi.xonek2.poll(beat)
                    next_controller_poll = now + 0.02
                # Push tempo steps promptly without streaming small MIDI clock
                # fluctuations on every tick. The periodic feed still carries phase.
                if now >= next_feed or last_bpm is None or abs(bpm - last_bpm) >= 0.25:
                    self._feed_deck_clock(bpm, beat, sampled_at)
                    last_bpm = bpm
                    next_feed = now + 0.1
                failed = False
            except Exception:
                if not failed:
                    logger.warning("[Timing] Timing service unavailable", exc_info=True)
                failed = True
            self._deck_clock_stop.wait(1.0 if failed else 0.01)

    def _stop_deck_clock(self):
        self._deck_clock_stop.set()
        thread = self._deck_clock_thread
        if thread is not None and thread.ident is not None:
            thread.join(timeout=1.0)

    @property
    def channel_map(self) -> dict[int, int]:
        return self.engine.channel_map

    # -- plugin management ---------------------------------------------------

    def _loaded_track(self, track_index: int) -> TrackSnapshot:
        track = self.engine.tracks[track_index]
        if track is None:
            raise RuntimeError(f"Audio child did not publish track {track_index + 1}")
        return track

    def _replace_track(self, operation, track_index, **arguments):
        if not 0 <= track_index < NUM_TRACKS:
            raise ValueError(f"track must be 1-{NUM_TRACKS}")
        previous = self.engine.tracks[track_index]
        result = self.engine.request(operation, track_index=track_index, **arguments)
        if previous is not None:
            # An in-place edit publishes before tag I/O finishes. Inputs may
            # already hold controls on the new playlist of the same worker.
            bank_id = previous.deck["bank_id"] if operation == "update_deck_catalog" else None
            self.midi.clear_track_holds(track_index, generation=previous.generation, bank_id=bank_id)
        return result

    def restore_patch(self, track_index: int, path: str, source_type: Literal["vcv", "pd"],
                      name: Optional[str] = None) -> TrackSnapshot:
        """Stage a Cardinal/Pd backend for restoration from a saved native chunk."""
        if source_type not in ("vcv", "pd"):
            raise ValueError(f"unsupported patch source kind: {source_type!r}")
        self._replace_track("restore_patch", track_index, path=path,
                            source_type=source_type, name=name)
        return self._loaded_track(track_index)

    def load_deck(self, track_index: int, audio_path: str,
                  name: Optional[str] = None, *, bpm_hint=None,
                  sync_filter=True) -> TrackSnapshot:
        """Load a single file or a directory playlist without prompting."""
        if not 0 <= track_index < NUM_TRACKS:
            raise ValueError(f"track must be 1-{NUM_TRACKS}")
        catalog, _ = self.prepare_deck_load(audio_path, bpm_hint=bpm_hint, sync_filter=sync_filter)
        return self.load_deck_catalog(track_index, catalog, name)

    @staticmethod
    def prepare_deck_load(audio_path: str, *, bpm_hint=None, sync_filter=True):
        """Validate the exact catalog before a directory load is confirmed."""
        from uuid import uuid4
        from vcpi.deck_bank import AUDIO_SUFFIXES, CATALOG_LIMIT, audio_entry, make_catalog

        if type(sync_filter) is not bool:
            raise ValueError("deck sync_filter must be a boolean")
        path = Path(audio_path).expanduser().resolve()
        directory = path.is_dir()
        if directory:
            def raise_scan_error(error):
                raise error

            paths = sorted(
                (candidate
                 for root, _, files in os.walk(path, onerror=raise_scan_error)
                 for filename in files
                 if Path(filename).suffix.lower() in AUDIO_SUFFIXES
                 and (candidate := Path(root) / filename).is_file()),
                key=str,
            )
            if not paths:
                raise ValueError(f"no supported deck audio files in directory: {path}")
        else:
            paths = [path]
        entries, seen = [], set()
        for candidate in paths:
            resolved = str(candidate.resolve())
            if resolved not in seen:
                entries.append(audio_entry(candidate))
                seen.add(resolved)
        if bpm_hint is not None:
            for entry in entries:
                entry["bpm_hint"] = bpm_hint
        catalog = make_catalog(uuid4().hex, entries, sync_filter=sync_filter)
        summary = None
        if directory:
            size = len(catalog.encode("utf-8"))
            summary = (f"  {str(path)!r}: {len(entries):,} audio files found recursively "
                       f"({size:,} of {CATALOG_LIMIT:,} playlist metadata bytes).")
        return catalog, summary

    def load_deck_catalog(self, track_index: int, catalog: str, name: str | None) -> TrackSnapshot:
        """Apply a prepared catalog without rescanning the source directory."""
        track = self.engine.tracks[track_index]
        previous_deck = track if track is not None and track.source_type == "deck" else None
        if previous_deck is not None and previous_deck.worker_failure is None:
            self._replace_track("update_deck_catalog", track_index, catalog=catalog, name=name)
        else:
            if name is None:
                name = previous_deck.name if previous_deck is not None else f"Deck {track_index + 1}"
            self._replace_track("load_deck", track_index, catalog=catalog, name=name,
                                preserve_mixer=previous_deck is not None)
        return self._loaded_track(track_index)

    def load_loop(self, track_index: int, name: str | None = None) -> TrackSnapshot:
        """Create a deck-backed loop track that waits silently for its first take."""
        from uuid import uuid4
        from vcpi.deck_bank import make_catalog

        catalog = make_catalog(uuid4().hex, [], loop_source=True)
        self._replace_track("load_deck", track_index, catalog=catalog, source_type="loop",
                            name=name if name is not None else f"Loop {track_index + 1}")
        return self._loaded_track(track_index)

    def restore_deck(self, track_index: int, deck: dict,
                     name: Optional[str] = None, *, source_type="deck") -> TrackSnapshot:
        """Restore a deck from its embedded playlist and durable song state."""
        from vcpi.deck_bank import make_catalog

        for key in ("bank_id", "track_id"):
            if not isinstance(deck.get(key), str) or not deck[key].strip():
                raise ValueError(f"deck {key} is required")
        if "tracks" not in deck:
            raise ValueError("deck tracks are required")
        settings = dict(track_id=deck["track_id"], cue=deck["cue"],
                        cue_set=deck.get("cue_set", False),
                        pitch=deck["pitch"], sync=deck["sync"],
                        grid_octave=deck.get("grid_octave", 0), pitch_base=deck.get("pitch_base", 1),
                        phase_offset=deck["phase_offset"], position=deck["position"],
                        play=deck["play"], song_states=deck["song_states"])
        catalog = make_catalog(deck["bank_id"], deck["tracks"],
                               bank_path=deck.get("bank_path"),
                               sync_filter=deck.get("sync_filter", True),
                               analyze_on_load=False,
                               loop_source=source_type == "loop",
                               **{key: deck[key] for key in
                                  ("loop_bars", "loop_state", "active_loop_bars", "loop_start") if key in deck},
                               **settings)
        arguments = {"source_type": "loop"} if source_type == "loop" else {}
        self._replace_track("load_deck", track_index, catalog=catalog, name=name, **arguments)
        return self._loaded_track(track_index)

    def remove_instrument(self, track_index: int) -> TrackSnapshot:
        """Remove an instrument, retaining the previous snapshot for callers."""
        if not 0 <= track_index < NUM_TRACKS:
            raise ValueError(f"track must be 1-{NUM_TRACKS}")
        track = self.engine.tracks[track_index]
        if track is None:
            raise ValueError(f"Track {track_index + 1} is already empty")
        self.midi.clear_track_holds(track_index, generation=track.generation)
        self.engine.request("remove_instrument", track_index=track_index)
        return track

    def load_effect(self, path: str, track_index: Optional[int] = None,
                    name: Optional[str] = None):
        self._edit_effect("load_effect", track_index, path=path, name=name)

    def remove_effect(self, track_index: Optional[int], effect_index: int):
        self._edit_effect("remove_effect", track_index, effect_index=effect_index)

    def _edit_effect(self, operation, track_index, **arguments):
        if track_index is None:
            # Master-chain edits stop and reopen the device inside the owner.
            # Recovery must see the final result, not the deliberate pause.
            with self.outputs.transaction:
                self.engine.request(operation, track_index=None, **arguments)
        else:
            self.engine.request(operation, track_index=track_index, **arguments)

    def load_vcv(self, track_index: int, vcv_path: str,
                 cardinal_path: Optional[str] = None,
                 name: Optional[str] = None) -> tuple[TrackSnapshot, str, str]:
        result = self._replace_track(
            "load_vcv", track_index, vcv_path=vcv_path,
            cardinal_path=cardinal_path, name=name,
        )
        return self._loaded_track(track_index), result["patch_result"], result["cardinal_path"]

    def load_vcv_patch(self, track_index: int, patch_name: str,
                       cardinal_path: Optional[str] = None,
                       name: Optional[str] = None) -> tuple[TrackSnapshot, str, str, Path]:
        result = self._replace_track(
            "load_vcv_patch", track_index, patch_name=patch_name,
            cardinal_path=cardinal_path, name=name,
        )
        return (
            self._loaded_track(track_index), result["patch_result"],
            result["cardinal_path"], Path(result["patch_path"]),
        )

    def load_pd(self, track_index: int, pd_path: str,
                plugdata_path: Optional[str] = None,
                name: Optional[str] = None) -> tuple[TrackSnapshot, str, str]:
        """Stage a plugdata patch and publish only after successful import."""
        result = self._replace_track(
            "load_pd", track_index, pd_path=pd_path,
            plugdata_path=plugdata_path, name=name,
        )
        return self._loaded_track(track_index), result["patch_result"], result["plugdata_path"]

    def load_pd_patch(self, track_index: int, patch_name: str,
                      plugdata_path: Optional[str] = None,
                      name: Optional[str] = None) -> tuple[TrackSnapshot, str, str, Path]:
        result = self._replace_track(
            "load_pd_patch", track_index, patch_name=patch_name,
            plugdata_path=plugdata_path, name=name,
        )
        return (
            self._loaded_track(track_index), result["patch_result"],
            result["plugdata_path"], Path(result["patch_path"]),
        )

    # -- routing -------------------------------------------------------------

    def route(self, midi_channel: int, track_index: int):
        with self.midi.route_change(midi_channel):
            self.engine.route(midi_channel, track_index)

    def unroute(self, midi_channel: int):
        with self.midi.route_change(midi_channel):
            self.engine.unroute(midi_channel)

    def set_track_midi_channels(self, track_index: int, channels: set[int]):
        """Replace a track's generic MIDI channels without taking another track's routes."""
        routes = self.channel_map
        for channel in sorted(channels):
            owner = routes.get(channel)
            if owner is not None and owner != track_index:
                raise ValueError(f"MIDI channel {channel + 1} is already assigned to track {owner + 1}")
        existing = {channel for channel, owner in routes.items() if owner == track_index}
        for channel in sorted(existing - channels):
            self.unroute(channel)
        for channel in sorted(channels - existing):
            self.route(channel, track_index)

    # -- convenience ---------------------------------------------------------

    def send_note(self, track_index: int, note: int, velocity: int = 100,
                  duration: float = 0.3):
        validate_track_index(track_index)
        if not 0 < duration <= threading.TIMEOUT_MAX:
            raise ValueError("note duration is outside the system timer range")
        if not deps.HAS_MIDO or deps.mido is None:
            return
        note = max(0, min(127, note))
        velocity = max(0, min(127, velocity))
        on = deps.mido.Message("note_on", note=note, velocity=velocity)
        off = deps.mido.Message("note_off", note=note)
        with self._note_lock:
            if self._shutdown:
                return
            track = self.engine.tracks[track_index]
            if track is None:
                return
            generation = track.generation

            def finish_note():
                with self._note_lock:
                    if self._shutdown:
                        return
                    pending = self._note_timers.pop(timer, None)
                    if pending is None:
                        return
                    current = self.engine.tracks[track_index]
                    if current is not None and current.generation == generation:
                        self.engine.enqueue_midi(track_index, off, generation=generation)

            timer = threading.Timer(duration, finish_note)
            timer.daemon = True
            # The callback needs this lock, so it cannot deliver an early
            # note-off before the note-on has been queued.
            timer.start()
            self._note_timers[timer] = (track_index, off, generation)
            try:
                self.engine.enqueue_midi(track_index, on, generation=generation)
            except BaseException:
                del self._note_timers[timer]
                timer.cancel()
                raise

    # -- audio / link --------------------------------------------------------

    def start_link(self, bpm: Optional[float] = None):
        if bpm is not None:
            self.timeline.bpm = bpm
        # A failed connection is retryable on next startup, not an explicit cut.
        self.link_requested = True
        self.link.enable(sample_local=self.timeline.link_seed)
        self.screen_pages.activity("overview")
        logger.info("[Link] Enabled at %.1f BPM", self.link.bpm)

    def stop_link(self):
        self.link.disable()
        self.link_requested = False
        self.screen_pages.activity("overview")
        logger.info("[Link] Disabled")

    # -- session persistence -------------------------------------------------

    def save_session(self, path: Optional[str] = None, *, expected_revision=...):
        """Save current state to a JSON session file."""
        session_module = importlib.import_module("vcpi.sessions.persistence")
        p = Path(path) if path else self.session_path
        with self.outputs.transaction:
            if path is None and self._checkpoint_blocked:
                return
            session_module.save(self, p, expected_revision=expected_revision)

    def restore_session(self, path: Optional[str] = None, *,
                        start_audio: bool = True, skip_settings=(), expected_revision=...):
        """Restore a session; startup may defer audio and override saved settings."""
        session_module = importlib.import_module("vcpi.sessions.persistence")
        p = Path(path) if path else self.session_path
        with self.outputs.transaction:
            try:
                result = session_module.restore(self, p, start_audio=start_audio, skip_settings=skip_settings,
                                                expected_revision=expected_revision)
            except BaseException as exc:
                if path is None or isinstance(exc, RestoreApplyError) or not isinstance(exc, Exception):
                    self._block_checkpoint()
                raise
            if result is not None:
                if result.errors:
                    self._block_checkpoint()
                else:
                    self._checkpoint_blocked = False
            return result

    def _block_checkpoint(self):
        if not self._checkpoint_blocked:
            self._checkpoint_blocked = True
            logger.warning("[Session] Automatic saves disabled to preserve %s", self.session_path)

    # -- shutdown ------------------------------------------------------------

    def _cancel_note_timers(self):
        with self._note_lock:
            pending = list(self._note_timers.items())
            self._note_timers.clear()
        for timer, _ in pending:
            timer.cancel()
        for timer, (track_index, off, generation) in pending:
            timer.join()
            track = self.engine.tracks[track_index]
            if track is not None and track.generation == generation:
                try:
                    self.engine.enqueue_midi(track_index, off, generation=generation)
                except Exception:
                    logger.exception("[Host] Failed sending final note-off")

    def _close_resources(self):
        """Try every cleanup even when another subsystem has failed."""
        actions = [self._stop_deck_clock, self._cancel_note_timers]
        recorder = getattr(self, "loop_recorder", None)
        if recorder is not None:
            actions.append(recorder.close)
        outputs = getattr(self, "outputs", None)
        if outputs is not None:
            outputs.begin_shutdown()
            actions.insert(0, outputs.stop_recovery)
        focus = getattr(self, "track_focus", None)
        if focus is not None:
            actions.append(lambda: focus.remove_listener(self._follow_track_focus))
        if outputs is not None:
            cue = outputs.cue
            actions.extend((lambda: focus.remove_listener(cue.follow_focus), cue.stop, outputs.close_devices))
        sequencer = getattr(self, "sequencer", None)
        if sequencer is not None:
            actions.append(sequencer.stop)
        midi = getattr(self, "midi", None)
        if midi is not None:
            actions.extend((lambda: self.engine.remove_state_listener(midi.midimix.refresh_leds),
                            lambda: focus.remove_listener(midi.xonek2.refresh_leds),
                            lambda: self.engine.remove_state_listener(midi.xonek2.refresh_leds),
                            midi.close))
        link = getattr(self, "link", None)
        if link is not None:
            actions.append(link.disable)
        actions.append(self.engine.shutdown)
        first_error = None
        for action in actions:
            try:
                action()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
                logger.exception("[Host] Cleanup failed")
        return first_error

    def shutdown(self, *, save: bool = True):
        """Release all resources, optionally saving a fully initialized session."""
        with self._shutdown_lock:
            with self.outputs.transaction:
                if self._shutdown:
                    return
                self._shutdown = True
                self.outputs.begin_shutdown()
            save_error = None
            if save:
                try:
                    self.save_session()
                except AudioProcessError as exc:
                    if self.engine.failure is None:
                        save_error = exc
                    else:
                        logger.warning(
                            "[Host] Skipping shutdown session save; preserving %s: %s",
                            self.session_path, exc,
                        )
                except BaseException as exc:
                    save_error = exc
            cleanup_error = self._close_resources()
            logger.info("[Host] Shutdown complete")
            if save_error is not None:
                raise save_error
            if cleanup_error is not None:
                raise cleanup_error
