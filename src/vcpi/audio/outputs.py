"""Control-side ownership of output routes, catalog and device recovery."""

from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
import tempfile
import threading

from vcpi.audio import cue as cue_audio
from vcpi.audio.cue import HeadphoneCue
from vcpi.audio.routes import AudioRoute, directional_catalog, resolve_endpoint, resolve_input, resolve_output
from vcpi.models import NUM_TRACKS

logger = logging.getLogger(__name__)
_AUDIO_RETRY_INTERVAL = 2.0
_CUE_BUS = -1
_MASTER_BUS = -2


class _DeviceSink:
    """An isolated device stream, with playback, capture or both."""
    def __init__(self, engine, directory, routes, paths, *, capture_routes=None, capture_paths=()):
        self.directory = directory
        self.routes = routes
        self.capture_routes = capture_routes or {}
        self.paths = paths
        self.error = None
        self.worker = cue_audio._CueProcess(
            tuple((path, routes[index].channels) for index, path in paths.items()),
            engine.sample_rate, engine.buffer_size, next(iter((routes or self.capture_routes).values())),
            capture_paths)
        self.watch = threading.Thread(target=self._watch, name="vcpi-device-watch", daemon=True)
        self.watch.start()

    def _watch(self):
        try:
            while True:
                self.worker._report(self.worker.stall_timeout, "output device callbacks stalled")
        except (RuntimeError, OSError) as exc:
            self.error = str(exc)
        finally:
            self.worker.reports.close()

    def close(self):
        self.worker.close()
        self.watch.join()
        self.directory.cleanup()


