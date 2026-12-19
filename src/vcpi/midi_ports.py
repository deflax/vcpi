"""MIDI port ownership, input holds, and off-clock hardware discovery."""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
import logging
import threading

from vcpi.controllers.akai_midimix import MidiMixController
from vcpi.controllers.midi_input import MidiInputController
from vcpi.controllers.midi_monitor import MidiMonitor
from vcpi.controllers.beatstep_pro import BeatStepProController
from vcpi.controllers.xone_k2 import XoneK2Controller
from vcpi.controllers.held_midi import HeldNudges
from vcpi.midi import list_midi_input_ports, list_midi_output_ports, resolve_midi_index

logger = logging.getLogger(__name__)
_DISCOVERY_INTERVAL = 2.0


class StartupInputOverride(Exception):
    """A saved input resolves to a port reserved by a startup option."""


class MidiPorts:
    def __init__(self, engine, timeline, focus, pages, cue, *, on_record=None):
        self.engine = engine
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None
        self._nudges = HeldNudges(engine)
        self.monitor = MidiMonitor()
        self.inputs: list[MidiInputController] = []
        self.preferred_inputs: list[str] = []
        self.preferred_midimix_ports: dict[str, str | None] = {"input": None, "output": None}
        self.preferred_beatstep_input: str | None = None
        self.beatstep_input_exact = False
        self.preferred_xonek2_ports: dict[str, str | None] = {"input": None, "output": None}
        self._auto_beatstep = False
        self._startup_inputs = {}
        self._lock = threading.RLock()
        self.beatstep = BeatStepProController(engine, timeline, focus, pages, nudges=self._nudges,
                                             on_record=on_record)
        self.midimix = MidiMixController(engine, focus, on_bank_change=lambda: pages.activity("mixer"))
        self.xonek2 = XoneK2Controller(engine, timeline, focus, pages, cue)

    def start_monitor(self):
        self._monitor = threading.Thread(target=self._monitor_ports, name="vcpi-midi-discovery", daemon=True)
        self._monitor.start()

    def _monitor_ports(self):
        while not self._stop.wait(_DISCOVERY_INTERVAL):
            try:
                self.check_generic_inputs()
                self.discover_beatstep()
                self.check_xonek2_ports()
                self.check_midimix_ports()
            except Exception:
                logger.warning("[MIDI] Port monitoring failed", exc_info=True)

    @contextmanager
    def suspend_dispatch(self):
        """Drain callbacks and discard input while replacing the live set."""
        with self._lock, ExitStack() as stack:
            for reader in (self.beatstep._port, self.midimix._in_port, self.xonek2._input):
                stack.enter_context(reader.suspend_dispatch())
            for ctrl in self.inputs:
                stack.enter_context(ctrl._port.suspend_dispatch())
            # Releases may arrive during the gap, including on retained ports.
            for ctrl in self.inputs:
                ctrl.clear_deck_holds()
            self.beatstep.release_input_holds()
            self.xonek2.release_input_holds()
            yield

    @contextmanager
    def route_change(self, channel):
        # Freeze the set of inputs and exclude callbacks until the new map is published.
        with self._lock, ExitStack() as stack:
            for ctrl in self.inputs:
                stack.enter_context(ctrl.route_change(channel))
            yield

    def clear_track_holds(self, track_index, *, generation, bank_id=None):
        with self._lock:
            for ctrl in (*self.inputs, self.beatstep, self.xonek2):
                ctrl.clear_deck_holds(track_index=track_index, generation=generation, bank_id=bank_id)

    def close(self):
        self._stop.set()
        if self._monitor is not None and self._monitor.ident is not None:
            self._monitor.join()
        # Close every reader/output even if one of the hardware drivers fails.
        with ExitStack() as stack, self._lock:
            stack.callback(self.xonek2.close_output)
            stack.callback(self.xonek2.close_input)
            stack.callback(self.beatstep.close)
            stack.callback(self.midimix.close)
            for ctrl in self.inputs:
                stack.callback(ctrl.close)
            self.inputs.clear()

    @property
    def input_names(self) -> list[str]:
        """Port names of all open MIDI inputs."""
        with self._lock:
            return [name for ctrl in self.inputs if (name := ctrl.port_name)]

    def _controller_port(self, key, direction):
        if key == "beatstep":
            if direction != "input":
                raise ValueError("BeatStep Pro supports MIDI input only")
            return self.beatstep.input_port_name, self.preferred_beatstep_input
        if key == "midimix":
            controller, preferred = self.midimix, self.preferred_midimix_ports
        elif key == "xonek2":
            controller, preferred = self.xonek2, self.preferred_xonek2_ports
        else:
            raise ValueError("choose a MIDI controller: midimix, beatstep or xonek2")
        current = controller.input_port_name if direction == "input" else controller.output_port_name
        return current, preferred[direction]

    def _controller_owners(self, available, direction="input", *, selecting=None):
        """Resolve other roles' reservations against this enumeration, not a previous scan."""
        owners = {}
        for key, label in (("midimix", "MIDI Mix"), ("beatstep", "BeatStep Pro"), ("xonek2", "Xone:K2")):
            if key == selecting or (key == "beatstep" and direction == "output"):
                continue
            current, preferred = self._controller_port(key, direction)
            exact = key == "beatstep" and self.beatstep_input_exact
            if name := self._saved_port_name(preferred, available, direction, exact=exact):
                owners[name] = f"Reserved: {label}"
            if current:
                owners[current] = label
        if selecting and direction == "input":
            for target in self.preferred_inputs:
                owners[self._saved_port_name(target, available)] = "Reserved: Generic MIDI"
            for name in self.input_names:
                owners[name] = "Generic MIDI"
        return owners

    def controller_port_options(self, key: str, direction: str) -> tuple[list[dict[str, object]], str | None]:
        """Enumerate one direction independently so a driver failure doesn't prevent Off."""
        try:
            available = list_midi_input_ports() if direction == "input" else list_midi_output_ports()
        except Exception as exc:
            return [], str(exc) or type(exc).__name__
        with self._lock:
            current, preferred = self._controller_port(key, direction)
            owners = self._controller_owners(available, direction, selecting=key)
        ports = []
        for name, count in Counter(available).items():
            if not name:
                continue
            if count > 1:
                status = "Ambiguous"
            elif name in owners:
                status = owners[name]
            elif name == current:
                status = "Connected"
            elif name == preferred:
                status = "Saved"
            else:
                status = "Available"
            ports.append({"name": name, "status": status, "selectable": count == 1 and name not in owners})
        return ports, None

    def set_controller_port(self, key: str, direction: str, port: str | None, expected: dict) -> bool:
        """Compare and change a role atomically with respect to the discovery thread."""
        with self._lock:
            if self._controller_port(key, direction) != (expected["port"], expected["preferred"]):
                return False
            if key == "beatstep":
                if port is None:
                    self.close_beatstep()
                else:
                    self.open_beatstep(port, protect=True)
            elif port is None:
                close = self.close_mixer if key == "midimix" else self.close_xonek2
                close(direction)
            else:
                open_port = self.open_mixer if key == "midimix" else self.open_xonek2
                open_port(direction, port, protect=True)
            return True

    def generic_input_options(self) -> tuple[list[dict[str, object]], str | None]:
        """List discovered inputs and retained generic selections without changing them."""
        try:
            available = list_midi_input_ports()
            error = None
        except Exception as exc:
            available = []
            error = str(exc)
        found = Counter(available)
        with self._lock:
            active = set(self.input_names)
            saved = set(self.preferred_inputs)
            owners = self._controller_owners(available)
            names = dict.fromkeys((*found, *self.preferred_inputs, *active))
        ports = []
        for name in names:
            count = found[name]
            if name in active:
                status = "Connected"
            elif name in owners:
                status = owners[name]
            elif count > 1:
                status = "Ambiguous"
            elif name in saved:
                status = "Saved" if count or error else "Offline"
            else:
                status = "Available"
            ports.append({"name": name, "status": status, "connected": name in active,
                          "saved": name in saved, "can_connect": count == 1 and name not in active
                          and name not in owners})
        return ports, error

    def connect_generic_input(self, name: str) -> None:
        """Connect from setup without taking over a controller's saved port."""
        self._open_generic_input(name, restoring=False, protect_controllers=True)

    @contextmanager
    def reserve_startup_inputs(self, generic, midimix, beatstep):
        """Keep saved roles off explicitly selected inputs during startup restore."""
        for name in generic or ():
            self._startup_inputs[name] = None
        if midimix is not None:
            self._startup_inputs[midimix] = self.midimix
        if beatstep is not None:
            self._startup_inputs[beatstep] = self.beatstep
        try:
            yield
        finally:
            self._startup_inputs.clear()

    def _resolve_port(self, port, direction, restoring=False, *, selecting=None):
        if direction == "input" and port in self._startup_inputs:
            if selecting:
                raise ValueError(f"{port!r} is reserved by a startup option")
            # An identical selector is overridden even when the device is offline.
            self._reassign_input(self._startup_inputs[port], port, ())
            raise StartupInputOverride
        names = list_midi_input_ports() if direction == "input" else list_midi_output_ports()
        name = names[resolve_midi_index(names, port, direction, restoring=restoring)]
        if selecting:
            owner = self._controller_owners(names, direction, selecting=selecting).get(name)
            if owner:
                raise ValueError(f"{name!r} belongs to {owner}; change that connection first")
        if direction == "input" and name in self._startup_inputs:
            # Recheck the resolved endpoint on every retry, including late USB arrivals.
            self._reassign_input(self._startup_inputs[name], name, names)
            raise StartupInputOverride
        return name, names

    @staticmethod
    def _saved_port_name(target, available, direction="input", *, exact=False):
        if not target or exact or target in available:
            return target
        try:
            return available[resolve_midi_index(available, target, direction, restoring=True)]
        except ValueError:
            return target

    def _reassign_input(self, owner, name, available):
        """Forget conflicting pending roles after a manual open or a startup override."""
        if owner is not None:
            index = self._pending_generic(name, available)
            if index is not None:
                self.preferred_inputs.pop(index)
        for controller, preferred in ((self.midimix, self.preferred_midimix_ports),
                                      (self.xonek2, self.preferred_xonek2_ports)):
            if controller is not owner and controller.input_port_name is None:
                if self._saved_port_name(preferred["input"], available) == name:
                    preferred["input"] = None
        if owner is not self.beatstep and self.beatstep.input_port_name is None:
            if self._saved_port_name(self.preferred_beatstep_input, available,
                                      exact=self.beatstep_input_exact) == name:
                self.preferred_beatstep_input = ""
                self.beatstep_input_exact = False

    def retire_for_restore(self, connections, skip_settings) -> list[str]:
        """Release obsolete roles and reserve new ones before opening any readers."""
        with self._lock:
            for controller, preferred, in_key, out_key in (
                (self.midimix, self.preferred_midimix_ports, "midi_mix_in", "midi_mix_out"),
                (self.xonek2, self.preferred_xonek2_ports, "xonek2_in", "xonek2_out"),
            ):
                for key, direction, current, close in (
                    (in_key, "input", controller.input_port_name, controller.close_input),
                    (out_key, "output", controller.output_port_name, controller.close_output),
                ):
                    if key not in connections:
                        continue
                    if controller is self.midimix and f"midimix_{direction}" in skip_settings:
                        continue
                    target = connections[key]
                    if current is not None and current != target:
                        close()
                    preferred[direction] = target

            if "beatstep_input" not in skip_settings:
                # Missing/null restores discovery, not the previous named target.
                target = connections.get("beatstep_in")
                current = self.beatstep.input_port_name
                if current is not None and current != target:
                    self.beatstep.close()
                self.preferred_beatstep_input = target
                self.beatstep_input_exact = current != target and connections.get("beatstep_in_exact", False)

            if "midi_inputs" in connections and "midi_input" not in skip_settings:
                return self.select_inputs(connections["midi_inputs"])
            return []

    def select_inputs(self, ports: list[str]) -> list[str]:
        """Replace the generic selection and return the targets still to open."""
        with self._lock:
            self._retire_generic_inputs()
            selected = dict.fromkeys(ports)
            active = self.input_names
            for name in active:
                if name not in selected:
                    self.close_input(name)
            self.preferred_inputs = list(selected)
            return [name for name in selected if name not in active]

    def open_input(self, port: str, *, restoring=False) -> MidiInputController:
        """Add one uniquely named hardware input to the generic MIDI map."""
        return self._open_generic_input(port, restoring=restoring)

    def _open_generic_input(self, port: str, *, restoring: bool,
                            protect_controllers: bool = False) -> MidiInputController:
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError("MIDI ports are shutting down")
            self._retire_generic_inputs()
            name, names = self._resolve_port(port, "input", restoring)
            if protect_controllers and (owner := self._controller_owners(names).get(name)):
                raise ValueError(f"{name!r} belongs to {owner}; change the controller connection first")
            if restoring and port != name and name in self.preferred_inputs:
                # Another saved selector already owns this endpoint, even if
                # its exact name comes later in the restore order.
                raise ValueError(f"Generic MIDI input {name!r} is already selected")
            for ctrl in self.inputs:
                if ctrl.port_name == name:
                    if not restoring:
                        raise ValueError(f"Generic MIDI input {name!r} is already open")
                    self._remember_input(port, name, names)
                    return ctrl
            if self.beatstep.input_port_name == name:
                raise ValueError("BeatStep Pro input is already owned by its controller integration")
            if self.xonek2.input_port_name == name:
                raise ValueError("Xone:K2 input is already owned by its controller integration")
            if self.midimix.input_port_name == name:
                raise ValueError("MIDI Mix input is already owned by its controller integration")
            ctrl = MidiInputController(self.engine, nudges=self._nudges, monitor=self.monitor)
            ctrl.open(name)
            if not restoring:
                self._reassign_input(None, name, names)
            self._remember_input(port, name, names)
            self.inputs.append(ctrl)
            logger.info("[MIDI IN] Opened: %s", name)
            return ctrl

    def _remember_input(self, port, name, available):
        targets = self.preferred_inputs
        if port in targets:
            if name != port:
                targets[targets.index(port)] = name
            return
        index = self._pending_generic(name, available)
        if index is None:
            targets.append(name)
        else:
            targets[index] = name

    def _pending_generic(self, name, available):
        targets = self.preferred_inputs
        if len(targets) <= len(self.inputs):
            return None
        # A changed ALSA client number must match uniquely in both directions.
        if name in targets:
            return targets.index(name)
        try:
            index = resolve_midi_index(targets, name, "input", restoring=True)
        except ValueError:
            return None
        if targets[index] not in self.input_names and self._saved_port_name(targets[index], available) == name:
            return index
        return None

    def close_input(self, name: str):
        """Forget an exact selection even if its port never became available."""
        with self._lock:
            self._retire_generic_inputs()
            index = resolve_midi_index(self.preferred_inputs, name, "input")
            for ctrl in self.inputs:
                if ctrl.port_name == name:
                    self.inputs.remove(ctrl)
                    ctrl.close()
                    break
            self.preferred_inputs.pop(index)
            logger.info("[MIDI IN] Closed: %s", name)

    def check_generic_inputs(self):
        """Retire vanished readers without forgetting the saved selection."""
        with self._lock:
            if not self.inputs:
                return
            try:
                ports = list_midi_input_ports()
            except Exception:
                ports = None  # A failed enumeration is not evidence of disconnection.
            self._retire_generic_inputs(ports)

    def _retire_generic_inputs(self, available=None):
        # Serialize removal and release with reopen and reroute. Readers
        # take their own callback lock, never this ownership lock.
        with ExitStack() as stack:
            for index in reversed(range(len(self.inputs))):
                ctrl = self.inputs[index]
                name = ctrl.port_name
                disconnected = available is not None and name is not None and name not in available
                if ctrl._port.reader_failed or disconnected:
                    stack.callback(self.inputs.pop(index).close)

    def open_mixer(self, direction, port: str, *, restoring=False, protect=False):
        with self._lock:
            name, available = self._resolve_port(port, direction, restoring,
                                                 selecting="midimix" if protect else None)
            if protect and self._controller_port("midimix", direction)[0] == name:
                return
            if direction == "input":
                if name in self.input_names:
                    raise ValueError("Close this generic MIDI input before opening MIDI Mix")
                if name == self.beatstep.input_port_name:
                    raise ValueError("Close the BeatStep Pro input before opening MIDI Mix")
                if name == self.xonek2.input_port_name:
                    raise ValueError("Close the Xone:K2 input before opening MIDI Mix")
            opener = self.midimix.open_input if direction == "input" else self.midimix.open_output
            opener(name)
            if direction == "input" and not restoring:
                self._reassign_input(self.midimix, name, available)
            self.preferred_midimix_ports[direction] = name
            logger.info("[MIDI Mix %s] Opened: %s", direction, name)

    def close_mixer(self, direction):
        with self._lock:
            close = self.midimix.close_input if direction == "input" else self.midimix.close_output
            close()
            self.preferred_midimix_ports[direction] = None

    def open_xonek2(self, direction, port: str, *, restoring=False, protect=False):
        with self._lock:
            is_input = direction == "input"
            name, available = self._resolve_port(port, direction, restoring,
                                                 selecting="xonek2" if protect else None)
            if is_input and (name in self.input_names or
                             name in (self.beatstep.input_port_name, self.midimix.input_port_name)):
                raise ValueError("Close the existing MIDI input before opening Xone:K2")
            current = self.xonek2.input_port_name if is_input else self.xonek2.output_port_name
            if current != name:
                open_port = self.xonek2.open_input if is_input else self.xonek2.open_output
                open_port(name)
            if is_input and not restoring:
                self._reassign_input(self.xonek2, name, available)
            self.preferred_xonek2_ports[direction] = name
            return name

    def close_xonek2(self, direction):
        with self._lock:
            close = self.xonek2.close_input if direction == "input" else self.xonek2.close_output
            close()
            self.preferred_xonek2_ports[direction] = None

    def check_midimix_ports(self):
        self._check_controller_ports(self.midimix, self.midimix._in_port)

    def check_xonek2_ports(self):
        self._check_controller_ports(self.xonek2, self.xonek2._input)

    def _check_controller_ports(self, controller, reader):
        with self._lock, ExitStack() as stack:
            if reader.reader_failed:
                stack.callback(controller.close_input)
            for name, list_ports, close in (
                (controller.input_port_name, list_midi_input_ports, controller.close_input),
                (controller.output_port_name, list_midi_output_ports, controller.close_output),
            ):
                if name is None:
                    continue
                try:
                    ports = list_ports()
                except Exception:
                    continue  # The MIDI backend itself may be temporarily unavailable.
                if name not in ports:
                    stack.callback(close)

    def defer_beatstep(self, port: str):
        """Retry an explicit startup selector without treating it as a known device."""
        with self._lock:
            self.preferred_beatstep_input = port
            self.beatstep_input_exact = True

    def open_beatstep(self, port: str, *, restoring=False, protect=False):
        """Open the dedicated controller using one unambiguous endpoint name."""
        with self._lock:
            name, available = self._resolve_port(port, "input", restoring and not self.beatstep_input_exact,
                                                 selecting="beatstep" if protect else None)
            self._connect_beatstep(name, available, restoring=restoring)

    def _connect_beatstep(self, name, available, *, restoring):
        if name in self.input_names:
            raise ValueError("Close this generic MIDI input before opening BeatStep Pro")
        if name == self.xonek2.input_port_name:
            raise ValueError("Close the Xone:K2 input before opening BeatStep Pro")
        if name == self.midimix.input_port_name:
            raise ValueError("Close the MIDI Mix input before opening BeatStep Pro")
        if self.beatstep.input_port_name != name:
            self.beatstep.open_input(name)
        if not restoring or self.beatstep_input_exact:
            self._reassign_input(self.beatstep, name, available)
        self.preferred_beatstep_input = name
        self.beatstep_input_exact = False
        logger.info("[BeatStep Pro] Opened: %s", name)

    def close_beatstep(self):
        with self._lock:
            self.preferred_beatstep_input = ""
            self.beatstep_input_exact = False
            self.beatstep.close()

    def enable_discovery(self):
        # Apply startup/session choices before choosing an automatic device.
        with self._lock:
            self._auto_beatstep = True
            self._discover_locked()

    def discover_beatstep(self):
        """Reconnect the selected device, or identify one unambiguous USB device."""
        with self._lock:
            self._discover_locked()

    def _discover_locked(self):
        if self.beatstep._port.reader_failed:
            self.beatstep.close()
        if not self._auto_beatstep:
            return
        target = self.preferred_beatstep_input
        current = self.beatstep.input_port_name
        if current is not None and current != target:
            self.beatstep.close()
            current = None
        if target == "":
            return
        try:
            ports = list_midi_input_ports()
        except Exception:
            return  # MIDI can be unavailable on a headless machine.
        if current is not None:
            if current in ports:
                return
            self.beatstep.close()
        if target:
            try:
                name = ports[resolve_midi_index(ports, target, "input", restoring=not self.beatstep_input_exact)]
            except ValueError:
                return
        else:
            matches = [name for name in ports if "beatstep" in name.lower().replace(" ", "")]
            if not matches:
                return
            # A restore may still be opening these ports, possibly under new
            # ALSA client numbers. Discovery must not claim them in the gap.
            for reserved in (*self.preferred_inputs, self.preferred_midimix_ports["input"],
                             self.preferred_xonek2_ports["input"]):
                if reserved:
                    try:
                        index = resolve_midi_index(matches, reserved, "input", restoring=True)
                    except ValueError:
                        continue
                    matches.pop(index)
            if len(matches) != 1:
                return
            name = matches[0]
        try:
            self._connect_beatstep(name, ports, restoring=True)
        except Exception:
            logger.debug("[BeatStep Pro] Input not available", exc_info=True)
