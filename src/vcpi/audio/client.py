"""Control-process audio facade with cached state and bounded RPCs."""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from functools import cached_property
from itertools import islice
from multiprocessing.connection import wait as wait_connections
from weakref import WeakValueDictionary

from vcpi.audio_state import TrackSnapshot, apply_deck_status, detach_native_state, hydrate_tracks
from vcpi.deck_bank import encode_deck_message, read_song_labels
from vcpi.models import MIXER_EQ_BANDS, NUM_TRACKS, SourceControl
from vcpi.native_output import output_destination
from vcpi.state_transport import (
    encode_native_message, receive_frame, validate_native_state,
)

from .owner import _audio_owner
from .protocol import (
    AudioProcessError, CALLBACK_STALL_TIMEOUT, CONTROL_LIMIT, CUE_PEAKS_OFFSET, FrameExchange,
    HEALTH_SIZE, INPUT_CAPACITY, INPUT_LIMIT, MASTER_PEAK_INDEX, OWNER_SHUTDOWN_TIMEOUT,
    OWNER_STARTUP_TIMEOUT, REMOTE_ERRORS, SILENT_TRACK_PEAKS, STATE_LIMIT, TRACK_PEAKS_OFFSET,
    UPDATE_LIMIT, _encode, owner_timeout,
)

logger = logging.getLogger(__name__)
_MIXER_FIELDS = frozenset(("gain", "trim_db", "delay_ms", "muted", "solo", *MIXER_EQ_BANDS))


def validate_track_index(index):
    if type(index) is not int or not 0 <= index < NUM_TRACKS:
        raise ValueError(f"track index must be 0-{NUM_TRACKS - 1}")


class _ControlReceipt:
    """Local result of one queued control, not a prediction of cached state."""

    applied: bool | None = None


