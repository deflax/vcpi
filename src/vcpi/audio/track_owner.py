"""Track child service, native ownership, and parent-lifetime monitoring."""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import queue
import signal
import threading
import time
from multiprocessing.connection import wait as wait_connections

from vcpi.audio_state import capture_plugin
from vcpi.deck_bank import encode_deck_message, encode_deck_status
from vcpi.logging_setup import configure_logging, set_log_level
from vcpi.models import is_deck_track
from vcpi.native_output import native_output
from vcpi.state_transport import (
    NativeStateBudget, encode_native_message, receive_frame, send_frame, validate_native_message,
)

from .track_protocol import (
    CONTROL_LIMIT, PARAMETER_BATCH_LIMIT, SHUTDOWN_TIMEOUT, STATE_LIMIT, TrackProcessError, _encode,
)

logger = logging.getLogger(__name__)

_DECK_WRAP_FIELDS = (("song_wraps", "song start"), ("armed_loop_wraps", "armed loop start"))


def _capture_native_plugin(plugin, values, readers, *, budget=None, deck_status=None):
    snapshot = capture_plugin(plugin, values, readers, capture_native_state=budget is not None,
                              deck_status=deck_status)
    if budget is not None:
        budget.add_plugin(snapshot)
    # Native object addresses are unique only within a process. Snapshot
    # identities must not collide with another track or the owner's master FX.
    snapshot.token = (os.getpid() << 64) | snapshot.token
    return snapshot


def _track_state(owner, index, *, budget=None, catalog_only=False):
    track = owner.engine.tracks[index]
    values, readers = {}, {}
    status = None
    if is_deck_track(track):
        status = track.plugin.native.deck_status()
        track.deck.update(status)
        track.deck["status_time"] = time.monotonic()
    state = {
        "name": track.name,
        "path": track.path,
        "plugin": _capture_native_plugin(track.plugin, values, readers, budget=budget, deck_status=status),
        "midi_channels": set(track.midi_channels),
        "gain": float(track.gain),
        "muted": bool(track.muted),
        "solo": bool(track.solo),
        "enabled": bool(track.enabled),
        "source_type": track.source_type,
        "vcv_patch_path": track.vcv_patch_path,
        "pd_patch_path": track.pd_patch_path,
        "deck": dict(track.deck),
        "generation": track.generation,
    }
    # Catalog edits leave every insert attached and its cached metadata
    # unchanged. Do not recapture unrelated, variable-size plugin state.
    if catalog_only:
        return state
    state["effects"] = [_capture_native_plugin(effect, values, readers, budget=budget)
                        for effect in track.effects]
    owner.engine.parameter_values = values
    owner.engine.parameter_readers = readers
    return state


def _normalized_result(operation, result):
    if operation == "load_vcv":
        return {"patch_result": result[1], "cardinal_path": result[2]}
    if operation == "load_vcv_patch":
        return {"patch_result": result[1], "cardinal_path": result[2],
                "patch_path": str(result[3])}
    if operation == "load_pd":
        return {"patch_result": result[1], "plugdata_path": result[2]}
    if operation == "load_pd_patch":
        return {"patch_result": result[1], "plugdata_path": result[2],
                "patch_path": str(result[3])}
    return None


def _unlink_orphan(path, original):
    # A running worker's mapping is anonymous. Its former filename could
    # now refer to an unrelated file; only clean up our own failed startup.
    try:
        if os.path.samestat(original, os.stat(path)):
            os.unlink(path)
    except FileNotFoundError:
        pass


def _watch_parent(lifeline, transport_path, original, stopping):
    parent = mp.parent_process()
    watched = [lifeline]
    if parent is not None:
        watched.append(parent.sentinel)
    while not stopping.is_set():
        try:
            ready = wait_connections(watched, timeout=0.05)
        except OSError:
            if stopping.is_set():
                return
            ready = watched
        if stopping.is_set():
            return
        if ready and (parent is None or parent.sentinel in ready):
            try:
                _unlink_orphan(transport_path, original)
            finally:
                os._exit(1)
        if lifeline in ready:
            watched.remove(lifeline)


def _stage_plugin(owner, index, operation, arguments, control):
    # Keep a new insert or the pre-restore native chunk local until the
    # output owner admits the combined metadata.
    values, readers = {}, {}

    def admit(plugin):
        proposal = _capture_native_plugin(plugin, values, readers)
        try:
            data = _encode({"proposed_plugin": proposal}, STATE_LIMIT)
        except TrackProcessError as error:
            raise ValueError(f"plugin metadata exceeds {STATE_LIMIT} bytes") from error
        send_frame(control, data, STATE_LIMIT)
        if receive_frame(control, CONTROL_LIMIT) is not True:
            return False
        owner.engine.parameter_values.update(values)
        owner.engine.parameter_readers.update(readers)
        return True

    load = owner.engine.load_plugin_state if operation == "load_plugin_state" else owner.load_effect
    load(track_index=index, admit=admit, **arguments)
    return {"ok": True}


