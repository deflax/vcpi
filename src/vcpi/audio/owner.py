"""Output-owner dispatcher and spawned native-audio bootstrap."""

from __future__ import annotations

import json
import logging
import multiprocessing as mp
import os
import pickle
import signal
import threading
import time
from collections import deque

from vcpi.audio_state import apply_deck_status, capture_plugin, capture_state
from vcpi.deck_bank import encode_deck_message, encode_deck_update, validate_catalog
from vcpi.logging_setup import configure_logging, set_log_level
from vcpi.models import MIXER_EQ_BANDS, NUM_TRACKS, is_deck_track
from vcpi.native_output import native_output
from vcpi.state_transport import (
    NativeStateBudget, encode_native_message, receive_frame, send_frame, validate_native_message,
)

from .protocol import (
    CONTROL_LIMIT, INPUT_BARRIER_TIMEOUT, INPUT_CAPACITY, INPUT_LIMIT, LIFECYCLE_OPERATIONS,
    STATE_LIMIT, UPDATE_LIMIT, _encode,
)
from .track_protocol import MIDI_CAPACITY

logger = logging.getLogger(__name__)


class _OwnerCancelled(BaseException):
    """Unwind native ownership on deliberate control-process interruption."""


def _worker_failure_summary(message):
    # Failure text is an ordinary update, not a multipart deck snapshot.
    # Keep both the context and the underlying error when diagnostics are long.
    if message is not None and len(message) > 1024:
        return f"{message[:500]} … [truncated] … {message[-500:]}"
    return message