class RemoteAudioEngine:
    """Control-process facade: local snapshots, bounded inputs, explicit RPCs."""

    on_control_activity: Callable[[str, int | None, SourceControl | None], None] | None = None
    on_deck_jump: Callable[[int, int, float], None] | None = None

    def __init__(self, sample_rate=44100, buffer_size=512):
        self.sample_rate = sample_rate
        self.buffer_size = buffer_size
        self.output_channels = 0
        self.input_channels = 0
        self.tracks: list[TrackSnapshot | None] = [None] * NUM_TRACKS
        self.master_effects = []
        self.master_gain = 1.0
        self.channel_map = {}
        self.backend_label = "not opened"
        self.output_realtime = {}
        self.audio_output_name = None
        self.audio_output_index = None
        self.audio_devices = []
        self.native_dependencies = {}
        self.render_workers = min(os.cpu_count() or 2, NUM_TRACKS)
        self._epoch = -1
        self._failure = None
        self._ready = False
        self._closing = False
        self._closed = False
        self._rpc_lock = threading.Lock()
        self._input_lock = threading.Lock()
        self._state_condition = threading.Condition()
        self._state_listeners = []
        self._events = queue.Queue(maxsize=INPUT_CAPACITY)
        self._last_input = 0
        self._received_update = 0
        self._threads = []
        context = mp.get_context("spawn")
        self._health = context.RawArray("d", HEALTH_SIZE)
        # Native callback progress and the first still-valid cue input sequence.
        self._signals = context.RawArray("Q", 2)
        self._cancelled = context.RawValue("b", 0)
        self._health[8] = buffer_size / sample_rate * 1000
        self._control, child_control = context.Pipe(duplex=True)
        child_inputs, self._input_writer = context.Pipe(duplex=False)
        self._control_io = FrameExchange(self._control, CONTROL_LIMIT, STATE_LIMIT,
                                         "vcpi-audio-control")
        self._updates, child_updates = context.Pipe(duplex=False)
        self._process = context.Process(
            target=_audio_owner,
            args=(sample_rate, buffer_size, (self._health, self._signals), child_control, child_inputs,
                  child_updates, self._cancelled, output_destination()),
            name="vcpi-audio-owner", daemon=False,
        )
        try:
            self._process.start()
            child_control.close()
            child_inputs.close()
            child_updates.close()
            self._control_io.start()
            self._threads.append(self._control_io)
            ready = self._transfer(None, "startup", time.monotonic() + OWNER_STARTUP_TIMEOUT)
            if not ready.get("ok"):
                raise AudioProcessError(ready.get("error", "audio owner startup failed"))
            self._apply_state(ready["state"])
            self._ready = True
            for name, target in (("vcpi-audio-state", self._read_updates),
                                 ("vcpi-audio-input", self._send_inputs),
                                 ("vcpi-audio-watch", self._watch_owner)):
                thread = threading.Thread(target=target, name=name, daemon=True)
                self._threads.append(thread)
                thread.start()
        except BaseException:
            child_control.close()
            child_inputs.close()
            child_updates.close()
            self._cancelled.value = 1
            self.shutdown()
            raise

    @property
    def owner_pid(self):
        return self._process.pid

    @property
    def failure(self):
        if not self._closing and self._process.exitcode is not None and self._failure is None:
            self._fail(f"audio owner exited (code {self._process.exitcode})")
        return self._failure

    @property
    def running(self):
        return not self._closed and self.failure is None and bool(self._health[0])

    @property
    def render_tracks(self):
        return int(self._health[1]) if self.running else 0

    @property
    def track_peaks(self):
        """Latest post-fader linear peaks, indexed by track; no owner request."""
        if self._closing or not self.running:
            return SILENT_TRACK_PEAKS
        return self._health[TRACK_PEAKS_OFFSET:CUE_PEAKS_OFFSET]

    def track_peak(self, index):
        """Read one post-fader linear peak without copying the meter bank."""
        validate_track_index(index)
        if self._closing or not self.running:
            return 0.0
        return self._health[TRACK_PEAKS_OFFSET + index]

    @property
    def master_peak(self):
        """Latest pre-clamp master peak from the shared meter cache."""
        if self._closing or not self.running:
            return 0.0
        return self._health[MASTER_PEAK_INDEX]

    @property
    def underruns(self):
        return int(self._health[2])

    @property
    def render_errors(self):
        return int(self._health[3])

    @property
    def callback_count(self):
        return int(self._health[4])

    @property
    def last_callback_ms(self):
        return float(self._health[5])

    @property
    def peak_callback_ms(self):
        return float(self._health[6])

    @property
    def deadline_misses(self):
        return int(self._health[7])

    @property
    def block_period_ms(self):
        return float(self._health[8])

    def _check_owner(self, allow_closing=False):
        if self._closed or (self._closing and not allow_closing):
            raise AudioProcessError("audio owner is shut down")
        failure = self.failure
        if failure is not None:
            raise AudioProcessError(failure)

    def _fail(self, message, terminate=False):
        with self._state_condition:
            if self._failure is None:
                self._failure = message
                logger.error("[Audio owner] %s", message)
            self._state_condition.notify_all()
        if terminate and self._process.pid is not None and self._process.is_alive():
            self._process.terminate()

    def _cancel_operation(self, operation):
        # Do not kill the semaphore-owning process before it can retire tracks.
        # The terminal flag still forbids consuming a late reply as another RPC.
        self._cancelled.value = 1
        with self._state_condition:
            if self._failure is None:
                self._failure = f"audio operation '{operation}' interrupted"
                logger.info("[Audio owner] %s; closing native owners", self._failure)
            self._state_condition.notify_all()


    def add_state_listener(self, callback):
        with self._state_condition:
            self._state_listeners.append(callback)

    def remove_state_listener(self, callback):
        with self._state_condition:
            if callback in self._state_listeners:
                self._state_listeners.remove(callback)

    def _notify(self, indices):
        with self._state_condition:
            listeners = tuple(self._state_listeners)
        for listener in listeners:
            try:
                listener(indices)
            except Exception:
                logger.exception("audio state listener failed")

    def _apply_state(self, state, *, loaded_deck=None):
        tracks = hydrate_tracks(state["tracks"])
        with self._state_condition:
            for index, (track, previous) in enumerate(zip(tracks, self.tracks)):
                if (index != loaded_deck and track is not None and track.source_type == "deck"
                        and previous is not None and track.generation == previous.generation
                        and "song_labels" in previous.deck):
                    track.deck["song_labels"] = previous.deck["song_labels"]
            self._epoch = state["epoch"]
            self.tracks = tracks
            self.master_effects = state["master_effects"]
            for name in ("master_gain", "channel_map", "backend_label", "audio_output_name",
                         "audio_output_index", "output_realtime", "output_channels", "input_channels", "render_workers",
                         "audio_devices", "native_dependencies"):
                setattr(self, name, state[name])
            self._state_condition.notify_all()
        if loaded_deck is not None:
            # Keep tag I/O off the audio owners and out of the state lock.
            # Publish the applied state first so incoming transport updates are not lost.
            deck = tracks[loaded_deck].deck
            labels = read_song_labels(deck["tracks"])
            with self._state_condition:
                deck["song_labels"] = labels
        self._notify(None)

    def _plugin(self, index, fx_index):
        if index is None:
            return self.master_effects[fx_index] if 0 <= fx_index < len(self.master_effects) else None
        track = self.tracks[index]
        if track is None:
            return None
        if fx_index is None:
            return track.plugin
        return track.effects[fx_index] if 0 <= fx_index < len(track.effects) else None

    def _apply_updates(self, epoch, serial, updates):
        changed_tracks = set()
        notify_jump = self.on_deck_jump
        jumps = None
        with self._state_condition:
            if epoch > self._epoch:
                # Snapshots travel on the control pipe. Hold this complete
                # batch on the sole update reader until its snapshot lands;
                # the pipe bounds the backlog and preserves serial order.
                self._state_condition.wait_for(
                    lambda: epoch <= self._epoch or self._closed or self._failure is not None)
                if self._closed or self._failure is not None:
                    return
            for update in updates:
                kind = update[0]
                if kind in ("control_result", "toggle_result"):
                    # A newer snapshot subsumes state, not the outcome of an
                    # individual input. Sequences are unique for this owner.
                    _, index, generation, sequence, applied = update
                    receipt = self._receipts.pop(sequence, None)
                    if receipt is not None:
                        track = self.tracks[index]
                        receipt.applied = applied and track is not None and track.generation == generation
                        if kind == "toggle_result":
                            changed_tracks.add(index)
                elif kind == "deck_jump" and notify_jump is not None:
                    # Superseding state does not supersede feedback for the same deck.
                    _, index, generation, _ = update
                    track = self.tracks[index]
                    if track is not None and track.generation == generation:
                        if jumps is None:
                            jumps = []
                        jumps.append(update)
                elif epoch == self._epoch:
                    if kind == "parameter":
                        _, index, fx_index, name, value, raw, display = update
                        plugin = self._plugin(index, fx_index)
                        if plugin is not None:
                            plugin.values[name] = value
                            descriptor = plugin.parameters.get(name)
                            if descriptor is not None:
                                if raw is not None:
                                    descriptor.raw_value = raw
                                descriptor.string_value = str(value) if display is None else display
                    elif kind == "deck":
                        _, index, generation, status = update
                        track = self.tracks[index]
                        if track is not None and track.generation == generation:
                            apply_deck_status(track, status)
                            changed_tracks.add(index)
                    elif kind == "track":
                        _, index, fields = update
                        track = self.tracks[index]
                        if track is not None:
                            for name, value in fields.items():
                                setattr(track, name, value)
                            changed_tracks.add(index)
                    elif kind == "master_gain":
                        self.master_gain = update[1]
                    elif kind == "output_realtime":
                        self.output_realtime = update[1]
            self._received_update = serial
            self._state_condition.notify_all()
        if changed_tracks:
            self._notify(sorted(changed_tracks))
        if notify_jump is not None and jumps is not None:
            for _, index, generation, beats in jumps:
                try:
                    notify_jump(index, generation, beats)
                except Exception:
                    logger.exception("deck jump feedback failed")

    def _read_updates(self):
        try:
            while True:
                message = receive_frame(self._updates, UPDATE_LIMIT, native_state=True)
                if message[0] == "failure":
                    self._fail(f"audio owner failed: {message[1]}", terminate=True)
                    return
                _, epoch, serial, updates = message
                self._apply_updates(epoch, serial, updates)
        except Exception as error:
            if not self._closing:
                self._fail(f"audio state channel closed: {error}", terminate=True)

    def _send_inputs(self):
        try:
            # The shutdown RPC still waits for all accepted input.
            while not self._closed:
                try:
                    message = self._events.get(timeout=0.1)
                except queue.Empty:
                    continue
                self._input_writer.send_bytes(message)
        except (EOFError, OSError) as error:
            if not self._closing:
                self._fail(f"audio input channel closed: {error}", terminate=True)

    def _watch_owner(self):
        count = self._signals[0]
        checked = progressed = time.monotonic()
        while not wait_connections([self._process.sentinel], timeout=0.25):
            now = time.monotonic()
            current = self._signals[0]
            limit = max(CALLBACK_STALL_TIMEOUT, self.block_period_ms * 8 / 1000)
            if (self._closing or not self._health[0] or current != count
                    or now - checked > limit):
                # Do not mistake OS suspend or an unscheduled supervisor for
                # observed callback starvation. Paused lifecycle work is exempt.
                progressed = now
            elif now - progressed >= limit:
                self._fail("audio callback stopped making progress; owner stopped", terminate=True)
                if not wait_connections([self._process.sentinel], timeout=1):
                    self._process.kill()
            count, checked = current, now
        self._process.join()
        if not self._closing:
            self._fail(f"audio owner exited (code {self._process.exitcode})")

    @cached_property
    def _receipts(self):
        # A newer detent can supersede an outstanding request. Keep only
        # outcomes still needed by controllers, never an input history.
        return WeakValueDictionary()

    def _enqueue(self, kind, index, payload, generation=None, *, activity=None, track_result=False):
        with self._input_lock:
            self._check_owner()
            timing = kind == "deck_clock"
            # Clock refreshes are replaceable. Reserve input capacity for MIDI
            # and user commands instead of failing the owner on timing backlog.
            if timing and self._events.qsize() >= self._events.maxsize // 2:
                return False
            if index is not None and generation is None:
                track = self.tracks[index]
                generation = track.generation if track is not None else 0
            sequence = self._last_input + 1
            message = _encode((sequence, kind, index, generation, payload), INPUT_LIMIT)
            result = True
            if track_result:
                result = self._receipts[sequence] = _ControlReceipt()
            try:
                self._events.put_nowait(message)
            except queue.Full:
                if timing:
                    return False
                if kind == "cue":
                    raise BufferError("audio input queue full; cannot update headphone cue") from None
                self._fail("audio input queue overflow; owner stopped instead of dropping MIDI", terminate=True)
                raise AudioProcessError(self._failure)
            self._last_input = sequence
        # Queue acceptance, not later state echoes, represents a MIDI gesture.
        # The owner remains authoritative if a source changes while in flight.
        if activity is not None and (notify := self.on_control_activity) is not None:
            if kind == "master_gain":
                notify(activity, None, None)
            elif index is not None:
                track = self.tracks[index]
                if track is not None and track.generation == generation:
                    if activity == "mixer":
                        notify(activity, None, None)
                    elif track.worker_failure is None:
                        if track.source_type == "deck":
                            notify(activity, index if activity in {"playlist", "session"} else None, None)
                        elif kind == "parameter":
                            self._notify_source_control(notify, index, track, payload[0])
        return result

    @staticmethod
    def _notify_source_control(notify, index, track, name):
        if track.plugin is not None and name in track.plugin.parameters:
            notify("track", index, SourceControl(track.generation, name))

    def enqueue_midi(self, track_index, message, generation=None):
        validate_track_index(track_index)
        self._enqueue("midi", track_index, message.dict(), generation)

    def _enqueue_control(self, kind, index, name, value, generation, *, activity,
                         track_result, fx_index=None, fx_token=None, expected_bank_id=None):
        if index is None and kind == "parameter":
            if type(fx_index) is not int or not 0 <= fx_index < len(self.master_effects):
                raise ValueError("master parameter requires a valid effect index")
        else:
            validate_track_index(index)
        # A deck can replace its playlist without replacing its worker or
        # inserts. Bind only source gestures to the playlist visible now.
        token = fx_token
        if index is not None and fx_index is None:
            track = self.tracks[index]
            if generation is None:
                generation = track.generation if track is not None else 0
            if track is not None and track.source_type == "deck":
                token = track.deck.get("bank_id")
                if expected_bank_id is not None and token != expected_bank_id:
                    return False
        return self._enqueue(kind, index, (name, value, fx_index, token), generation,
                             activity=activity, track_result=track_result)

    def enqueue_param_change(self, track_index, name, value, generation=None, *,
                             fx_index=None, fx_token=None):
        activity = None
        if fx_index is None and fx_token is None:
            activity = "session" if name == "loop_bars" else "decks"
        return self._enqueue_control("parameter", track_index, name, value, generation,
                                     activity=activity, track_result=track_index is not None,
                                     fx_index=fx_index, fx_token=fx_token)

    def enqueue_deck_command(self, track_index, action, value=0, generation=None, *,
                             expected_song_id=None, expected_bank_id=None):
        activity = ("session" if action == "loop_toggle" else
                    None if action in ("k2_nudge", "k2_nudge_end") else "decks")
        return self._enqueue_control("deck", track_index, action, (value, expected_song_id),
                                     generation, activity=activity, track_result=action == "phase_reset",
                                     expected_bank_id=expected_bank_id)

    def enqueue_deck_selection(self, track_index, slot, song_id, *, generation):
        return self._enqueue_control("deck_select", track_index, "index", (slot, song_id),
                                     generation, activity="playlist", track_result=True)

    def enqueue_deck_clock(self, track_index, bpm, beat, sampled_at, generation=None):
        validate_track_index(track_index)
        return self._enqueue("deck_clock", track_index, (bpm, beat, sampled_at), generation)

    def disarm_cue(self):
        """Invalidate live and queued monitoring without waiting for owner IPC."""
        with self._input_lock:
            self._signals[1] = self._last_input + 1

    def enqueue_cue(self, index: int, gain: float, mix: float):
        """Follow a track (or -1 for silence) without waiting on the output owner."""
        if type(index) is not int or not -1 <= index < NUM_TRACKS:
            raise ValueError(f"cue track index must be -1 to {NUM_TRACKS - 1}")
        if not 0 <= gain <= 1:
            raise ValueError("cue level must be between 0 and 1")
        if not 0 <= mix <= 1:
            raise ValueError("cue mix must be between 0 and 1")
        self._enqueue("cue", None, (index, gain, mix))

    def enqueue_track_change(self, track_index, generation=None, **fields):
        validate_track_index(track_index)
        return self._enqueue("track", track_index, fields, generation,
                             activity=None if _MIXER_FIELDS.isdisjoint(fields) else "mixer",
                             track_result="muted" in fields or "solo" in fields)

    def enqueue_master_gain(self, value):
        self._enqueue("master_gain", None, value, activity="mixer")

    def _rpc(self, operation, arguments, timeout):
        self._check_owner(allow_closing=operation == "shutdown")
        if not self._rpc_lock.acquire(timeout=timeout):
            if operation == "shutdown":
                self._fail("audio owner busy during shutdown", terminate=True)
            raise AudioProcessError("audio control channel is busy")
        try:
            return self._exchange(operation, arguments, timeout)
        except (KeyboardInterrupt, SystemExit):
            self._cancel_operation(operation)
            raise
        finally:
            self._rpc_lock.release()

    def _transfer(self, message, operation, deadline):
        try:
            return self._control_io.exchange(message, deadline, native_state=operation == "sync_state")
        except Exception as error:
            self._fail(f"audio operation '{operation}' failed: {error}", terminate=True)
            raise AudioProcessError(self._failure) from error

    def _exchange(self, operation, arguments, timeout):
        self._check_owner(allow_closing=operation == "shutdown")
        deadline = time.monotonic() + timeout
        with self._input_lock:
            after = self._last_input
        request = {"operation": operation, "arguments": arguments, "after": after}
        message = (encode_native_message(request, CONTROL_LIMIT)
                   if operation == "load_plugin_state" else
                   encode_deck_message(request, CONTROL_LIMIT)
                   if operation in {"load_deck", "update_deck_catalog"} else _encode(request, CONTROL_LIMIT))
        reply = self._transfer(message, operation, deadline)
        if "state" in reply:
            if operation == "sync_state":
                reply["result"] = detach_native_state(reply["state"])
            loaded_deck = (arguments["track_index"] if reply.get("ok")
                           and operation in {"load_deck", "update_deck_catalog"} else None)
            self._apply_state(reply["state"], loaded_deck=loaded_deck)
        if "audio" in reply:
            with self._state_condition:
                for name, value in reply["audio"].items():
                    setattr(self, name, value)
        expected = reply.get("update_serial", 0)
        with self._state_condition:
            delivered = self._state_condition.wait_for(
                lambda: self._received_update >= expected or self._failure is not None,
                timeout=max(0, deadline - time.monotonic()))
        if not delivered:
            self._fail("audio applied-state acknowledgment timed out", terminate=True)
            raise AudioProcessError(self._failure)
        if not reply.get("ok"):
            error_type = REMOTE_ERRORS.get(reply.get("error_type"), RuntimeError)
            message = reply.get("error", "audio operation failed")
            if reply.get("fatal"):
                self._fail(message, terminate=True)
                raise AudioProcessError(message)
            raise error_type(message)
        if self._failure is not None and not self._closing:
            raise AudioProcessError(self._failure)
        return reply.get("result")

    def request(self, operation, **arguments):
        result = self._rpc(operation, arguments, owner_timeout(operation, self.block_period_ms))
        if operation in {"route", "unroute"}:
            with self._state_condition:
                self.channel_map = result
                for index, track in enumerate(self.tracks):
                    if track is not None:
                        track.midi_channels = {channel for channel, target in result.items() if target == index}
        if (notify := self.on_control_activity) is not None:
            if operation in {"start_audio", "stop_audio", "set_output_channels", "set_output_delays"}:
                notify("overview", None, None)
            elif (operation == "set_master_gain" or
                  (operation == "set_track_state" and not _MIXER_FIELDS.isdisjoint(arguments))):
                notify("mixer", None, None)
            elif operation in {"load_deck", "update_deck_catalog", "sort_deck", "deck_command"}:
                notify("decks", None, None)
            elif (operation in {"set_parameter", "set_parameters"}
                  and arguments.get("fx_index") is None
                  and (operation == "set_parameter" or result["values"])):
                index = arguments.get("track_index")
                track = self.tracks[index] if index is not None else None
                if track is not None and track.source_type == "deck":
                    if operation == "set_parameter" and arguments["name"] == "index":
                        notify("playlist", index, None)
                    else:
                        notify("decks", None, None)
                elif track is not None and operation == "set_parameter":
                    self._notify_source_control(notify, index, track, arguments["name"])
        return result

    def set_parameter(self, track_index, name, value, fx_index=None):
        return self.request("set_parameter", track_index=track_index, name=name, value=value, fx_index=fx_index)

    def deck_command(self, track_index, action, value=0, *, expected_song_id=None):
        return self.request("deck_command", track_index=track_index,
                            action=action, value=value, expected_song_id=expected_song_id)

    def set_deck_clock(self, track_index, bpm, beat, sampled_at):
        return self.request("set_deck_clock", track_index=track_index,
                            bpm=bpm, beat=beat, sampled_at=sampled_at)

    def load_plugin_state(self, track_index, state, fx_index=None):
        """Load one saved native chunk and return refreshed lightweight metadata."""
        validate_native_state(state)
        return self.request("load_plugin_state", track_index=track_index,
                            state=state, fx_index=fx_index)

    def set_parameters(self, track_index, params, fx_index=None):
        """Restore bounded ordered batches, returning applied values and errors."""
        values, errors = {}, {}
        entries = iter(params.items())
        while batch := dict(islice(entries, 64)):
            pending = deque([batch])
            while pending:
                current = pending.popleft()
                try:
                    result = self.request(
                        "set_parameters", track_index=track_index,
                        params=current, fx_index=fx_index)
                except BufferError as error:
                    # Oversized packets fail before transmission. Split without
                    # changing order; an oversized single value cannot be sent.
                    if len(current) == 1:
                        errors[next(iter(current))] = str(error)
                    else:
                        items = list(current.items())
                        middle = len(items) // 2
                        pending.appendleft(dict(items[middle:]))
                        pending.appendleft(dict(items[:middle]))
                    continue
                values.update(result["values"])
                errors.update(result["errors"])
        return {"values": values, "errors": errors}

    def set_track_state(self, track_index, **fields):
        self.request("set_track_state", track_index=track_index, **fields)
        return self.tracks[track_index]

    def set_master_gain(self, value):
        return self.request("set_master_gain", value=value)

    def route(self, midi_channel, track_index):
        self.request("route", midi_channel=midi_channel, track_index=track_index)

    def unroute(self, midi_channel):
        self.request("unroute", midi_channel=midi_channel)

    def any_solo(self):
        return any(track.enabled and track.solo for track in self.tracks if track is not None)

    def start(self, output_device=None, master_channels=(1, 2), cue_channels=None):
        self.request("start_audio", output_device=output_device,
                     master_channels=master_channels, cue_channels=cue_channels)

    def stop(self):
        self.request("stop_audio")

    def attach_cue(self, path: str | None):
        self.request("attach_cue", path=path)

    @property
    def state_lock(self):
        """Hold a coherent control-side snapshot while copying session fields."""
        return self._state_condition

    def sync_state(self) -> dict[int, bytes]:
        """Publish fresh metadata and return the checkpoint chunks to the caller only."""
        return self.request("sync_state")

    def shutdown(self):
        with self._input_lock:
            if self._closed:
                return
            self._closing = True
        try:
            if self._ready and self._failure is None and self._process.is_alive():
                try:
                    self._rpc("shutdown", {}, owner_timeout("shutdown", self.block_period_ms))
                except Exception:
                    logger.warning("audio owner did not shut down gracefully", exc_info=True)
        finally:
            if self._process.pid is not None:
                self._process.join(
                    timeout=OWNER_SHUTDOWN_TIMEOUT if self._cancelled.value else 1)
                if self._process.is_alive():
                    self._process.terminate()
                    self._process.join(timeout=1)
                if self._process.is_alive():
                    self._process.kill()
                    self._process.join(timeout=1)
            with self._state_condition:
                self._closed = True
                self._state_condition.notify_all()
            self._control_io.stop()
            for connection in (self._control, self._input_writer, self._updates):
                connection.close()
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=1)
            self._state_listeners.clear()