def _execute(owner, index, operation, arguments):
    arguments = dict(arguments)
    requested_index = arguments.pop("track_index", index)
    if requested_index != index:
        raise ValueError("control targets a different track")
    budget = None
    if operation == "set_log_level":
        return {"ok": True, "result": set_log_level(**arguments), "updates": []}
    if operation == "attach_input":
        from .backend import require_native

        path = arguments.pop("path")
        if arguments or not (path is None or isinstance(path, str)):
            raise TypeError("attach_input takes a path string or None")
        track = owner.engine.tracks[index]
        reader = None
        if path is not None and track.source_type in {"vcv", "pd"} and track.plugin.input_channels:
            reader = require_native().CueBuffer(path, owner.buffer_size, False)
        owner.engine.runner.attach_input(reader)
        return {"ok": True, "result": None, "updates": []}
    if operation == "set_parameter":
        result = owner.engine.set_parameter(track_index=index, **arguments)
    elif operation == "set_parameters":
        params = arguments.pop("params")
        fx_index = arguments.pop("fx_index", None)
        if arguments:
            raise TypeError("set_parameters takes only params and fx_index")
        if not isinstance(params, dict):
            raise TypeError("params must be a dict")
        if len(params) > PARAMETER_BATCH_LIMIT:
            raise ValueError(
                f"parameter batch exceeds {PARAMETER_BATCH_LIMIT} entries")
        values, errors = {}, {}
        for name, value in params.items():
            try:
                values[name] = owner.engine.set_parameter(
                    track_index=index, name=name, value=value, fx_index=fx_index)
            except (TimeoutError, BufferError, TrackProcessError):
                raise
            except Exception as error:
                errors[name] = str(error)
        result = {"values": values, "errors": errors}
    elif operation == "sync_state":
        budget = NativeStateBudget(arguments.pop("state_limit", None))
        if arguments:
            raise TypeError("sync_state accepts only state_limit")
        result = None
    elif operation == "deck_command":
        result = owner.engine.deck_command(index, **arguments)
    elif operation == "set_deck_clock":
        result = owner.engine.set_deck_clock(index, **arguments)
    elif operation == "load_plugin_state":
        owner.engine.load_plugin_state(track_index=index, **arguments)
        result = None
    elif operation == "sort_deck":
        result = owner.sort_deck(track_index=index)
    elif operation in ("load_effect", "remove_effect", "update_deck_catalog"):
        getattr(owner, operation)(track_index=index, **arguments)
        result = None
    elif operation == "shutdown":
        if arguments:
            raise TypeError("shutdown takes no arguments")
        owner.shutdown()
        return {"ok": True, "result": None, "updates": []}
    else:
        raise ValueError(f"unknown track operation: {operation}")
    updates = list(owner.engine._applied_updates)
    owner.engine._applied_updates.clear()
    reply = {"ok": True, "result": result, "updates": updates}
    track = owner.engine.tracks[index]
    # Performance gates do not change transport or session state.
    slice_gate = operation == "deck_command" and arguments.get("action") in ("slice_press", "slice_release")
    if (not slice_gate and is_deck_track(track)
            and operation in {"set_parameter", "set_parameters", "deck_command"}):
        reply["deck"] = dict(track.plugin.native.deck_status())
        reply["deck"]["status_time"] = time.monotonic()
    if operation not in {"set_parameter", "set_parameters", "deck_command", "set_deck_clock"}:
        reply["state"] = _track_state(
            owner, index, budget=budget,
            catalog_only=operation in {"update_deck_catalog", "sort_deck"})
        if operation == "load_plugin_state":
            fx_index = arguments.get("fx_index")
            reply["result"] = (reply["state"]["plugin"] if fx_index is None
                               else reply["state"]["effects"][fx_index])
    return reply


def _send_status(connection, pending):
    with connection:
        try:
            while (data := pending.get()) is not None:
                send_frame(connection, data, CONTROL_LIMIT)
                del data
        except (EOFError, OSError):
            pass  # The output owner closed its end.


def _track_owner(sample_rate, frames, index, operation, arguments,
                 transport_path, control, lifeline, output, status):
    with native_output(f"track {index + 1}", output):
        _run_track_owner(sample_rate, frames, index, operation, arguments,
                         transport_path, control, lifeline, status)


def _run_track_owner(sample_rate, frames, index, operation, arguments,
                     transport_path, control, lifeline, status):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    configure_logging()
    stopping = threading.Event()
    parent_watch = threading.Thread(
        target=_watch_parent, args=(lifeline, transport_path, os.stat(transport_path), stopping),
        name="vcpi-track-parent", daemon=True)
    parent_watch.start()
    try:
        # Keep supervision outside the frame that owns the track, runner and
        # load result. Its last plugin references can outlive owner.shutdown().
        _serve_track(sample_rate, frames, index, operation, arguments,
                     transport_path, control, status)
    finally:
        stopping.set()
        lifeline.close()