class _OwnerRuntime:
    """Output dispatcher; only native master/device edits quiesce the stream."""

    _parameter_log_quiet_seconds = 0.3

    def __init__(self, owner, control, inputs, updates, cancelled):
        from .backend import discover_devices

        self.owner = owner
        self.engine = owner.engine
        self.control = control
        self.inputs = inputs
        self.updates = updates
        self.epoch = 0
        self.cancelled = cancelled
        self.generations = [0] * NUM_TRACKS
        self.previous_tracks = [None] * NUM_TRACKS
        self.received_input = 0
        self.update_serial = 0
        self.devices = discover_devices()
        self.pending_parameters = deque()
        self._pending_deck_clocks = {}
        self._pending_toggles = []
        self._pending_parameter_logs = {}
        self._pending_deck_logs = {}
        self._track_input_paths = {}
        self.master_snapshots = []
        self._last_track_health = 0.0
        self._last_output_realtime = None
        try:
            import mido
        except ImportError:
            mido = None
        self.mido = mido

    def pending(self):
        # Stopped MIDI has its own bounded FIFO. Counting it here would
        # prevent receiving the inputs ordered before a restart or removal.
        return (self.engine.pending_control_count + len(self.engine._applied_updates)
                + len(self.pending_parameters) + len(self._pending_deck_clocks))

    def _flush_deck_clocks(self, through=None):
        # Dict order is sample order: each replacement moves the deck to the end.
        for index, event in tuple(self._pending_deck_clocks.items()):
            if through is not None and event[0] > through:
                break
            self.pending_parameters.append(self._pending_deck_clocks.pop(index))

    def _queue_track_parameter(self, event):
        # Clock samples are replaceable only until an ordered deck gesture.
        self._flush_deck_clocks()
        self.pending_parameters.append(event)

    def receive_input(self):
        sequence, kind, index, generation, payload = pickle.loads(
            self.inputs.recv_bytes(INPUT_LIMIT))
        if sequence != self.received_input + 1:
            raise RuntimeError("audio input sequence is discontinuous")
        self.received_input = sequence
        if index is not None:
            if not 0 <= index < NUM_TRACKS:
                raise ValueError("invalid audio input track")
            if generation != self.generations[index]:
                return  # Retired instrument: never deliver its events to a replacement.
        if kind == "midi":
            if self.mido is None:
                raise RuntimeError("mido not installed")
            self.engine.enqueue_midi(index, self.mido.Message.from_dict(payload),
                                     generation=generation)
        elif kind in ("parameter", "deck", "deck_select"):
            name, value, fx_index, token = payload
            if index is None:
                if token is not None:
                    effects = self.engine.master_effects
                    if (not isinstance(fx_index, int) or not 0 <= fx_index < len(effects)
                            or id(effects[fx_index]) != token):
                        return
                self.engine.enqueue_param_change(index, name, value, fx_index=fx_index)
            else:
                self._queue_track_parameter((sequence, index, generation, name, value,
                                             kind, fx_index, token))
        elif kind == "deck_clock":
            self._pending_deck_clocks.pop(index, None)
            self._pending_deck_clocks[index] = (
                sequence, index, generation, None, payload, "deck_clock", None, None)
        elif kind == "track":
            self.engine.enqueue_track_change(index, **payload)
            if "muted" in payload or "solo" in payload:
                self._pending_toggles.append(("toggle_result", index, generation, sequence, True))
        elif kind == "master_gain":
            self.engine.enqueue_master_gain(payload)
        elif kind == "cue":
            self.engine.set_cue(*payload, sequence=sequence)
            self.engine.refresh_health()
        else:
            raise ValueError(f"unknown audio input kind: {kind}")

    def _input_batch(self):
        # Each cue or non-adjacent mixer change can wait a whole period.
        # Yield to RPCs and worker deadlines even on slow device clocks.
        if not self.engine.running:
            return range(64)
        return range(max(1, min(64, int(1000 / self.engine.block_period_ms))))

    def await_inputs(self, sequence):
        # A worker wait can admit newer inputs. Only the prefix accepted before
        # this request belongs to its barrier, including already queued RPCs.
        deadline = time.monotonic() + max(INPUT_BARRIER_TIMEOUT, 2 * self.engine.block_period_ms / 1000)
        while True:
            self._flush_deck_clocks(through=sequence)
            if (self.received_input >= sequence
                    and (not self.pending_parameters or self.pending_parameters[0][0] > sequence)):
                break
            self.check_cancelled()
            if time.monotonic() >= deadline:
                # No native setter is in flight. Leave the remaining FIFO intact
                # and reject only this request, not the output owner.
                raise RuntimeError("audio input ordering barrier timed out")
            self.engine.apply_pending_controls()
            self.engine.refresh_health()
            self.send_updates()
            self.apply_track_parameters(through=sequence, deadline=deadline)
            if self.received_input >= sequence:
                continue
            if self.pending() >= INPUT_CAPACITY:
                time.sleep(0.001)
            elif self.inputs.poll(0.01):
                for _ in self._input_batch():
                    self.receive_input()
                    if (self.received_input >= sequence
                            or self.pending() >= INPUT_CAPACITY
                            or not self.inputs.poll()):
                        break
        # Receiving the final batch can satisfy the sequence check without
        # applying its mixer/master controls. Order RPC reads and acknowledgments
        # after those controls on both stopped and running streams.
        if self.engine.pending_control_count:
            self.engine.apply_pending_controls()
            self.send_updates()

    def send_updates(self):
        if self.engine.control_error is not None:
            raise RuntimeError(f"audio control failed: {self.engine.control_error}")
        pending = self.engine._applied_updates
        # Adjacent mixer writes coalesce. Acknowledge each press only after
        # the applied mixer state, including presses that cancel one another.
        if self._pending_toggles and not self.engine.pending_control_count:
            pending.extend(self._pending_toggles)
            self._pending_toggles.clear()
        while pending:
            batch = [pending.popleft() for _ in range(min(64, len(pending)))]
            batches = deque([batch])
            while batches:
                current = batches.popleft()
                serial = self.update_serial + 1
                try:
                    data = _encode(("updates", self.epoch, serial, current), UPDATE_LIMIT)
                except BufferError:
                    if len(current) == 1:
                        data = encode_deck_update(
                            ("updates", self.epoch, serial, current), UPDATE_LIMIT, STATE_LIMIT)
                    else:
                        middle = len(current) // 2
                        batches.appendleft(current[middle:])
                        batches.appendleft(current[:middle])
                        continue
                send_frame(self.updates, data, UPDATE_LIMIT)
                self._cache_master_updates(current)
                self.update_serial = serial

    def _cache_master_updates(self, updates):
        for update in updates:
            if update[0] != "parameter" or update[1] is not None:
                continue
            _, _, fx_index, name, actual, raw, display = update
            self._queue_parameter_log(None, fx_index, name, actual)
            if fx_index is None or not 0 <= fx_index < len(self.master_snapshots):
                continue
            plugin = self.master_snapshots[fx_index]
            plugin.values[name] = actual
            descriptor = plugin.parameters.get(name)
            if descriptor is not None:
                if raw is not None:
                    descriptor.raw_value = raw
                descriptor.string_value = str(actual) if display is None else display

    def _track_worker(self, index):
        if not isinstance(index, int) or not 0 <= index < NUM_TRACKS:
            raise ValueError("invalid track index")
        track = self.engine.tracks[index]
        if track is None:
            raise ValueError(f"track {index + 1} is empty")
        return track.render_owner

    def service_wait(self):
        self._service_inputs()
        self.send_updates()
        self.publish_track_health()

    def _service_inputs(self):
        """Keep MIDI and mixer controls moving while another track initializes."""
        self.check_cancelled()
        self.engine.apply_pending_controls()
        self.engine.refresh_health()
        for _ in self._input_batch():
            if self.pending() >= INPUT_CAPACITY or not self.inputs.poll():
                break
            self.receive_input()

    def check_cancelled(self):
        if self.cancelled.value:
            raise _OwnerCancelled


    def track_request(self, index, operation, **arguments):
        worker = self._track_worker(index)
        reply = worker.request(operation, wait_hook=self.service_wait, **arguments)
        track = self.engine.tracks[index]
        track.plugin = worker.track.plugin
        track.effects = worker.track.effects
        track.deck = worker.track.deck
        result = reply.get("result")
        deck = reply.get("deck")
        fx_index = arguments.get("fx_index")
        pending_deck_name = None
        if operation in ("set_parameter", "set_parameters"):
            values = (result["values"].items() if operation == "set_parameters"
                      else ((arguments["name"], result),))
            for name, actual in values:
                if deck is not None and fx_index is None and name in ("index", "seek"):
                    pending_deck_name = name
                else:
                    self._queue_parameter_log(index, fx_index, name, actual)
        elif (operation == "deck_command" and deck is not None
              and not (arguments.get("expected_song_id") is not None and result is False)):
            action = arguments["action"]
            if (action in ("seek", "rewind", "cue", "cue_jump")
                    or (action in ("jog", "phrase_next", "phrase_previous") and result is True)):
                pending_deck_name = "seek"
            elif action == "play_toggle":
                self._queue_parameter_log(index, None, "play", deck["play"])
            elif action == "loop_toggle":
                loop = deck["loop_state"] in ("armed", "looping", "resize queued")
                self._queue_parameter_log(index, None, "loop", loop)
            elif action in ("phase_reset", "phase_cycle") or (action == "jog" and result is None):
                self._queue_parameter_log(index, None, "phase_offset", deck["phase_offset"])
            elif action == "grid_cycle" and result is True:
                pending_deck_name = "grid_octave"
            elif action in ("cue_set", "cue_clear"):
                self._queue_parameter_log(index, None, "cue", deck["cue"] if action == "cue_set" else "cleared")
            elif action == "beat_jump" and result is True:
                self.engine._applied_updates.append(("deck_jump", index, self.generations[index], arguments["value"]))
            # Native compound controls publish their changed parameters (e.g.
            # both Sync and pitch on takeover); log exactly those applied values.
            for update in reply.get("updates", ()):
                if update[0] == "parameter":
                    self._queue_parameter_log(*update[1:5])
        for update in reply.get("updates", ()):
            # A large deck status can travel in a later frame. Never expose a
            # requested index as applied, even transiently between the frames.
            if (deck is not None and update[0] == "parameter"
                    and update[2] is None and update[3] == "index"):
                continue
            self.engine._applied_updates.append(update)
        if deck is not None:
            if pending_deck_name is not None:
                # Seek and selection acknowledge the request before the new audio commits.
                self._pending_deck_logs[index] = (deck["request_id"], pending_deck_name)
            self._observe_deck_log(index, deck)
            self.engine._applied_updates.append(
                ("deck", index, self.generations[index], deck))
        return result

    def apply_track_parameters(self, *, through=None, deadline=None):
        # A count alone doesn't bound a run of serial worker timeouts. Yield
        # to a waiting request, then drain only its prefix on a shared budget.
        self._flush_deck_clocks(through=through)
        count = min(64, len(self.pending_parameters))
        for _ in range(count):
            if through is not None and self.pending_parameters[0][0] > through:
                break
            if deadline is not None and time.monotonic() >= deadline:
                break
            if through is None and self.control is not None and self.control.poll():
                break
            sequence, index, generation, name, value, kind, fx_index, token = self.pending_parameters.popleft()
            if generation != self.generations[index]:
                continue
            applied = False
            try:
                track = self.engine.tracks[index]
                if track is None or track.render_owner.failure is not None:
                    continue
                # Lifecycle waits admit input before the new snapshot lands.
                # Check the playlist or insert identity here, not at receipt.
                if token is not None:
                    if fx_index is None:
                        if track.deck.get("bank_id") != token:
                            continue
                    elif (not isinstance(fx_index, int) or not 0 <= fx_index < len(track.effects)
                          or track.effects[fx_index].token != token):
                        continue
                if kind == "deck_select":
                    if not is_deck_track(track):
                        continue
                    slot, song_id = value
                    songs = track.deck["tracks"]
                    if slot > len(songs) or songs[slot - 1]["id"] != song_id:
                        # A sort may have published new slots while the MIDI
                        # event was queued. Still select the song it targeted.
                        slot = next((i for i, song in enumerate(songs, 1)
                                     if song["id"] == song_id), None)
                        if slot is None:
                            continue
                    value = slot
                if kind == "deck":
                    command_value, expected_song_id = value
                    result = self.track_request(index, "deck_command", action=name,
                                                value=command_value, expected_song_id=expected_song_id)
                    applied = result is not False
                    continue
                if kind == "deck_clock":
                    bpm, beat, sampled_at = value
                    self.track_request(index, "set_deck_clock",
                                       bpm=bpm, beat=beat, sampled_at=sampled_at)
                    continue
                self.track_request(index, "set_parameter", name=name, value=value,
                                   fx_index=fx_index)
                applied = True
            except (TimeoutError, BufferError):
                # Worker deadlines become TrackProcessError. A native output
                # failure from the wait hook must still reach owner supervision.
                raise
            except Exception as error:
                # The worker records terminal RPC failures itself. A rejected
                # control (e.g. arming a loop while paused) isn't a worker failure.
                logger.warning("track %d %s control failed: %s", index + 1, name or kind, error)
            finally:
                if kind in ("parameter", "deck_select") or (kind == "deck" and name == "phase_reset"):
                    self.engine._applied_updates.append(
                        ("control_result", index, generation, sequence, applied))
        self.send_updates()
        self._flush_parameter_logs()

    def _queue_parameter_log(self, index, fx_index, name, actual):
        generation = self.generations[index] if index is not None else None
        self._pending_parameter_logs[index, fx_index, name] = (
            generation, actual, time.monotonic() + self._parameter_log_quiet_seconds)

    def _observe_deck_log(self, index, status):
        pending = self._pending_deck_logs.get(index)
        if pending is None:
            return
        request_id, name = pending
        current_id = status["request_id"]
        if current_id < request_id or (current_id == request_id and status["loading"]):
            return
        del self._pending_deck_logs[index]
        if current_id == request_id and not status["error"]:
            if name == "index":
                actual = f"{status['index']} ({status['track_title']})"
            elif name == "grid_octave":
                actual = {0: "Auto", 1: "x2", -1: "x1/2"}[status[name]]
            else:
                actual = status["position"]
            self._queue_parameter_log(index, None, name, actual)

    def _flush_parameter_logs(self, *, force=False):
        now = time.monotonic()
        for (index, fx_index, name), (generation, actual, deadline) in tuple(
                self._pending_parameter_logs.items()):
            if index is not None and generation != self.generations[index]:
                del self._pending_parameter_logs[index, fx_index, name]
                continue
            if not force and now < deadline:
                continue
            target = "master" if index is None else f"track {index + 1}"
            if fx_index is not None:
                target += f" fx {fx_index + 1}"
            logger.info("%s %s -> %s", target, name, actual)
            del self._pending_parameter_logs[index, fx_index, name]

    def publish_track_health(self):
        now = time.monotonic()
        if now - self._last_track_health < 0.1:
            return
        self._last_track_health = now
        self.engine.refresh_health(include_peaks=True)
        realtime = self.engine.output_realtime
        if realtime != self._last_output_realtime:
            self._last_output_realtime = realtime
            self.engine._applied_updates.append(("output_realtime", realtime))
        for index, track in enumerate(self.engine.tracks):
            if track is None:
                continue
            worker = track.render_owner
            worker.poll_failure()
            status = worker.poll_deck_status() if is_deck_track(track) else None
            if worker.failure is not None and track.worker_failure is None:
                # Reaping several stalled workers can outlast the callback
                # watchdog even while the device is rendering normally.
                self.engine.refresh_health()
            if status is not None:
                apply_deck_status(track, status)
                self._observe_deck_log(index, status)
                self.engine._applied_updates.append(
                    ("deck", index, self.generations[index], status))
            fields = {"worker_pid": worker.pid,
                      "worker_failure": _worker_failure_summary(worker.failure),
                      "worker_misses": worker.misses,
                      "worker_realtime": worker.realtime,
                      "buffering_samples": self.engine.buffer_size}
            changed = {key: value for key, value in fields.items()
                       if getattr(track, key) != value}
            if changed:
                for key, value in changed.items():
                    setattr(track, key, value)
                self.engine._applied_updates.append(("track", index, changed))

    def snapshot(self, inspect_master=False, *, capture_native_state=False, replacement=None):
        self.engine.refresh_health()
        state = capture_state(
            self.owner, self.generations, self.epoch, self.devices,
            cached_master_effects=None if inspect_master else self.master_snapshots,
            capture_native_state=capture_native_state, replacement=replacement)
        if inspect_master:
            self.master_snapshots = state["master_effects"]
        return state

    def state_reply(self, result=None, *, state=None, capture_native_state=False, error=None):
        self.send_updates()
        if state is None:
            state = self.snapshot(capture_native_state=capture_native_state)
        else:
            # Plugin metadata was captured while quiescent; the resumed
            # stream can have a different hardware width or PortAudio index.
            state.update(self.audio_info())
        data = self._encode_state_reply(state, result, capture_native_state=capture_native_state,
                                        error=error)
        # Updates must never reference a snapshot rejected by the encoder.
        self.epoch = state["epoch"]
        return data

    def _encode_state_reply(self, state, result, *, capture_native_state=False, error=None):
        state["epoch"] = self.epoch + 1
        reply = {"ok": error is None, "result": result, "state": state,
                 "update_serial": self.update_serial}
        if error is not None:
            reply.update(error_type=type(error).__name__,
                         error=f"Master effect change applied; audio restart failed: {error}")
        return (encode_native_message(reply, STATE_LIMIT) if capture_native_state
                else _encode(reply, STATE_LIMIT))

    def _admit_state(self, state, result=None, *, reserve=0):
        try:
            reply = self._encode_state_reply(state, result)
        except BufferError as error:
            raise ValueError(f"combined audio state exceeds {STATE_LIMIT} bytes") from error
        if len(reply) + reserve > STATE_LIMIT:
            raise ValueError(f"combined audio state exceeds {STATE_LIMIT} bytes")
        return reply

    def shutdown_tracks(self):
        self._flush_parameter_logs(force=True)
        self.engine._flush_mixer_logs(force=True)
        for index, track in enumerate(self.engine.tracks):
            if track is not None and track.render_owner is not None:
                try:
                    self.engine.clear_track(index)
                    track.render_owner.shutdown()
                except Exception:
                    logger.exception("track worker shutdown failed")

    def refresh_generations(self):
        changed = set()
        for index, track in enumerate(self.engine.tracks):
            if track is not self.previous_tracks[index]:
                self.generations[index] += 1
                self._pending_deck_logs.pop(index, None)
                if track is not None:
                    track.generation = self.generations[index]
                self.previous_tracks[index] = track
                changed.add(index)
        if changed:
            # Inputs already queued for a retired instance must not play the
            # replacement when a stream starts/resumes after a lifecycle edit.
            self.engine._midi_queue = deque(
                (index, message) for index, message in self.engine._midi_queue
                if index not in changed)

    def audio_info(self):
        return {
            "backend_label": self.engine.backend_label,
            "audio_output_name": self.owner.audio_output_name,
            "audio_output_index": self.engine.output_index,
            "output_channels": self.engine.output_channels,
            "input_channels": self.engine.input_channels,
        }

    def diagnose(self):
        """Read native signal counters and cached mixer metadata without plugin IPC."""
        output = dict(self.engine.stats())
        output["master_gain"] = float(self.engine.master_gain)
        tracks = []
        for index, track in enumerate(self.engine.tracks):
            if track is None:
                continue
            worker = track.render_owner
            stats = dict(worker.transport.stats())
            stats.update({
                "index": index + 1,
                "name": track.name,
                "gain": float(track.gain),
                "trim_db": float(track.trim_db),
                "delay_ms": float(track.delay_ms),
                "eq_low": float(track.eq_low),
                "eq_mid": float(track.eq_mid),
                "eq_high": float(track.eq_high),
                "enabled": bool(track.enabled),
                "muted": bool(track.muted),
                "solo": bool(track.solo),
                "worker_failure": _worker_failure_summary(worker.failure),
                "generation": self.generations[index],
                "transport_path": worker.transport_path,
                "worker_pid": worker.pid,
            })
            tracks.append(stats)
        return {"output": output, "tracks": tracks}

    def benchmark(self, enabled=None):
        """Opt-in native counters only; never wait for a measurement window."""
        if enabled is not None:
            if type(enabled) is not bool:
                raise ValueError("timing enabled must be a boolean")
            transports = [track.render_owner.transport for track in self.engine.tracks
                          if track is not None]
            errors = []
            for transport in transports:
                try:
                    transport.set_timing_enabled(enabled)
                except Exception as exc:
                    errors.append(exc)
            if errors:
                if enabled:
                    # Roll back every transport, including a setter that failed
                    # after changing its shared flag.
                    for transport in transports:
                        try:
                            transport.set_timing_enabled(False)
                        except Exception:
                            logger.exception("benchmark timing rollback failed")
                raise RuntimeError(f"cannot set benchmark timing: {errors[0]}")
        snapshot = self.diagnose()
        snapshot["config"] = {
            "sample_rate": self.engine.sample_rate,
            "buffer_size": self.engine.buffer_size,
            "output_channels": self.engine.output_channels,
            "output_index": self.engine.output_index,
            "revision": self.engine.benchmark_revision,
            "owner_pid": os.getpid(),
        }
        return snapshot

    def _edit_catalog(self, operation, track_index, **arguments):
        worker = self._track_worker(track_index)
        track = self.engine.tracks[track_index]
        if not is_deck_track(track):
            raise ValueError(f"track {track_index + 1} is not a deck")
        # Freeze the unrelated state before asking the existing live deck to
        # commit. Mixer and MIDI inputs continue during preparation, but their
        # deltas (and fresh health) publish after this snapshot, on its epoch.
        self.send_updates()
        state = self.snapshot()
        record = state["tracks"][track_index]
        if operation == "update_deck_catalog":
            bank = json.loads(validate_catalog(arguments["catalog"]))
            record["path"] = bank["bank_path"]
            record["deck"] = {"tracks": bank["tracks"], "bank_id": bank["id"],
                              "bank_path": bank["bank_path"]}
            if arguments.get("name") is not None:
                record["name"] = arguments["name"]
        else:
            record["deck"] = {key: track.deck[key] for key in ("tracks", "bank_id", "bank_path")}

        # The catalog alone omits both native maps. Reserve a separate UTF-8
        # ID in each, and a full song (all scalar keys, optional cue/loop,
        # loop fields, BPM and pickle framing) even for unplayed entries.
        # Ordinary status including waveform and descriptors is independently
        # bounded by CONTROL_LIMIT. Plugin metadata repeats the bank ID in
        # name, descriptive name and identifier.
        deck = record["deck"]
        reserve = CONTROL_LIMIT + 3 * len(deck["bank_id"].encode())
        reserve += sum(384 + 2 * len(entry["id"].encode()) for entry in deck["tracks"])
        self._admit_state(state, len(deck["tracks"]), reserve=reserve)

        result = worker.request(operation, wait_hook=self._service_inputs, **arguments).get("result")
        if operation == "update_deck_catalog":
            self.engine.benchmark_revision += 1
        record.update(name=track.name, path=track.path, plugin=track.plugin, deck=track.deck)
        reply = self._encode_state_reply(state, result)
        self.epoch = state["epoch"]
        return reply

    def _load_track_plugin(self, operation, track_index, **arguments):
        worker = self._track_worker(track_index)
        reply = None

        def admit(plugin):
            nonlocal reply
            self.engine.apply_pending_controls()
            self.send_updates()
            state = self.snapshot()
            track = state["tracks"][track_index]
            if operation == "load_effect":
                track["effects"].append(plugin)
            elif (fx_index := arguments.get("fx_index")) is None:
                track["plugin"] = plugin
            else:
                track["effects"][fx_index] = plugin
            reply = self._admit_state(state, plugin if operation == "load_plugin_state" else None)

        worker.request(operation, wait_hook=self.service_wait, admit_plugin=admit, **arguments)
        self.epoch += 1
        return reply

    def _load_master_plugin(self, operation, arguments):
        state = self.snapshot(inspect_master=True)
        values, readers = {}, {}

        def admit(effect):
            # Do not publish the new list to the cache until native commit.
            plugin = capture_plugin(effect, values, readers)
            state["master_effects"] = self.master_snapshots.copy()
            if operation == "load_effect":
                state["master_effects"].append(plugin)
            else:
                state["master_effects"][arguments["fx_index"]] = plugin
            # Restart can change the device metadata or add an error.
            result = plugin if operation == "load_plugin_state" else None
            self._admit_state(state, result, reserve=CONTROL_LIMIT)
            return True

        load = self.engine.load_plugin_state if operation == "load_plugin_state" else self.owner.load_effect
        load(admit=admit, **arguments)
        self.engine.parameter_values.update(values)
        self.engine.parameter_readers.update(readers)
        self.master_snapshots = state["master_effects"]
        return state

    def _master_request(self, operation, arguments):
        # Only native master-bus inspection/chain edits still need the
        # entire device stopped. Track native work lives in its own child.
        capture = operation == "sync_state"
        state = result = None
        try:
            with self.engine.edit_effects():
                self.engine.apply_pending_controls()
                self.send_updates()
                if operation in {"load_effect", "load_plugin_state"}:
                    state = self._load_master_plugin(operation, arguments)
                else:
                    if not capture:
                        getattr(self.owner, operation)(**arguments)
                    state = self.snapshot(inspect_master=True, capture_native_state=capture)
        except Exception as error:
            if state is None or capture or self.engine.stream_error is not None:
                raise
            # The edit committed and only reopening the device failed.
            # The client installs this chain before surfacing the error.
            return self.state_reply(state=state, error=error)
        if operation == "load_plugin_state":
            result = state["master_effects"][arguments["fx_index"]]
        return self.state_reply(result, state=state, capture_native_state=capture)

    def _await_checkpoint_midi(self):
        # All tracks share one deadline. service_wait can admit newer events;
        # freeze the prefix before waiting, rather than waiting for an empty FIFO.
        pending = []
        for track in self.engine.tracks:
            if track is not None:
                transport = track.render_owner.transport
                stats = transport.stats()
                if stats["midi_consumed"] != stats["midi_sent"]:
                    pending.append((transport, stats["midi_sent"]))

        deadline = time.monotonic() + max(2.0, 3 * self.engine.block_period_ms / 1000)
        for transport, target in pending:
            while True:
                stats = transport.stats()
                if stats["failure"]:
                    raise RuntimeError(stats["failure"])
                # Both counters wrap at 32 bits. Only a positive distance
                # within the FIFO capacity can still be outstanding.
                if not 0 < (target - stats["midi_consumed"]) % (1 << 32) <= MIDI_CAPACITY:
                    break
                self.check_cancelled()
                if time.monotonic() >= deadline:
                    raise RuntimeError("MIDI state capture barrier timed out")
                self.service_wait()
                time.sleep(0.001)

    def execute(self, operation, arguments):
        if operation in LIFECYCLE_OPERATIONS or operation in {
            "start_audio", "stop_audio", "set_output_channels", "attach_output_buses", "load_plugin_state",
            "set_output_delays", "set_track_input",
        }:
            # Preserve evidence of stop/restart or replace/restore between samples.
            self.engine.benchmark_revision += 1
        if operation in {
            "restore_patch", "load_vcv", "load_vcv_patch",
            "load_pd", "load_pd_patch", "load_deck",
        }:
            from .track_client import TrackWorker

            index = arguments["track_index"]
            if not isinstance(index, int) or not 0 <= index < NUM_TRACKS:
                raise ValueError("invalid track index")
            preserve_mixer = operation == "load_deck" and arguments.pop("preserve_mixer", False)
            staged = TrackWorker(
                self.engine.sample_rate, self.engine.buffer_size, index,
                operation, arguments, wait_hook=self.service_wait)
            published = False
            try:
                staged.track.render_owner = staged
                staged.track.worker_pid = staged.pid
                staged.track.buffering_samples = self.engine.buffer_size
                staged.track.worker_realtime = staged.transport.stats()["realtime"]
                staged.track.midi_channels = {
                    channel for channel, target in self.engine.channel_map.items()
                    if target == index}
                if path := self._track_input_paths.get(index):
                    if staged.track.source_type in ("vcv", "pd") and staged.track.plugin.input_channels:
                        staged.request("attach_input", path=path, wait_hook=self.service_wait)
                # The last worker wait may have queued mixer edits. Apply them
                # before freezing the exact reply (including all other decks'
                # song maps, the result, generation, epoch and update serial).
                self.engine.apply_pending_controls()
                self.send_updates()
                if preserve_mixer:
                    previous = self.engine.tracks[index]
                    for field in ("gain", "trim_db", "delay_ms", "enabled", "muted", "solo", *MIXER_EQ_BANDS):
                        setattr(staged.track, field, getattr(previous, field))
                state = self.snapshot(replacement=(index, staged.track))
                reply = self._admit_state(state, staged.result)
                retired = self.engine.publish_track(index, staged.track)
                published = True
                self.refresh_generations()
                self.epoch = state["epoch"]
                if retired is not None:
                    retired.render_owner.shutdown()
                return reply
            finally:
                if not published:
                    staged.shutdown()
        if operation == "remove_instrument":
            index = arguments["track_index"]
            self._track_worker(index)
            retired = self.engine.clear_track(index)
            self.refresh_generations()
            retired.render_owner.shutdown()
            return self.state_reply()
        if operation in {"load_effect", "load_plugin_state"} and arguments.get("track_index") is not None:
            return self._load_track_plugin(operation, **arguments)
        if operation == "remove_effect" and arguments.get("track_index") is not None:
            index = arguments["track_index"]
            forwarded = {key: value for key, value in arguments.items() if key != "track_index"}
            self.track_request(index, operation, **forwarded)
            return self.state_reply()
        if operation in {"update_deck_catalog", "sort_deck"}:
            return self._edit_catalog(operation, **arguments)
        if operation == "sync_state":
            if self.engine.running:
                self.engine.flush_controls()
                self._await_checkpoint_midi()
            try:
                budget = NativeStateBudget()
                for index, track in enumerate(self.engine.tracks):
                    if track is not None:
                        self.track_request(index, "sync_state", state_limit=budget.remaining)
                        budget.add_plugin(track.plugin)
                        for effect in track.effects:
                            budget.add_plugin(effect)
                if not self.engine.master_effects:
                    return self.state_reply(capture_native_state=True)
                if self.engine.running:
                    self.engine.benchmark_revision += 1
                return self._master_request(operation, arguments)
            finally:
                # The worker and mixer share these metadata snapshots. Only
                # the encoded checkpoint needs the opaque chunks, even when
                # a later capture or aggregate validation fails.
                for track in self.engine.tracks:
                    if track is not None:
                        track.plugin.native_state = None
                        for effect in track.effects:
                            effect.native_state = None
                for effect in self.master_snapshots:
                    effect.native_state = None
        if operation in {"load_effect", "remove_effect", "load_plugin_state"}:
            return self._master_request(operation, arguments)
        if operation == "start_audio":
            self.engine.stop()
            self.engine.apply_pending_controls()
            self.send_updates()
            self.owner.start_audio(**arguments)
            result = None
        elif operation == "stop_audio":
            self.owner.stop_audio()
            self.engine.apply_pending_controls()
            result = None
        elif operation == "set_output_channels":
            result = self.engine.set_output_channels(**arguments)
        elif operation == "set_output_delays":
            result = self.engine.set_output_delays(**arguments)
        elif operation == "attach_cue":
            result = self.engine.attach_cue(**arguments)
        elif operation == "attach_output_buses":
            result = self.engine.attach_output_buses(**arguments)
        elif operation == "set_track_input":
            index, path = arguments["track_index"], arguments["path"]
            if type(index) is not int or not 0 <= index < NUM_TRACKS:
                raise ValueError("invalid track index")
            track = self.engine.tracks[index]
            if (track is not None and not track.worker_failure and track.source_type in ("vcv", "pd")
                    and track.plugin.input_channels):
                self.track_request(index, "attach_input", path=path)
            if path is None:
                self._track_input_paths.pop(index, None)
            else:
                self._track_input_paths[index] = path
            result = None
        elif operation == "set_parameter":
            index = arguments.get("track_index")
            if index is None:
                result = self.engine.set_parameter(**arguments)
            else:
                forwarded = {key: value for key, value in arguments.items() if key != "track_index"}
                result = self.track_request(index, operation, **forwarded)
        elif operation == "deck_command":
            result = self.track_request(arguments["track_index"], operation,
                                        action=arguments["action"],
                                        value=arguments.get("value", 0),
                                        expected_song_id=arguments.get("expected_song_id"))
        elif operation == "set_deck_clock":
            result = self.track_request(arguments["track_index"], operation,
                                        bpm=arguments["bpm"], beat=arguments["beat"],
                                        sampled_at=arguments["sampled_at"])
        elif operation == "set_parameters":
            index = arguments.get("track_index")
            if index is not None:
                forwarded = {key: value for key, value in arguments.items() if key != "track_index"}
                result = self.track_request(index, operation, **forwarded)
            else:
                if len(arguments["params"]) > 64:
                    raise ValueError("parameter batch exceeds 64 entries")
                values, errors = {}, {}
                for name, value in arguments["params"].items():
                    self.check_cancelled()
                    try:
                        values[name] = self.engine.set_parameter(
                            None, name, value, fx_index=arguments.get("fx_index"))
                    except (TimeoutError, BufferError):
                        raise
                    except Exception as error:
                        errors[name] = str(error)
                result = {"values": values, "errors": errors}
        elif operation == "set_track_state":
            self.engine.set_track_state(**arguments)
            result = None
        elif operation == "set_master_gain":
            self.engine.set_master_gain(**arguments)
            result = float(self.engine.master_gain)
        elif operation == "route":
            self.engine.route(**arguments)
            result = dict(self.engine.channel_map)
        elif operation == "unroute":
            self.engine.unroute(**arguments)
            result = dict(self.engine.channel_map)
        elif operation == "diagnose":
            result = self.diagnose()
        elif operation == "benchmark":
            result = self.benchmark(**arguments)
        elif operation == "set_log_level":
            result = set_log_level(**arguments)
            for track in self.engine.tracks:
                worker = track.render_owner if track is not None else None
                if worker is not None and worker.failure is None:
                    worker.request("set_log_level", wait_hook=self.service_wait, **arguments)
        elif operation == "shutdown":
            if self.engine.running:
                self.engine.flush_controls()
            else:
                self.engine.apply_pending_controls()
            self.send_updates()
            if self.engine.running:
                # Detaching the last soloed track would otherwise make the
                # remaining strips audible while their workers are retired.
                self.engine.stop()
            self.shutdown_tracks()
            self.previous_tracks = [None] * NUM_TRACKS
            self.owner.shutdown()
            result = None
        else:
            raise ValueError(f"unknown audio operation: {operation}")
        self.send_updates()
        reply = {"ok": True, "result": result, "update_serial": self.update_serial}
        if operation in {"start_audio", "stop_audio"}:
            reply["audio"] = self.audio_info()
        return _encode(reply, STATE_LIMIT)

    def run(self):
        state = self.snapshot(inspect_master=True)
        self.control.send_bytes(_encode({"ok": True, "state": state}, STATE_LIMIT))
        while True:
            self.check_cancelled()
            self.engine.apply_pending_controls()
            self.engine.refresh_health()
            self.send_updates()
            self.apply_track_parameters()
            self.publish_track_health()
            if self.control.poll():
                request = receive_frame(self.control, CONTROL_LIMIT, native_state=True)
                operation = request["operation"]
                if operation == "load_plugin_state":
                    validate_native_message(request, CONTROL_LIMIT)
                elif operation in {"load_deck", "update_deck_catalog"}:
                    encode_deck_message(request, CONTROL_LIMIT)
                else:
                    _encode(request, CONTROL_LIMIT)
                try:
                    self.await_inputs(request["after"])
                    reply = self.execute(operation, request["arguments"])
                except Exception as error:
                    fatal = (isinstance(error, (TimeoutError, BufferError))
                             or self.engine.control_error is not None
                             or self.engine.stream_error is not None)
                    failure = {"ok": False, "error": str(error),
                               "error_type": type(error).__name__, "fatal": fatal,
                               "update_serial": self.update_serial}
                    if not fatal and operation in {"start_audio", "stop_audio"}:
                        failure["audio"] = self.audio_info()
                    reply = _encode(failure, STATE_LIMIT)
                    self.control.send_bytes(reply)
                    if fatal:
                        # A hung native setter cannot be canceled safely. Exit
                        # its ownership process instead of allowing late writes.
                        os._exit(1)
                    continue
                else:
                    send_frame(self.control, reply, STATE_LIMIT)
                    if operation == "shutdown":
                        return
                finally:
                    # Do not keep a restore chunk or encoded checkpoint while idle.
                    request = reply = None
            for _ in self._input_batch():
                if self.pending() >= INPUT_CAPACITY or not self.inputs.poll():
                    break
                self.receive_input()
            # poll() releases the GIL; never spin while idle or compete with
            # rendering merely because a client is displaying diagnostics.
            self.control.poll(0.005)


