"""vcpi core - the central coordinator for all subsystems."""

from __future__ import annotations

import logging
import importlib
import threading
import time
from pathlib import Path
from typing import Literal, Optional

from vcpi import deps
from vcpi.controllers.akai_midimix import MidiMixController
from vcpi.controllers.midi_input import MidiInputController
from vcpi.controllers.beatstep_pro import BeatStepProController
from vcpi.controllers.xone_k2 import XoneK2Controller
from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.outputs import OutputRouting
from vcpi.audio.protocol import AudioProcessError
from vcpi.link import LinkSync
from vcpi.timeline import MusicalTimeline
from vcpi.midi import list_midi_input_ports, list_midi_output_ports, resolve_midi_index
from vcpi.audio_state import TrackSnapshot
from vcpi.models import NUM_TRACKS, ScreenPages, TrackFocus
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
        self.midi_inputs: list[MidiInputController] = []
        self.preferred_beatstep_input: str | None = None
        self.preferred_xonek2_ports: dict[str, str | None] = {"input": None, "output": None}
        self._controller_check_at = 0.0
        self.controller_discovery_enabled = False
        self._controller_lock = threading.RLock()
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
            self.timeline = MusicalTimeline(self.link)
            self.timeline.on_clock_activity = lambda: pages.activity("overview")
            self.beatstep = BeatStepProController(
                self.engine, self.timeline, self.track_focus, self.screen_pages)
            self.midimix = MidiMixController(
                self.engine, self.track_focus, on_bank_change=lambda: pages.activity("mixer"))
            self.xonek2 = XoneK2Controller(self.engine, self.timeline, self.track_focus, pages, self.outputs.cue)
            self.engine.on_deck_jump = self.xonek2.flash_jump
            self.track_focus.add_listener(self.outputs.cue.follow_focus)
            self.track_focus.add_listener(self._follow_track_focus)
            self.engine.add_state_listener(self.midimix.refresh_leds)
            self.track_focus.add_listener(self.xonek2.refresh_leds)
            self.engine.add_state_listener(self.xonek2.refresh_leds)
            sequencer_module = importlib.import_module("vcpi.sequencer")
            self.sequencer = sequencer_module.Sequencer(self)
            self._deck_clock_thread = threading.Thread(
                target=self._run_deck_clock, name="vcpi-deck-clock", daemon=True)
            self._deck_clock_thread.start()
        except BaseException:
            self._shutdown = True
            self._close_resources()
            raise

    def _follow_track_focus(self):
        index, _ = self.track_focus.snapshot()
        track = self.engine.tracks[index]
        self.screen_pages.activity("decks" if track is not None and track.source_type == "deck" else "track")

    def _feed_deck_clock(self, bpm, beat, sampled_at):
        decks = [(index, track.generation)
                 for index, track in enumerate(self.engine.tracks)
                 if track is not None and track.source_type == "deck"]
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
                    self.xonek2.poll(beat)
                    next_controller_poll = now + 0.02
                # Push tempo steps promptly without streaming small MIDI clock
                # fluctuations on every tick. The periodic feed still carries phase.
                if now >= next_feed or last_bpm is None or abs(bpm - last_bpm) >= 0.25:
                    self._feed_deck_clock(bpm, beat, sampled_at)
                    last_bpm = bpm
                    next_feed = now + 0.1
                if now >= self._controller_check_at:
                    self._discover_beatstep()
                    self._check_xonek2_ports()
                    self._controller_check_at = now + 2.0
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

    @property
    def midi_input_names(self) -> list[str]:
        """Port names of all open MIDI inputs."""
        return [c.port_name for c in self.midi_inputs if c.port_name]

    @property
    def mixer_midi_name(self) -> Optional[str]:
        return self.midimix.input_port_name

    @property
    def mixer_midi_out_name(self) -> Optional[str]:
        return self.midimix.output_port_name

    @staticmethod
    def _midi_name(port, direction, restoring=False):
        names = list_midi_input_ports() if direction == "input" else list_midi_output_ports()
        return names[resolve_midi_index(names, port, direction, restoring=restoring)]

    # -- plugin management ---------------------------------------------------

    def _clear_deck_holds(self, *, track_index=None, channel=None):
        for controller in self.midi_inputs:
            controller.clear_deck_holds(track_index=track_index, channel=channel)
        if channel is None:
            self.beatstep.clear_deck_holds(track_index=track_index)
            self.xonek2.clear_deck_holds(track_index=track_index)

    def _loaded_track(self, track_index: int) -> TrackSnapshot:
        track = self.engine.tracks[track_index]
        if track is None:
            raise RuntimeError(f"Audio child did not publish track {track_index + 1}")
        return track

    def restore_patch(self, track_index: int, path: str, source_type: Literal["vcv", "pd"],
                      name: Optional[str] = None) -> TrackSnapshot:
        """Stage a Cardinal/Pd backend for restoration from a saved native chunk."""
        if source_type not in ("vcv", "pd"):
            raise ValueError(f"unsupported patch source kind: {source_type!r}")
        self._clear_deck_holds(track_index=track_index)
        self.engine.request("restore_patch", track_index=track_index, path=path,
                            source_type=source_type, name=name)
        return self._loaded_track(track_index)

    def load_deck(self, track_index: int, audio_path: str,
                  name: Optional[str] = None, *, bpm_hint=None,
                  sync_filter=True) -> TrackSnapshot:
        """Replace the playlist and its song memory, retaining mixer and inserts."""
        from uuid import uuid4
        from vcpi.deck_bank import AUDIO_SUFFIXES, audio_entry, make_catalog

        if not 0 <= track_index < NUM_TRACKS:
            raise ValueError(f"track must be 1-{NUM_TRACKS}")
        if type(sync_filter) is not bool:
            raise ValueError("deck sync_filter must be a boolean")
        path = Path(audio_path).expanduser().resolve()
        if path.is_dir():
            paths = sorted(
                (child for child in path.iterdir()
                 if child.suffix.lower() in AUDIO_SUFFIXES and child.is_file()),
                key=lambda child: child.name,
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
        track = self.engine.tracks[track_index]
        self._clear_deck_holds(track_index=track_index)
        if track is not None and track.source_type == "deck":
            self.engine.request("update_deck_catalog", track_index=track_index,
                                catalog=catalog, name=name)
        else:
            self.engine.request("load_deck", track_index=track_index, catalog=catalog,
                                name=name if name is not None else f"Deck {track_index + 1}")
        return self._loaded_track(track_index)

    def restore_deck(self, track_index: int, deck: dict,
                     name: Optional[str] = None) -> TrackSnapshot:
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
                               **{key: deck[key] for key in
                                  ("loop_bars", "loop_state", "active_loop_bars", "loop_start") if key in deck},
                               **settings)
        self._clear_deck_holds(track_index=track_index)
        self.engine.request("load_deck", track_index=track_index, catalog=catalog, name=name)
        return self._loaded_track(track_index)

    def remove_instrument(self, track_index: int) -> TrackSnapshot:
        """Remove an instrument, retaining the previous snapshot for callers."""
        if not 0 <= track_index < NUM_TRACKS:
            raise ValueError(f"track must be 1-{NUM_TRACKS}")
        track = self.engine.tracks[track_index]
        if track is None:
            raise ValueError(f"Track {track_index + 1} is already empty")
        self._clear_deck_holds(track_index=track_index)
        self.engine.request("remove_instrument", track_index=track_index)
        return track

    def load_effect(self, path: str, track_index: Optional[int] = None,
                    name: Optional[str] = None):
        self.engine.request("load_effect", path=path, track_index=track_index, name=name)

    def remove_effect(self, track_index: Optional[int], effect_index: int):
        self.engine.request("remove_effect", track_index=track_index, effect_index=effect_index)

    def load_vcv(self, track_index: int, vcv_path: str,
                 cardinal_path: Optional[str] = None,
                 name: Optional[str] = None) -> tuple[TrackSnapshot, str, str]:
        self._clear_deck_holds(track_index=track_index)
        result = self.engine.request(
            "load_vcv", track_index=track_index, vcv_path=vcv_path,
            cardinal_path=cardinal_path, name=name,
        )
        return self._loaded_track(track_index), result["patch_result"], result["cardinal_path"]

    def load_vcv_patch(self, track_index: int, patch_name: str,
                       cardinal_path: Optional[str] = None,
                       name: Optional[str] = None) -> tuple[TrackSnapshot, str, str, Path]:
        self._clear_deck_holds(track_index=track_index)
        result = self.engine.request(
            "load_vcv_patch", track_index=track_index, patch_name=patch_name,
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
        self._clear_deck_holds(track_index=track_index)
        result = self.engine.request(
            "load_pd", track_index=track_index, pd_path=pd_path,
            plugdata_path=plugdata_path, name=name,
        )
        return self._loaded_track(track_index), result["patch_result"], result["plugdata_path"]

    def load_pd_patch(self, track_index: int, patch_name: str,
                      plugdata_path: Optional[str] = None,
                      name: Optional[str] = None) -> tuple[TrackSnapshot, str, str, Path]:
        self._clear_deck_holds(track_index=track_index)
        result = self.engine.request(
            "load_pd_patch", track_index=track_index, patch_name=patch_name,
            plugdata_path=plugdata_path, name=name,
        )
        return (
            self._loaded_track(track_index), result["patch_result"],
            result["plugdata_path"], Path(result["patch_path"]),
        )

    # -- routing -------------------------------------------------------------

    def route(self, midi_channel: int, track_index: int):
        self._clear_deck_holds(channel=midi_channel)
        self.engine.route(midi_channel, track_index)

    def unroute(self, midi_channel: int):
        self._clear_deck_holds(channel=midi_channel)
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

    # -- MIDI controllers ----------------------------------------------------

    def open_midi_input(self, port: str, *, restoring=False) -> MidiInputController:
        """Add one uniquely named hardware input to the generic MIDI map."""
        with self._controller_lock:
            name = self._midi_name(port, "input", restoring)
            if name in self.midi_input_names:
                raise ValueError(f"Generic MIDI input {name!r} is already open")
            if self.beatstep.input_port_name == name:
                raise ValueError("BeatStep Pro input is already owned by its controller integration")
            if self.xonek2.input_port_name == name:
                raise ValueError("Xone:K2 input is already owned by its controller integration")
            ctrl = MidiInputController(self.engine)
            ctrl.open(name)
            self.midi_inputs.append(ctrl)
            logger.info("[MIDI IN] Opened: %s", name)
            return ctrl

    def close_midi_input(self, name: str):
        """Close a generic input by its active name even after it is unplugged."""
        with self._controller_lock:
            index = resolve_midi_index((ctrl.port_name for ctrl in self.midi_inputs), name, "input")
            ctrl = self.midi_inputs.pop(index)
            ctrl.close()
            logger.info("[MIDI IN] Closed: %s", name)

    def open_mixer_midi(self, port: str, *, restoring=False):
        name = self._midi_name(port, "input", restoring)
        self.midimix.open_input(name)
        logger.info("[MIDI Mix IN] Opened: %s", name)

    def open_mixer_midi_out(self, port: str, *, restoring=False):
        name = self._midi_name(port, "output", restoring)
        self.midimix.open_output(name)
        logger.info("[MIDI Mix OUT] Opened: %s", name)

    def open_virtual_mixer_midi_out(self, name: str = "vcpi-MIDI-Mix-LED"):
        port_name = self.midimix.open_virtual_output(name)
        logger.info("[MIDI Mix OUT] Opened virtual: %s", port_name)

    def refresh_mixer_leds(self, track_indices: Optional[list[int]] = None):
        self.midimix.refresh_leds(track_indices)

    def open_xonek2_midi(self, direction, port: str, *, restoring=False):
        with self._controller_lock:
            is_input = direction == "input"
            name = self._midi_name(port, direction, restoring)
            if is_input and (name in self.midi_input_names or
                             name in (self.beatstep.input_port_name, self.midimix.input_port_name)):
                raise ValueError("Close the existing MIDI input before opening Xone:K2")
            current = self.xonek2.input_port_name if is_input else self.xonek2.output_port_name
            if current != name:
                open_port = self.xonek2.open_input if is_input else self.xonek2.open_output
                open_port(name)
            self.preferred_xonek2_ports[direction] = name
            return name

    def close_xonek2_midi(self, direction):
        with self._controller_lock:
            close = self.xonek2.close_input if direction == "input" else self.xonek2.close_output
            close()
            self.preferred_xonek2_ports[direction] = None

    def _check_xonek2_ports(self):
        with self._controller_lock:
            for name, list_ports, close in (
                (self.xonek2.input_port_name, list_midi_input_ports, self.xonek2.close_input),
                (self.xonek2.output_port_name, list_midi_output_ports, self.xonek2.close_output),
            ):
                if name is None:
                    continue
                try:
                    ports = list_ports()
                except Exception:
                    continue  # The MIDI backend itself may be temporarily unavailable.
                if name not in ports:
                    close()

    def open_beatstep_midi(self, port: str, *, restoring=False):
        """Open the dedicated controller using one unambiguous endpoint name."""
        with self._controller_lock:
            self._open_beatstep_midi(self._midi_name(port, "input", restoring))

    def _open_beatstep_midi(self, name):
        if name in self.midi_input_names:
            raise ValueError("Close this generic MIDI input before opening BeatStep Pro")
        if name == self.xonek2.input_port_name:
            raise ValueError("Close the Xone:K2 input before opening BeatStep Pro")
        if self.beatstep.input_port_name != name:
            self.beatstep.open_input(name)
        self.preferred_beatstep_input = name
        logger.info("[BeatStep Pro] Opened: %s", name)

    def close_beatstep_midi(self):
        with self._controller_lock:
            self.preferred_beatstep_input = ""
            self.beatstep.close()

    def _discover_beatstep(self):
        """Reconnect the selected device, or identify one unambiguous USB device."""
        with self._controller_lock:
            self._discover_beatstep_locked()

    def _discover_beatstep_locked(self):
        if not self.controller_discovery_enabled:
            return
        if self.preferred_beatstep_input == "":
            return
        try:
            ports = list_midi_input_ports()
        except Exception:
            return  # MIDI can be unavailable on a headless machine.
        current = self.beatstep.input_port_name
        if current is not None:
            if current in ports:
                return
            self.beatstep.close()
        target = self.preferred_beatstep_input
        if target:
            try:
                name = ports[resolve_midi_index(ports, target, "input", restoring=True)]
            except ValueError:
                return
        else:
            matches = [name for name in ports if "beatstep" in name.lower().replace(" ", "")
                       and name not in self.midi_input_names]
            if len(matches) != 1:
                return
            name = matches[0]
        try:
            self._open_beatstep_midi(name)
        except Exception:
            logger.debug("[BeatStep Pro] Input not available", exc_info=True)


    # -- convenience ---------------------------------------------------------

    def send_note(self, track_index: int, note: int, velocity: int = 100,
                  duration: float = 0.3):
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
            self.engine.enqueue_midi(track_index, on, generation=generation)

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
            self._note_timers[timer] = (track_index, off, generation)
            timer.start()

    # -- audio / link --------------------------------------------------------

    def start_link(self, bpm: Optional[float] = None):
        if bpm is not None:
            self.timeline.bpm = bpm
        bpm_now, beat, sampled_at = self.timeline.clock_timeline()
        self.link.enable()
        if self.timeline.active_source == "internal":
            beat += (time.monotonic() - sampled_at) * bpm_now / 60.0
            self.link.seed(bpm_now, beat, self.timeline.running)
        self.screen_pages.activity("overview")
        logger.info("[Link] Enabled at %.1f BPM", self.link.bpm)

    def stop_link(self):
        self.link.disable()
        self.screen_pages.activity("overview")
        logger.info("[Link] Disabled")

    # -- session persistence -------------------------------------------------

    def save_session(self, path: Optional[str] = None):
        """Save current state to a JSON session file."""
        session_module = importlib.import_module("vcpi.sessions.persistence")
        p = Path(path) if path else self.session_path
        with self.outputs.transaction:
            if path is None and self._checkpoint_blocked:
                return
            session_module.save(self, p)

    def restore_session(self, path: Optional[str] = None, *,
                        start_audio: bool = True, skip_settings=()):
        """Restore a session; startup may defer audio and override saved settings."""
        session_module = importlib.import_module("vcpi.sessions.persistence")
        p = Path(path) if path else self.session_path
        with self.outputs.transaction:
            try:
                result = session_module.restore(self, p, start_audio=start_audio, skip_settings=skip_settings)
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
        outputs = getattr(self, "outputs", None)
        if outputs is not None:
            outputs.begin_shutdown()
            actions.insert(0, outputs.stop_recovery)
        focus = getattr(self, "track_focus", None)
        if focus is not None:
            actions.append(lambda: focus.remove_listener(self._follow_track_focus))
        if outputs is not None:
            cue = outputs.cue
            actions.extend((lambda: focus.remove_listener(cue.follow_focus), cue.stop))
        sequencer = getattr(self, "sequencer", None)
        if sequencer is not None:
            actions.append(sequencer.stop)
        midimix = getattr(self, "midimix", None)
        if midimix is not None:
            actions.append(lambda: self.engine.remove_state_listener(midimix.refresh_leds))
        actions.extend(ctrl.close for ctrl in self.midi_inputs)
        self.midi_inputs.clear()
        if midimix is not None:
            actions.append(midimix.close)
        beatstep = getattr(self, "beatstep", None)
        if beatstep is not None:
            actions.append(beatstep.close)
        xonek2 = getattr(self, "xonek2", None)
        if xonek2 is not None:
            actions.extend((lambda: focus.remove_listener(xonek2.refresh_leds),
                            lambda: self.engine.remove_state_listener(xonek2.refresh_leds),
                            xonek2.close_input, xonek2.close_output))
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