def _serve_track(sample_rate, frames, index, operation, arguments,
                 transport_path, control, status):
    owner = None
    transport = None
    ready = False
    status_sender = None
    try:
        from .backend import require_native
        from .plugin_host import PluginHost

        backend = require_native()
        transport = backend.Transport(transport_path, frames, False)
        if operation == "load_deck":
            request = receive_frame(control, CONTROL_LIMIT, native_state=True)
            if request.get("operation") != operation:
                raise ValueError("invalid initial deck catalog envelope")
            encode_deck_message(request, CONTROL_LIMIT)
            arguments = request["arguments"]
            del request
        owner = PluginHost(sample_rate=sample_rate, buffer_size=frames, track_mode=True)
        loaded = getattr(owner, operation)(track_index=index, **arguments)
        owner.engine.runner = backend.TrackRunner(
            transport, owner.engine.tracks[index].plugin.native, sample_rate, frames)
        owner.engine.runner.barrier()
        control.send_bytes(_encode({
            "ok": True, "result": _normalized_result(operation, loaded),
            "state": _track_state(owner, index), "updates": [],
        }, STATE_LIMIT))
        del arguments, loaded
        ready = True
        if status is not None:
            pending_status = queue.Queue(maxsize=1)
            status_sender = threading.Thread(target=_send_status, args=(status, pending_status),
                                             name="vcpi-deck-status-writer", daemon=True)
            status_sender.start()
        last_status = 0.0
        deck_metadata_key = None
        deck_parameters = None
        reported_wraps = dict.fromkeys((key for key, _ in _DECK_WRAP_FIELDS), 0)
        while True:
            now = time.monotonic()
            track = owner.engine.tracks[index]
            if is_deck_track(track) and now - last_status >= 0.1:
                last_status = now
                try:
                    current = dict(track.plugin.native.deck_status())
                    current["status_time"] = now
                    metadata_key = (current.get("track_id"), current.get("duration"),
                                    tuple(entry["id"] for entry in track.deck["tracks"]))
                    if metadata_key != deck_metadata_key:
                        deck_parameters = capture_plugin(track.plugin, {}, {}).parameters
                        deck_metadata_key = metadata_key
                finally:
                    # A request may have arrived while metadata owned the plugin.
                    owner.engine.runner.wake()
                for key, destination in _DECK_WRAP_FIELDS:
                    count = current[key] - reported_wraps[key]
                    if count:
                        logger.info("track %d looped to %s (%d wrap%s)", index + 1,
                                    destination, count, "" if count == 1 else "s")
                        reported_wraps[key] = current[key]
                current["parameters"] = deck_parameters
                track.deck.update((key, value) for key, value in current.items()
                                  if key != "parameters")
                # A single pending snapshot bounds memory and never stalls DSP
                # or control if the output owner is busy staging another source.
                if not pending_status.full():
                    pending_status.put_nowait(encode_deck_status(current, CONTROL_LIMIT, STATE_LIMIT))
            if not control.poll(0.05):
                continue
            request = receive_frame(control, CONTROL_LIMIT, native_state=True)
            operation = request["operation"]
            if operation == "load_plugin_state":
                validate_native_message(request, CONTROL_LIMIT)
            elif operation == "update_deck_catalog":
                encode_deck_message(request, CONTROL_LIMIT)
            else:
                _encode(request, CONTROL_LIMIT)
            try:
                # DSP/control ownership is serialized by the native Plugin.
                # Order against issued render jobs. The output owner waits
                # for live MIDI consumption before requesting a checkpoint.
                owner.engine.runner.barrier()
                runner = owner.engine.runner
                try:
                    if request.get("stage_plugin"):
                        reply = _stage_plugin(owner, index, operation, request["arguments"], control)
                    else:
                        reply = _execute(owner, index, operation, request["arguments"])
                finally:
                    # Resume a request deferred by native plugin/control ownership,
                    # even when a setter or state capture raises.
                    runner.wake()
                data = (encode_native_message(reply, STATE_LIMIT)
                        if operation == "sync_state" else _encode(reply, STATE_LIMIT))
            except Exception as error:
                fatal = isinstance(error, (TimeoutError, BufferError, TrackProcessError))
                data = _encode({"ok": False, "error": str(error),
                                "error_type": type(error).__name__,
                                "fatal": fatal}, STATE_LIMIT)
                control.send_bytes(data)
                if fatal:
                    return
            else:
                send_frame(control, data, STATE_LIMIT)
                if operation == "shutdown":
                    return
            finally:
                # No decoded or serialized native chunks survive into the next poll.
                request = reply = data = None
    except (EOFError, BrokenPipeError):
        pass
    except Exception as error:
        try:
            control.send_bytes(_encode({"ok": False, "error": str(error),
                                       "error_type": type(error).__name__,
                                       "fatal": ready or isinstance(
                                           error, (TimeoutError, BufferError, TrackProcessError))
                                       }, STATE_LIMIT))
        except (OSError, TrackProcessError):
            pass
    finally:
        if status_sender is not None and status_sender.is_alive():
            # Only the producer adds items; discard any unsent snapshot rather
            # than letting a full queue delay native teardown.
            try:
                pending_status.get_nowait()
            except queue.Empty:
                pass
            pending_status.put_nowait(None)
            status_sender.join(SHUTDOWN_TIMEOUT)
        elif status is not None:
            status.close()
        control.close()
        if owner is not None:
            owner.shutdown()
        if transport is not None and hasattr(transport, "close"):
            transport.close()