class OutputRouting:
    def __init__(self, engine, track_focus):
        self.engine = engine
        # Sessions hold this transaction across both settings and live routing.
        self.transaction = threading.RLock()
        self._closing = False
        self.master_route: AudioRoute | None = None
        # An exact startup selector becomes a backend-qualified route on resolution.
        self.master_preference: AudioRoute | str | None = None
        self._primary = None  # (endpoint, master pair, cue pair, direct pairs, capture bindings)
        self.direct_preferences: dict[int, AudioRoute] = {}
        self.direct_routes: dict[int, AudioRoute] = {}
        self.direct_errors: dict[int, str] = {}
        self.input_preferences: dict[int, AudioRoute] = {}
        self.input_routes: dict[int, AudioRoute] = {}
        self.input_errors: dict[int, str] = {}
        self._rejected_capture = {}
        self._capture_directory = None
        self._capture_paths = {}
        self._worker_inputs = {}
        self._secondary = {}
        self._bus_paths = {}
        self._output_delays = {}
        self._rejected_pair = None
        self._audio_catalog = None
        self._audio_probe_lock = threading.Lock()
        self._outputs_paused = False
        self._audio_recovery_stop = threading.Event()
        self._audio_recovery_thread: threading.Thread | None = None
        self.cue = HeadphoneCue(engine, track_focus, on_integrated_failure=self._retire_failed_cue)

    def begin_shutdown(self):
        with self.transaction:
            self._closing = True
            self._audio_recovery_stop.set()

    def close_secondary(self):
        with self.transaction:
            for sink in self._secondary.values():
                sink.close()
            self._secondary.clear()

    def close_devices(self):
        try:
            self.close_secondary()
        finally:
            if self._capture_directory is not None:
                self._capture_directory.cleanup()

    @staticmethod
    def _endpoint_key(route):
        return route.hostapi_name, route.name

    def route_is_active(self, route, *, running):
        if route is None or not running:
            return False
        primary = self._primary
        if primary is not None and primary[0] == route.endpoint:
            return True
        sink = self._secondary.get(self._endpoint_key(route))
        return sink is not None and sink.error is None

    def direct_is_active(self, index):
        return self.route_is_active(self.direct_routes.get(index), running=self.engine.running)

    def output_preference(self, target):
        if target == "master":
            return self.master_preference
        if target == "cue":
            return self.cue.snapshot().preferred_route
        return self.direct_preferences.get(self._track_index(target))

    def set_output_delay(self, target, delay_ms):
        """Calibrate an assigned pair, including a temporarily disconnected one."""
        with self.transaction:
            if self._closing:
                raise RuntimeError("host is shutting down")
            saved = self.output_preference(target)
            if not isinstance(saved, AudioRoute):
                raise ValueError("assign an output with .out before setting .out_delay")
            route = replace(saved, delay_ms=delay_ms)
            if route == saved:
                return
            if target == "master":
                bus, active = _MASTER_BUS, self.master_route
            elif target == "cue":
                bus, active = _CUE_BUS, self.cue.snapshot().route
            else:
                bus, active = target, self.direct_routes.get(target)

            if active == saved:
                # Only publish the new preference after the owner accepts it.
                delays = self._output_delays.copy()
                if delay_ms:
                    delays[bus] = delay_ms
                else:
                    delays.pop(bus, None)
                self._publish_delays(delays)
                # Keep the stream cache in sync so later routing edits reuse it.
                sink = self._secondary.get(self._endpoint_key(route))
                if sink is not None:
                    sink.routes[bus] = route
                if target == "master":
                    self.master_route = route
                elif target != "cue":
                    self.direct_routes[target] = route
            self._set_preference(target, route)

    def _set_preference(self, target, route):
        if target == "master":
            self.master_preference = route
        elif target == "cue":
            self.cue.update_preference(route)
        else:
            self.direct_preferences[target] = route

    def _saved_outputs(self):
        saved = self.direct_preferences.copy()
        if self.preferred_master_route:
            saved["master"] = self.preferred_master_route
        if cue := self.cue.snapshot().preferred_route:
            saved["cue"] = cue
        return saved

    def _select_output(self, target, endpoint, channels):
        catalog = self.devices("output")
        route = resolve_output(catalog, endpoint, channels)
        saved = self.output_preference(target)
        if (not isinstance(endpoint, str) or not isinstance(saved, AudioRoute)
                or not saved.delay_ms or saved.channels != route.channels):
            return route
        if saved.shares_device(route):
            return saved
        if (saved.ambiguous_with(route)
                and not any(saved.ambiguous_with(other) for other in self._saved_outputs().values())):
            # An explicit selector may work even when automatic matching is
            # ambiguous. In that case select it, but don't transfer calibration.
            try:
                return resolve_output(catalog, saved, channels)
            except ValueError:
                pass
        return route

    @staticmethod
    def _track_index(target):
        if type(target) is not int or not 0 <= target < NUM_TRACKS:
            raise ValueError(f"expected a track from 1 to {NUM_TRACKS}")
        return target

    def set_output(self, target, endpoint, channels=(1, 2)):
        if target == "master":
            return self.stop_master() if endpoint is None else self.start_master(endpoint, channels)
        if target == "cue":
            return self.stop_cue() if endpoint is None else self.start_cue(endpoint, channels)
        index = self._track_index(target)
        with self.transaction:
            direct = dict(self.direct_routes)
            if endpoint is None:
                direct.pop(index, None)
            else:
                direct[index] = self._select_output(index, endpoint, channels)
            cue = self.cue.snapshot()
            self._set_outputs(self.master_route, cue.route, armed=cue.armed, direct=direct)
            if endpoint is None:
                self.direct_preferences.pop(index, None)
            else:
                self.direct_preferences[index] = direct[index]
            self.direct_errors.pop(index, None)

    def input_blocker(self, index: int) -> str | None:
        """Explain why a track cannot take live audio input, if applicable."""
        track = self.engine.tracks[index]
        if track is None:
            return "waiting for a VCV, Pd or loop source"
        if track.worker_failure:
            return f"worker failed: {track.worker_failure}"
        if track.source_type == "loop":
            return None
        if track.source_type not in ("vcv", "pd") or not getattr(track.plugin, "input_channels", 0):
            return "source has no supported audio input"
        return None

    def input_preference(self, index):
        return self.input_preferences.get(self._track_index(index))

    def input_status(self, index, *, running):
        blocked = self.input_blocker(index)
        if blocked:
            return blocked
        route = self.input_routes.get(index)
        if route is None:
            return self.input_errors.get(index, "waiting for input")
        if self.route_is_active(route, running=running):
            track = self.engine.tracks[index]
            if track is not None and track.source_type == "loop":
                return "ready for loop recording"
            return "feeding source plugin"
        sink = self._secondary.get(self._endpoint_key(route))
        if sink is not None:
            return sink.error or "capture open; waiting for playback"
        return "waiting for input"

    def loop_capture_path(self, index: int) -> str | None:
        """Return the track's active capture ring, not a saved input preference."""
        with self.transaction:
            track = self.engine.tracks[index]
            if track is None or track.source_type != "loop" or track.worker_failure:
                return None
            if self.route_is_active(self.input_routes.get(index), running=self.engine.running):
                return self._capture_paths[index]
            return None

    def set_input(self, index, endpoint, channels=(1, 2)):
        index = self._track_index(index)
        with self.transaction:
            route = None if endpoint is None else resolve_input(self.devices("input"), endpoint, channels)
            desired = dict(self.input_routes)
            if route is not None and self.input_blocker(index) is None:
                desired[index] = route
            else:
                desired.pop(index, None)
            if desired != self.input_routes:
                cue = self.cue.snapshot()
                self._set_outputs(self.master_route, cue.route, armed=cue.armed, capture=desired)
            if route is None:
                self.input_preferences.pop(index, None)
                if path := self._capture_paths.pop(index, None):
                    Path(path).unlink(missing_ok=True)
            else:
                self.input_preferences[index] = route
            self.input_errors.pop(index, None)
            self._rejected_capture.pop(index, None)

    def _capture_path(self, index):
        path = self._capture_paths.get(index)
        if path is None:
            from vcpi.audio.backend import require_native

            if self._capture_directory is None:
                self._capture_directory = tempfile.TemporaryDirectory(prefix="vcpi-capture-")
            path = str(Path(self._capture_directory.name) / str(index))
            require_native().CueBuffer(path, self.engine.buffer_size, True)
            self._capture_paths[index] = path
        return path

    def _attach_inputs(self, paths):
        for index in self._worker_inputs.keys() | paths.keys():
            path = paths.get(index)
            if path == self._worker_inputs.get(index):
                continue
            self.engine.request("set_track_input", track_index=index, path=path)
            if path is None:
                self._worker_inputs.pop(index, None)
            else:
                self._worker_inputs[index] = path

    @property
    def preferred_master_route(self) -> AudioRoute | None:
        preference = self.master_preference
        return preference if isinstance(preference, AudioRoute) else None

    @property
    def master_name(self) -> str | None:
        """Active master, never the device clocking a cue-only configuration."""
        return (self.master_route.name
                if self.route_is_active(self.master_route, running=self.engine.running) else None)

    def devices(self, direction, *, refresh=False):
        """List endpoints; refresh in isolation without stopping playback."""
        if refresh:
            previous = self._audio_catalog
            with self._audio_probe_lock:
                # Share a scan that finished while this caller waited for the probe.
                if self._audio_catalog is previous:
                    self._audio_catalog = cue_audio._probe_devices()
        catalog = self._audio_catalog
        return directional_catalog(self.engine.audio_devices if catalog is None else catalog, direction)

    def start_recovery(self):
        """Check for missing outputs without blocking MIDI or deck timing."""
        self._audio_recovery_thread = threading.Thread(
            target=self._run_audio_recovery, name="vcpi-audio-recovery", daemon=True)
        self._audio_recovery_thread.start()

    def _run_audio_recovery(self):
        while not self._audio_recovery_stop.wait(_AUDIO_RETRY_INTERVAL):
            self.retry_pending()

    def stop_recovery(self):
        self._audio_recovery_stop.set()
        thread = self._audio_recovery_thread
        if thread is not None and thread.ident is not None:
            thread.join()

    def _audio_outputs_pending(self):
        cue = self.cue.snapshot()
        return not self._outputs_paused and (
            self.master_preference != self.master_route
            or cue.preferred_route != cue.route
            or self.direct_preferences != self.direct_routes
            or any(self.input_routes.get(index) != (route if self.input_blocker(index) is None else None)
                   for index, route in self.input_preferences.items())
            or any(sink.error for sink in self._secondary.values())
            or (self._primary is not None and not self.engine.running)
        )

    def retry_pending(self):
        with self.transaction:
            if self._closing or not self._audio_outputs_pending() or self.engine.failure is not None:
                return
        # Probe in isolation, without holding the route lock over device discovery.
        try:
            catalog = self.devices("output", refresh=True)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("[Audio] Device discovery failed: %s", exc)
            return
        with self.transaction:
            # A stop, route change, or session load may have happened during the probe.
            if self._closing or not self._audio_outputs_pending() or self.engine.failure is not None:
                return
            master = self.master_route if self.engine.running else None
            cue = self.cue.snapshot().route
            errors = self._restore_available_outputs(catalog, automatic=True)
            for role, old, active in (
                ("master", master, self.master_route),
                ("cue", cue, self.cue.snapshot().route),
            ):
                if active is not None and active != old:
                    logger.info("[Audio] Reconnected %s: %s (%s), channels %d and %d",
                                role, active.name, active.hostapi_name, *active.channels)
            if errors:
                logger.debug("[Audio] Output retry: %s", "; ".join(errors))

    def _pair_format(self, master, cue, catalog):
        # PortAudio indices can change when unrelated devices come and go.
        def capacity(route):
            return next((d["max_output_channels"] for d in catalog
                         if d["name"] == route.name and d["hostapi_name"] == route.hostapi_name), None)

        return (self._endpoint_key(master), master.channels, self._endpoint_key(cue), cue.channels,
                capacity(master), None if master.shares_device(cue) else capacity(cue),
                self.engine.sample_rate, self.engine.buffer_size)

    def _sync_buses(self, paths):
        if paths != self._bus_paths:
            self.engine.request("attach_output_buses", paths=paths)
            self._bus_paths = paths.copy()

    def _publish_delays(self, delays):
        if delays != self._output_delays:
            self.engine.request("set_output_delays", delays=delays)
            self._output_delays = delays

    def _sync_delays(self, master, cue, direct):
        delays = {index: route.delay_ms for index, route in direct.items() if route.delay_ms}
        if master and master.delay_ms:
            delays[_MASTER_BUS] = master.delay_ms
        if cue and cue.delay_ms:
            delays[_CUE_BUS] = cue.delay_ms
        self._publish_delays(delays)

    def _apply_outputs(self, master, cue, armed, direct, capture):
        """One stream per endpoint; one of them clocks the graph."""
        sink = next((route for route in direct.values() if self._primary and route.endpoint == self._primary[0]),
                    None)
        sink = sink or (direct[min(direct)] if direct else None) or master or cue
        primary = sink.endpoint if sink else None
        master_pair = master.channels if master is not None and master.shares_device(sink) else None
        cue_pair = cue.channels if cue is not None and cue.shares_device(sink) else None
        direct_pairs = {}
        secondary = {}
        for index, route in direct.items():
            if route.shares_device(sink):
                direct_pairs[index] = route.channels
            else:
                secondary.setdefault(self._endpoint_key(route), {})[index] = route
        if master is not None and master_pair is None:
            secondary.setdefault(self._endpoint_key(master), {})[_MASTER_BUS] = master
        capture_paths = {index: self._capture_path(index) for index in capture}
        primary_capture = []
        other_capture = {}
        for index, route in capture.items():
            if sink is not None and route.shares_device(sink):
                primary_capture.append((capture_paths[index], route.channels))
            else:
                key = self._endpoint_key(route)
                other_capture.setdefault(key, {})[index] = route
                secondary.setdefault(key, {})
        cue_key = self._endpoint_key(cue) if cue else None
        if cue_key in secondary:
            secondary[cue_key][_CUE_BUS] = cue
        cue_managed = cue_pair is not None or cue_key in secondary
        target = (primary, master_pair, cue_pair, direct_pairs, primary_capture) if primary else None
        current = self.cue.snapshot()
        was_managed = ((self._primary is not None and self._primary[2] is not None)
                       or any(_CUE_BUS in worker.routes for worker in self._secondary.values()))
        keep_cue = current.route == cue and was_managed == cue_managed
        if not keep_cue and current.route is not None:
            self.cue.stop(forget=False)

        paths = {}
        for key, worker in list(self._secondary.items()):
            if (worker.error or secondary.get(key) != worker.routes
                    or other_capture.get(key, {}) != worker.capture_routes):
                self._secondary.pop(key)
                worker.close()
            else:
                paths.update(worker.paths)
        self._sync_buses(paths)
        self._sync_delays(master, cue, direct)

        if target != self._primary or (target is not None and not self.engine.running):
            if target is None:
                self.master_route = self._primary = None
                self.engine.request("stop_audio")
            else:
                pairs = dict(master_channels=master_pair, cue_channels=cue_pair)
                if direct_pairs:
                    pairs["direct_channels"] = direct_pairs
                width = max(*(master_pair or (1, 2)), *(cue_pair or (1, 2)),
                            *(max(pair) for pair in direct_pairs.values()))
                was_graph_clock = self._primary and (self._primary[1] or self._primary[3] or self._primary[4])
                if (self._primary and self._primary[0] == primary and self.engine.running
                        and width <= self.engine.output_channels and self._primary[4] == primary_capture
                        and (was_graph_clock or not direct_pairs)):
                    self.engine.request("set_output_channels", **pairs)
                else:
                    self.master_route = self._primary = None
                    if primary_capture:
                        pairs["capture_paths"] = primary_capture
                    self.engine.request("start_audio", output_device=primary, **pairs)
                self._primary = target

        for key, routes in secondary.items():
            if key in self._secondary:
                continue
            directory = tempfile.TemporaryDirectory(prefix="vcpi-direct-")
            group_paths = {index: str(Path(directory.name) / str(index)) for index in routes}
            try:
                self._sync_buses({**paths, **group_paths})
                inputs = other_capture.get(key)
                if inputs:
                    bindings = [(capture_paths[index], route.channels) for index, route in inputs.items()]
                    self._secondary[key] = _DeviceSink(self.engine, directory, routes, group_paths,
                                                       capture_routes=inputs, capture_paths=bindings)
                else:
                    self._secondary[key] = _DeviceSink(self.engine, directory, routes, group_paths)
            except BaseException:
                try:
                    self._sync_buses(paths)
                finally:
                    directory.cleanup()
                raise
            paths.update(group_paths)

        if cue is not None:
            if not keep_cue:
                self.cue.open(cue, integrated=cue_managed, armed=armed)
            elif current.armed != armed:
                self.cue.arm(armed)
        self._attach_inputs(capture_paths)
        self.master_route = master
        self.direct_routes = direct
        self.input_routes = capture

    def _set_outputs(self, master, cue, *, armed, direct=None, capture=None):
        if self._closing:
            raise RuntimeError("host is shutting down")
        if master and cue and master.conflicts(cue):
            raise ValueError("master and cue channels overlap on this output")
        direct = self.direct_routes if direct is None else direct
        capture = self.input_routes if capture is None else capture
        checked = [route for route in (master, cue) if route]
        for track, route in direct.items():
            if any(route.conflicts(other) for other in checked):
                raise ValueError(f"track {track + 1} output channels overlap on {route.name}")
            checked.append(route)
        old_master, old_cue = self.master_route, self.cue.snapshot()
        had_routes = self._primary is not None or bool(self.input_routes)
        try:
            self._apply_outputs(master, cue, armed, direct, capture)
        except Exception as error:
            # A failed open can have already retired its predecessor. Rebuild
            # the previous configuration, never just put back its cache.
            try:
                if had_routes:
                    self._apply_outputs(old_master, old_cue.route, old_cue.armed,
                                        self.direct_routes, self.input_routes)
                elif self._primary is not None or self._secondary or self._output_delays:
                    self._apply_outputs(None, None, False, {}, {})
            except Exception:
                logger.exception("[Audio] Could not restore previous outputs")
                try:
                    self.cue.stop(forget=False)
                finally:
                    self.master_route = self._primary = None
                    self.direct_routes = {}
                    self.input_routes = {}
                    self.close_secondary()
                    self._sync_buses({})
                    self._publish_delays({})
                    self._attach_inputs({})
                    if self.engine.running:
                        self.engine.request("stop_audio")
            if self.cue.snapshot().route is None:
                self.cue.restore_settings(level=old_cue.level, mix=old_cue.mix,
                                          route=old_cue.preferred_route,
                                          armed=old_cue.preferred_armed,
                                          error=str(error) if cue or old_cue.route else old_cue.error)
            if master and cue and (master.shares_device(cue) or old_master is None):
                self._rejected_pair = self._pair_format(master, cue, self.devices("output"))
            raise
        # Restoring either role alone says nothing about the combined configuration.
        if master and cue:
            self._rejected_pair = None

    def _retire_failed_cue(self, failed):
        # Called off the focus listener and outside the cue lifecycle lock.
        with self.transaction:
            if self._closing or self.cue.snapshot() is not failed:
                return
            try:
                self._apply_outputs(self.master_route, None, False, self.direct_routes, self.input_routes)
            except (ValueError, RuntimeError, OSError):
                logger.warning("[Cue] Could not retire failed integrated route", exc_info=True)

    def start_master(self, endpoint, channels=(1, 2)):
        with self.transaction:
            master = self._select_output("master", endpoint, channels)
            cue = self.cue.snapshot()
            self._set_outputs(master, cue.route, armed=cue.armed)
            self.master_preference = master

    def start_cue(self, endpoint, channels=(1, 2), *, armed=True):
        with self.transaction:
            cue = self._select_output("cue", endpoint, channels)
            self._set_outputs(self.master_route, cue, armed=armed)

    def stop_master(self):
        with self.transaction:
            cue = self.cue.snapshot()
            self._set_outputs(None, cue.route, armed=cue.armed)
            self.master_preference = None

    def stop_cue(self):
        with self.transaction:
            self._set_outputs(self.master_route, None, armed=False)
            self.cue.stop()

    def pause(self):
        """Retire all sinks and report whether rollback should resume recovery."""
        with self.transaction:
            resume_on_failure = not self._outputs_paused or self.engine.running
            self._set_outputs(None, None, armed=False, direct={}, capture={})
            self._outputs_paused = True
            return resume_on_failure

    def resume(self, *, master_override=None):
        """Resume saved routes, retaining any that aren't ready for a later scan."""
        with self.transaction:
            self._outputs_paused = False
            if master_override is not None:
                self.master_preference = master_override
            if not self._audio_outputs_pending():
                return []
            return self._restore_available_outputs(self.devices("output"))

    def _restore_available_outputs(self, catalog, *, automatic=False):
        for key, sink in list(self._secondary.items()):
            if not sink.error:
                continue
            self._secondary.pop(key)
            sink.close()
            for index in sink.routes:
                if index == _MASTER_BUS:
                    self.master_route = None
                elif index == _CUE_BUS:
                    self.cue.stop(forget=False)
                else:
                    self.direct_routes.pop(index, None)
                    self.direct_errors[index] = sink.error
            for index in sink.capture_routes:
                self.input_routes.pop(index, None)
                self.input_errors[index] = sink.error
        self._sync_buses({index: path for sink in self._secondary.values()
                          for index, path in sink.paths.items()})

        if self._primary is not None and not self.engine.running:
            # A failed engine restart leaves cached pairs but no live primary.
            endpoint = self._primary[0]
            if self._primary[2] is not None:
                self.cue.stop(forget=False)
            if self._primary[1] is not None:
                self.master_route = None
            self.direct_routes = {index: route for index, route in self.direct_routes.items()
                                  if route.endpoint != endpoint}
            self.input_routes = {index: route for index, route in self.input_routes.items()
                                 if route.endpoint != endpoint}
            self._primary = None

        preferences = self._saved_outputs()
        self._renumber_shared_outputs(catalog, preferences)
        saved = preferences.values()
        errors = self._restore_master_and_cue(catalog, automatic=automatic)
        cue = self.cue.snapshot()
        if self._primary is None and (self.master_route or self.direct_routes):
            try:
                self._set_outputs(self.master_route, cue.route, armed=cue.armed)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"audio clock: {exc}")
        for index, preference in self.direct_preferences.copy().items():
            if self.direct_routes.get(index) == preference and self.direct_is_active(index):
                continue
            try:
                if any(preference.ambiguous_with(other) for other in saved):
                    raise ValueError(f"ambiguous ALSA output {preference.name!r}")
                route = resolve_output(catalog, preference, preference.channels)
                self._set_outputs(self.master_route, cue.route, armed=cue.armed,
                                  direct={**self.direct_routes, index: route})
                self.direct_preferences[index] = route
                self.direct_errors.pop(index, None)
            except (OSError, RuntimeError, ValueError) as exc:
                self.direct_errors[index] = str(exc)
                errors.append(f"track {index + 1} output: {exc}")
        desired = {index: route for index, route in self.input_routes.items()
                   if index in self.input_preferences and self.input_blocker(index) is None}
        if desired != self.input_routes:
            try:
                self._set_outputs(self.master_route, cue.route, armed=cue.armed, capture=desired)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"audio capture: {exc}")
        if self.input_preferences:
            saved_inputs = tuple(self.input_preferences.values())
            input_catalog = self.devices("input")
            for index, preference in self.input_preferences.copy().items():
                if self.input_blocker(index) is not None or self.input_routes.get(index) == preference:
                    continue
                signature = None
                try:
                    if any(preference.ambiguous_with(other) for other in saved_inputs):
                        raise ValueError(f"ambiguous ALSA input {preference.name!r}")
                    route = resolve_input(input_catalog, preference, preference.channels)
                    device = next(entry for entry in input_catalog
                                  if entry["name"] == route.name and entry["hostapi_name"] == route.hostapi_name)
                    signature = (route, device["max_input_channels"], device["max_output_channels"],
                                 self.engine.sample_rate, self.engine.buffer_size)
                    if automatic and self._rejected_capture.get(index) == signature:
                        continue
                    self._set_outputs(self.master_route, cue.route, armed=cue.armed,
                                      capture={**self.input_routes, index: route})
                    self.input_preferences[index] = route
                    self.input_errors.pop(index, None)
                    self._rejected_capture.pop(index, None)
                except (OSError, RuntimeError, ValueError) as exc:
                    if signature is not None and self.engine.running and any(
                            route.shares_device(value) for value in (self.master_route, cue.route,
                                                                    *self.direct_routes.values()) if value):
                        # Do not keep tearing down working playback for an
                        # input the current duplex format cannot open.
                        self._rejected_capture[index] = signature
                    elif signature is None:
                        self._rejected_capture.pop(index, None)
                    self.input_errors[index] = str(exc)
                    errors.append(f"track {index + 1} input: {exc}")
        if self._worker_inputs.keys() - self.input_routes.keys():
            self._attach_inputs({index: path for index, path in self._worker_inputs.items()
                                 if index in self.input_routes})
        return errors

    def _renumber_shared_outputs(self, catalog, saved):
        # A shared interface can return with only some pairs available. Move
        # pending preferences together or the next scan would see two cards.
        if len(saved) < 2:
            return
        groups = {}
        for target, route in saved.items():
            if route.hostapi_name == "ALSA":
                groups.setdefault(route.name, []).append(target)
        active = (self.master_route, self.cue.snapshot().route, *self.direct_routes.values())
        for targets in groups.values():
            route = saved[targets[0]]
            if (len(targets) < 2 or any(route.ambiguous_with(other) for other in saved.values())
                    or any(other and route.shares_device(other) for other in active)):
                continue
            try:
                name = resolve_endpoint(catalog, route)["name"]
            except ValueError:
                continue
            if name != route.name:
                for target in targets:
                    saved[target] = replace(saved[target], name=name)
                    self._set_preference(target, saved[target])

    def _restore_master_and_cue(self, catalog, *, automatic):
        errors = []
        current_master = master = self.master_route
        cue_state = self.cue.snapshot()
        cue = cue_state.route
        # A failed stream may disappear without a replacement being available.
        self._sync_delays(master, cue, self.direct_routes)
        desired_master = self.master_preference
        saved_cue = cue_state.preferred_route
        armed = cue_state.preferred_armed
        # A unique match in today's catalog can still stand for two different
        # saved cards. Never guess which one survived, even for disjoint pairs.
        saved_pair = isinstance(desired_master, AudioRoute) and saved_cue is not None
        ambiguous = saved_pair and desired_master.ambiguous_with(saved_cue)
        if ambiguous:
            errors.append("audio master and cue: ambiguous ALSA outputs "
                          f"{desired_master.name!r} and {saved_cue.name!r}; select outputs explicitly")
        elif desired_master != current_master:
            try:
                if desired_master is None:
                    master = None
                else:
                    channels = (1, 2) if isinstance(desired_master, str) else desired_master.channels
                    master = resolve_output(catalog, desired_master, channels)
                    self.master_preference = master
            except ValueError as exc:
                errors.append(f"audio master: {exc}")
        if not ambiguous and cue is None and saved_cue is not None:
            try:
                cue = resolve_output(catalog, saved_cue, saved_cue.channels)
            except ValueError as exc:
                errors.append(f"audio cue: {exc}")
        if master and cue and master.conflicts(cue):
            errors.append("audio cue: master and cue channels overlap on this output")
            cue = None

        if self._rejected_pair is not None:
            if not master or not cue or self._pair_format(master, cue, catalog) != self._rejected_pair:
                self._rejected_pair = None
            elif automatic and self.engine.running:
                if (master == current_master and master.shares_device(cue)
                        and max(cue.channels) > self.engine.output_channels):
                    # Another failed wider open would interrupt the working master.
                    return errors
                if current_master is None and cue == cue_state.route:
                    # Switching to a separate master also tears down a cue-only primary.
                    return errors

        def apply(master, cue, label):
            try:
                self._set_outputs(master, cue, armed=armed)
                return True
            except (ValueError, RuntimeError, OSError) as exc:
                errors.append(f"{label}: {exc}")
                return False

        if master != current_master:
            # Keep an already-open cue, or open both pairs on one interface at once.
            if cue and (cue_state.route or (master and master.shares_device(cue))):
                if apply(master, cue, "audio master" if cue_state.route else "shared audio output"):
                    return errors
                if cue_state.route:
                    return errors  # Rollback kept the existing cue; don't take it down to retry.
                if apply(master, None, "audio master"):
                    cue = None  # Keep the saved cue pending without reopening master this pass.
            elif not apply(master, None, "audio master") and master and cue:
                # If cue-only fallback succeeds, don't interrupt it to repeat
                # this failed open until a device or format changes.
                self._rejected_pair = self._pair_format(master, cue, catalog)
        # A surviving secondary still needs a primary to clock the graph.
        if cue is not None and (cue != cue_state.route or self._primary is None):
            apply(self.master_route, cue, "audio cue")
        if errors and saved_cue and self.cue.snapshot().route is None:
            state = self.cue.snapshot()
            self.cue.restore_settings(level=state.level, mix=state.mix,
                                      route=saved_cue, armed=armed,
                                      error="; ".join(errors))
        return errors
