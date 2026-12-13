"""Control-side ownership of output routes, catalog and device recovery."""

from __future__ import annotations

import logging
import threading

from vcpi.audio import cue as cue_audio
from vcpi.audio.cue import HeadphoneCue
from vcpi.audio.routes import AudioRoute, directional_catalog, resolve_output

logger = logging.getLogger(__name__)
_AUDIO_RETRY_INTERVAL = 2.0


class OutputRouting:
    def __init__(self, engine, track_focus):
        self.engine = engine
        # Sessions hold this transaction across both settings and live routing.
        self.transaction = threading.RLock()
        self._closing = False
        self.master_route: AudioRoute | None = None
        # An exact startup selector becomes a backend-qualified route on resolution.
        self.master_preference: AudioRoute | str | None = None
        self._primary = None  # (backend-qualified endpoint, master pair, integrated cue pair)
        self._rejected_shared = None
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

    @property
    def preferred_master_route(self) -> AudioRoute | None:
        preference = self.master_preference
        return preference if isinstance(preference, AudioRoute) else None

    @property
    def master_name(self) -> str | None:
        """Active master, never the device clocking a cue-only configuration."""
        return self.master_route.name if self.master_route and self.engine.running else None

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

    def _shared_format(self, master, cue, catalog):
        # PortAudio indices can change when unrelated devices come and go.
        capacity = next((d["max_output_channels"] for d in catalog
                         if d["name"] == master.name and d["hostapi_name"] == master.hostapi_name), None)
        return master, cue, capacity, self.engine.sample_rate, self.engine.buffer_size

    def _apply_outputs(self, master, cue, armed):
        """Move at most the sinks that actually need a different configuration."""
        sink = master or cue  # A cue-only primary clocks the graph on the cue device.
        primary = sink.endpoint if sink else None
        shared = cue is not None and (master is None or master.shares_device(cue))
        master_pair = master.channels if master else None
        cue_pair = cue.channels if shared else None
        target = (primary, master_pair, cue_pair) if primary else None
        current = self.cue.snapshot()
        was_shared = self._primary is not None and self._primary[2] is not None
        keep_cue = current.route == cue and was_shared == shared
        if not keep_cue and current.route is not None:
            self.cue.stop(forget=False)

        if target != self._primary or (target is not None and not self.engine.running):
            if target is None:
                self.master_route = self._primary = None
                self.engine.request("stop_audio")
            else:
                pairs = dict(master_channels=master_pair, cue_channels=cue_pair)
                width = max(*(master_pair or (1, 2)), *(cue_pair or (1, 2)))
                if (self._primary and self._primary[0] == primary and self.engine.running
                        and width <= self.engine.output_channels):
                    # In-place validation leaves the old stream and pairs intact.
                    # A cue-only stream may be running at a non-graph rate.
                    try:
                        self.engine.request("set_output_channels", **pairs)
                    except ValueError:
                        if master and shared and self.master_route is None:
                            self._rejected_shared = self._shared_format(master, cue, self.devices("output"))
                        raise
                else:
                    self.master_route = self._primary = None
                    try:
                        self.engine.request("start_audio", output_device=primary, **pairs)
                    except (ValueError, RuntimeError, OSError):
                        if master and shared:
                            self._rejected_shared = self._shared_format(master, cue, self.devices("output"))
                        raise
                # Restoring either pair alone says nothing about the combined format.
                if master and shared:
                    self._rejected_shared = None
                self._primary = target
                self.master_route = master

        if cue is not None:
            if not keep_cue:
                self.cue.open(cue, integrated=shared, armed=armed)
            elif current.armed != armed:
                self.cue.arm(armed)

    def _set_outputs(self, master, cue, *, armed):
        if self._closing:
            raise RuntimeError("host is shutting down")
        if master and cue and master.conflicts(cue):
            raise ValueError("master and cue channels overlap on this output")
        old_master, old_cue = self.master_route, self.cue.snapshot()
        had_primary = self._primary is not None
        try:
            self._apply_outputs(master, cue, armed)
        except Exception as error:
            # A failed open can have already retired its predecessor. Rebuild
            # the previous configuration, never just put back its cache.
            try:
                if had_primary:
                    self._apply_outputs(old_master, old_cue.route, old_cue.armed)
                elif self._primary is not None:
                    # Never promote a surviving secondary worker to a new primary on rollback.
                    self._apply_outputs(None, None, False)
            except Exception:
                logger.exception("[Audio] Could not restore previous outputs")
                try:
                    self.cue.stop(forget=False)
                finally:
                    self.master_route = self._primary = None
                    if self.engine.running:
                        self.engine.request("stop_audio")
            if self.cue.snapshot().route is None:
                self.cue.restore_settings(level=old_cue.level, mix=old_cue.mix,
                                          route=old_cue.preferred_route,
                                          armed=old_cue.preferred_armed,
                                          error=str(error) if cue or old_cue.route else old_cue.error)
            raise

    def _retire_failed_cue(self, failed):
        # Called off the focus listener and outside the cue lifecycle lock.
        with self.transaction:
            if self._closing or self.cue.snapshot() is not failed:
                return
            try:
                self._apply_outputs(self.master_route, None, False)
            except (ValueError, RuntimeError, OSError):
                logger.warning("[Cue] Could not retire failed integrated route", exc_info=True)

    def start_master(self, endpoint, channels=(1, 2)):
        with self.transaction:
            master = resolve_output(self.devices("output"), endpoint, channels)
            cue = self.cue.snapshot()
            self._set_outputs(master, cue.route, armed=cue.armed)
            self.master_preference = master

    def start_cue(self, endpoint, channels=(1, 2), *, armed=True):
        with self.transaction:
            cue = resolve_output(self.devices("output"), endpoint, channels)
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
        """Retire both sinks and report whether rollback should resume recovery."""
        with self.transaction:
            resume_on_failure = not self._outputs_paused or self.engine.running
            self._set_outputs(None, None, armed=False)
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
        errors = []
        if self._primary is not None and not self.engine.running:
            # A failed engine restart leaves cached pairs but no live primary.
            # Resolve both from preferences, and never roll back to stale ALSA names.
            if self._primary[2] is not None:
                self.cue.stop(forget=False)
            self.master_route = self._primary = None

        current_master = master = self.master_route
        cue_state = self.cue.snapshot()
        cue = cue_state.route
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
        if saved_pair and desired_master.shares_device(saved_cue):
            # Keep shared preferences together if only one pair can open at
            # the new address. Otherwise the next scan would see two cards.
            if master and master != current_master and master.name != desired_master.name:
                saved_cue = cue or AudioRoute(master.name, master.hostapi_name, saved_cue.channels)
            elif cue and cue.name != saved_cue.name:
                self.master_preference = AudioRoute(cue.name, cue.hostapi_name, desired_master.channels)
        if master and cue and master.conflicts(cue):
            errors.append("audio cue: master and cue channels overlap on this output")
            cue = None

        if self._rejected_shared is not None:
            if not master or not cue or self._shared_format(master, cue, catalog) != self._rejected_shared:
                self._rejected_shared = None
            elif automatic and self.engine.running:
                if master == current_master and max(cue.channels) > self.engine.output_channels:
                    # Another failed wider open would interrupt the working master.
                    return errors
                if current_master is None and cue == cue_state.route:
                    # Preserve cue-only playback after a rejected rate or width upgrade.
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
            else:
                apply(master, None, "audio master")
        # A surviving secondary still needs a primary to clock the graph.
        if cue is not None and (cue != cue_state.route or self._primary is None):
            apply(self.master_route, cue, "audio cue")
        if errors and saved_cue and self.cue.snapshot().route is None:
            state = self.cue.snapshot()
            self.cue.restore_settings(level=state.level, mix=state.mix,
                                      route=saved_cue, armed=armed,
                                      error="; ".join(errors))
        return errors