def _watch_parent():
    # Native device and FX operations release the GIL but can block the main
    # thread indefinitely, including before readiness and during shutdown.
    parent = mp.parent_process()
    assert parent is not None
    parent.join()
    os._exit(1)


def _audio_owner(sample_rate, buffer_size, health, control, inputs, updates, cancelled,
                 output):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    threading.Thread(target=_watch_parent, name="vcpi-audio-parent", daemon=True).start()
    with native_output("audio", output):
        _run_audio_owner(sample_rate, buffer_size, health, control, inputs, updates,
                         cancelled)


def _run_audio_owner(sample_rate, buffer_size, health, control, inputs, updates, cancelled):
    owner = None
    configure_logging()
    try:
        from .plugin_host import PluginHost

        owner = PluginHost(sample_rate=sample_rate, buffer_size=buffer_size)
        owner.engine.health_buffer, signals = health
        owner.engine._native.set_shared_signals(signals)
        owner.engine.isolated_tracks = True
        owner.engine.refresh_health()
        runtime = _OwnerRuntime(owner, control, inputs, updates, cancelled)
        runtime.run()
    except _OwnerCancelled:
        pass  # Deliberate cancellation still runs normal native/finalizer teardown.
    except (EOFError, BrokenPipeError):
        pass  # Control process exited; release native resources on this main thread.
    except Exception as error:
        try:
            updates.send_bytes(_encode(("failure", str(error)), UPDATE_LIMIT))
            control.send_bytes(_encode({"ok": False, "error": str(error),
                                       "error_type": type(error).__name__, "fatal": True,
                                       "update_serial": 0}, STATE_LIMIT))
        except (EOFError, OSError):
            pass
    finally:
        if owner is not None:
            try:
                owner.engine.stop()
            finally:
                if "runtime" in locals():
                    runtime.shutdown_tracks()
                owner.shutdown()
        control.close()
        inputs.close()
        updates.close()
