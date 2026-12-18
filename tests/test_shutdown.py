"""Shutdown ownership and pending-note regressions without audio hardware."""

import json
import signal
import socket
import tempfile
import threading
import unittest
import weakref
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

from vcpi import deps
from vcpi.audio.client import RemoteAudioEngine
from vcpi.audio.owner import _OwnerRuntime
from vcpi.audio.protocol import AudioProcessError
from vcpi.audio.control import AudioEngine
from vcpi.client import _read_response_lines
from vcpi.audio_state import PluginSnapshot
from vcpi.models import InstrumentTrack
from vcpi.host import VcpiCore
from vcpi.main import _boot_host
from vcpi.midi import MidiInPort
from vcpi.server import VcpiServer, _CommandRequest, run_server
from vcpi.presentation.screen_web import WebDisplay
from vcpi.sessions.snapshot import SESSION_VERSION


class _ControlEngine(AudioEngine):
    """In-process audio state with real control handles, but no audio device."""

    def __init__(self, sample_rate=44100, buffer_size=512):
        super().__init__(sample_rate, buffer_size)
        self.state_lock = self._lock
        self.audio_output_name = None
        self.listeners = []
        self.control, self.owner_control = socket.socketpair()
        self.restore_interrupt = None
        self.snapshot_error = None
        self.failure = None
        self.cleanup_error = None

    def add_state_listener(self, listener):
        self.listeners.append(listener)

    def remove_state_listener(self, listener):
        self.listeners.remove(listener)

    def set_master_gain(self, value):
        result = super().set_master_gain(value)
        if self.restore_interrupt is not None:
            raise self.restore_interrupt
        return result

    def sync_state(self):
        if self.snapshot_error is not None:
            raise self.snapshot_error

    def shutdown(self):
        super().shutdown()
        self.control.close()
        self.owner_control.close()
        if self.cleanup_error is not None:
            raise self.cleanup_error


class _MidiHandle:
    """A hardware-free backend handle closed by the real MIDI wrappers."""

    def __init__(self):
        self.handle = socket.socket()
        self.deleted = False

    def send_message(self, data):
        pass

    def close_port(self):
        self.handle.close()

    def delete(self):
        self.deleted = True


class HostShutdownTests(unittest.TestCase):
    def test_unrepresentable_note_duration_does_not_send_note_on(self):
        host = VcpiCore.__new__(VcpiCore)
        with patch("vcpi.host.threading.Timer") as timer:
            with self.assertRaisesRegex(ValueError, "timer range"):
                host.send_note(0, 60, duration=2 * threading.TIMEOUT_MAX)
        timer.assert_not_called()

    @unittest.skipUnless(deps.HAS_MIDO, "requires MIDI messages")
    def test_failed_timer_start_never_queues_note_on(self):
        host = VcpiCore.__new__(VcpiCore)
        host._note_lock = threading.Lock()
        host._note_timers = {}
        host._shutdown = False
        host.engine = Mock(tracks=[SimpleNamespace(generation=1)])
        with patch("vcpi.host.threading.Timer") as timer:
            timer.return_value.start.side_effect = RuntimeError("thread unavailable")
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                host.send_note(0, 60)
            host._cancel_note_timers()
        host.engine.enqueue_midi.assert_not_called()

    def _activate_resources(self, host):
        self.addCleanup(host.shutdown, save=False)
        host.engine.tracks[0] = InstrumentTrack(
            "incomplete", "/tmp/incomplete.vst3", PluginSnapshot(1, native_state=b"test state"),
            source_type="vcv",
        )
        host.send_note(0, 60, duration=60.0)
        host.sequencer.set_bank(0, ["E4"])
        with patch.object(host.sequencer, "start"):
            host.sequencer.link(0, 0)
        host.timeline.start()
        host.sequencer._tick(host.timeline.snapshot(), deps.mido)
        host.sequencer.start()
        self.host_timers = list(host._note_timers)
        self.sequence_thread = host.sequencer._thread
        host.link._start_loop_thread()
        self.link_thread = host.link._loop_thread

        from vcpi.controllers.midi_input import MidiInputController

        self.midi_input = MidiInputController(host.engine)
        host.midi.inputs.append(self.midi_input)
        port_name = "test MIDI"
        host.midi.preferred_inputs.append(port_name)
        wrappers = (
            self.midi_input._port, host.midi.midimix._in_port, host.midi.midimix._out_port,
            host.midi.xonek2._input, host.midi.xonek2._output,
        )
        self.midi_handles = []
        for wrapper in wrappers:
            handle = _MidiHandle()
            wrapper._port = handle
            wrapper._name = port_name
            self.midi_handles.append(handle)
            self.addCleanup(handle.handle.close)

    def _assert_closed(self, host):
        self.assertTrue(host._shutdown)
        self.assertEqual(host._note_timers, {})
        self.assertFalse(host.sequencer._running)
        self.assertTrue(all(
            not timer.is_alive()
            for timer in self.host_timers
        ))
        self.assertFalse(self.sequence_thread.is_alive())
        self.assertFalse(self.link_thread.is_alive())
        self.assertFalse(host._deck_clock_thread.is_alive())
        self.assertEqual(host.midi.inputs, [])
        self.assertIsNone(self.midi_input.port_name)
        self.assertIsNone(host.midi.midimix.input_port_name)
        self.assertIsNone(host.midi.midimix.output_port_name)
        self.assertIsNone(host.midi.xonek2.input_port_name)
        self.assertIsNone(host.midi.xonek2.output_port_name)
        self.assertTrue(all(handle.deleted for handle in self.midi_handles))
        self.assertTrue(all(
            handle.handle.fileno() == -1 for handle in self.midi_handles
        ))
        self.assertEqual(host.engine.listeners, [])
        self.assertTrue(host.engine._closed)
        self.assertTrue(all(track is None for track in host.engine.tracks))
        self.assertEqual(host.engine.control.fileno(), -1)
        self.assertEqual(host.engine.owner_control.fileno(), -1)

    def _host(self, session_path):
        with patch("vcpi.host.RemoteAudioEngine", _ControlEngine):
            host = VcpiCore(session_path=str(session_path))
        self._activate_resources(host)
        return host

    def test_shutdown_without_save_preserves_file_and_closes_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            original = json.dumps({"version": SESSION_VERSION, "master_gain": 0.75}).encode()
            path.write_bytes(original)
            host = self._host(path)
            host.engine.snapshot_error = RuntimeError("native owner unavailable")
            host.shutdown(save=False)
            self.assertEqual(path.read_bytes(), original)
            self._assert_closed(host)
            host.shutdown()
            self.assertEqual(path.read_bytes(), original)

    def test_normal_shutdown_still_saves_before_releasing_resources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)
            host.engine.set_master_gain(0.25)
            host.shutdown()
            saved = json.loads(path.read_text())
            self.assertEqual(saved["master_gain"], 0.25)
            self.assertEqual(saved["tracks"][0]["name"], "incomplete")
            self.assertEqual(saved["connections"]["midi_inputs"], ["test MIDI"])
            self._assert_closed(host)
            original = path.read_bytes()
            host.shutdown()
            self.assertEqual(path.read_bytes(), original)

    def test_checkpoint_can_read_sequences_while_engine_failure_lock_is_available(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)
            state_lock = host.engine.state_lock = threading.Lock()
            snapshot = host.sequencer.snapshot

            def while_audio_failure_is_reported():
                if not state_lock.acquire(blocking=False):
                    raise RuntimeError("an audio failure cannot be published during checkpoint")
                state_lock.release()
                return snapshot()

            with patch.object(host.sequencer, "snapshot", side_effect=while_audio_failure_is_reported):
                host.save_session()
            self.assertEqual(json.loads(path.read_text())["sequences"][0]["notes"], ["E4"])

    def _run_session_ticks(self, host, ticks, interval):
        server = VcpiServer(host, host.session_path.with_suffix(".sock"), autosave_interval=interval)
        now = 0

        def accept(_listener):
            nonlocal now
            try:
                now = next(ticks)
            except StopIteration:
                raise OSError("end of test connections") from None
            raise socket.timeout

        with patch("vcpi.server.time", SimpleNamespace(monotonic=lambda: now)), \
                patch.object(socket.socket, "accept", accept):
            server.start()
        return server

    def test_running_daemon_checkpoints_and_recovers_after_a_failed_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)

            def ticks():
                host.engine.set_master_gain(0.25)
                yield 59
                self.assertFalse(path.exists())
                yield 60
                self.assertEqual(json.loads(path.read_text())["master_gain"], 0.25)
                host.engine.set_master_gain(0.5)
                host.engine.snapshot_error = RuntimeError("native snapshot failed")
                yield 120
                host.engine.snapshot_error = None
                yield 179
                self.assertEqual(json.loads(path.read_text())["master_gain"], 0.25)
                yield 180
                self.assertEqual(json.loads(path.read_text())["master_gain"], 0.5)

            with self.assertLogs("vcpi.server", level="ERROR") as logged:
                self._run_session_ticks(host, ticks(), interval=60)
            self.assertIn("automatic session save failed", logged.output[0])

    def test_disabling_autosave_keeps_the_final_shutdown_save(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)
            host.engine.set_master_gain(0.25)
            server = self._run_session_ticks(host, iter((60, 120)), interval=0)
            self.assertFalse(path.exists())
            server.shutdown()
            self.assertEqual(json.loads(path.read_text())["master_gain"], 0.25)

    def test_failed_file_sync_preserves_last_good_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config" / "vcpi" / "session.json"
            host = self._host(path)
            host.engine.set_master_gain(0.25)
            host.save_session()
            original = path.read_bytes()
            host.engine.set_master_gain(0.5)
            with patch("vcpi.sessions.persistence.os.fsync", side_effect=OSError("disk sync failed")):
                with self.assertRaisesRegex(OSError, "disk sync failed"):
                    host.save_session()
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])
            host.save_session()
            self.assertEqual(json.loads(path.read_text())["master_gain"], 0.5)

    def test_save_failure_still_closes_resources_and_preserves_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            original = json.dumps({"version": SESSION_VERSION}).encode()
            path.write_bytes(original)
            host = self._host(path)
            failure = RuntimeError("native snapshot failed")
            host.engine.snapshot_error = failure
            with self.assertRaises(RuntimeError) as raised:
                host.shutdown()
            self.assertIs(raised.exception, failure)
            self.assertEqual(path.read_bytes(), original)
            self._assert_closed(host)

    def test_shutdown_command_acknowledges_then_propagates_final_save_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)
            host.engine.snapshot_error = RuntimeError("final snapshot failed")
            server = VcpiServer(host, path.with_suffix(".sock"))
            request = _CommandRequest("shutdown", "client", threading.Event(), [None, False])
            server._cmd_queue.put(request)
            with (patch.object(socket.socket, "accept", side_effect=[socket.timeout, OSError]),
                  self.assertLogs("vcpi.server", level="ERROR"),
                  self.assertRaisesRegex(RuntimeError, "final snapshot failed")):
                server.start()
            self.assertTrue(request.result.is_set())
            self.assertIn("Shutting down vcpi", request.result_box[0])
            self.assertTrue(request.result_box[1])
            self.assertFalse(server.sock_path.exists())
            self._assert_closed(host)

    def test_signal_shutdown_propagates_final_save_failure_instead_of_clean_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)
            host.engine.snapshot_error = RuntimeError("final snapshot failed")
            sock_path = path.with_suffix(".sock")
            handlers = {}

            def terminate(_listener):
                handlers[signal.SIGTERM](signal.SIGTERM, None)

            with (patch("vcpi.server.signal.signal", side_effect=handlers.__setitem__),
                  patch.object(socket.socket, "accept", terminate),
                  patch("vcpi.presentation.screen_web.WebDisplay"),
                  self.assertLogs("vcpi.server", level="ERROR"),
                  self.assertRaisesRegex(RuntimeError, "final snapshot failed")):
                run_server(host, str(sock_path), autosave_interval=0)
            self.assertFalse(sock_path.exists())
            self._assert_closed(host)

    def test_audio_save_error_is_not_ignored_without_terminal_owner_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            original = json.dumps({"version": SESSION_VERSION}).encode()
            path.write_bytes(original)
            host = self._host(path)
            failure = AudioProcessError("audio control channel is busy")
            host.engine.snapshot_error = failure
            with self.assertRaises(AudioProcessError) as raised:
                host.shutdown()
            self.assertIs(raised.exception, failure)
            self.assertEqual(path.read_bytes(), original)
            self._assert_closed(host)

    def test_failed_restore_preserves_original_cancellation_and_session(self):
        for cancellation in (KeyboardInterrupt("restore interrupted"), SystemExit(7)):
            for cleanup_error in (
                None, RuntimeError("control close failed"), SystemExit(11),
            ):
                with self.subTest(
                    cancellation=type(cancellation).__name__,
                    cleanup_error=type(cleanup_error).__name__,
                ), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "session.json"
                    original = json.dumps({
                        "version": SESSION_VERSION, "bpm": 91.0, "master_gain": 0.75,
                        "tracks": [None], "routing": {"1": 1},
                    }, indent=2).encode()
                    path.write_bytes(original)
                    hosts = []
                    test = self

                    class StartupHost(VcpiCore):
                        def __init__(self, **kwargs):
                            super().__init__(**kwargs)
                            hosts.append(self)
                            test._activate_resources(self)
                            self.engine.restore_interrupt = cancellation
                            self.engine.snapshot_error = RuntimeError(
                                "native owner unavailable during save",
                            )
                            self.engine.cleanup_error = cleanup_error

                    args = SimpleNamespace(
                        sample_rate=44100, buffer_size=512, session=str(path), bpm=None,
                        no_restore=False, link=None, midi_input=None,
                        midimix_input=None, midimix_output=None, output=None,
                        clock_source=None, beatstep_input=None,
                    )
                    with patch("vcpi.host.RemoteAudioEngine", _ControlEngine), \
                            patch("vcpi.host.VcpiCore", StartupHost):
                        if cleanup_error is None:
                            with self.assertNoLogs("vcpi.main", level="ERROR"), \
                                    self.assertRaises(type(cancellation)) as raised:
                                _boot_host(args)
                        else:
                            with self.assertLogs("vcpi.main", level="ERROR") as logged, \
                                    self.assertRaises(type(cancellation)) as raised:
                                _boot_host(args)
                            self.assertIn("startup cleanup failed", logged.output[0])
                            self.assertIn(str(cleanup_error), logged.output[0])
                    self.assertIs(raised.exception, cancellation)
                    host = hosts[0]
                    self.assertEqual(host.link.bpm, 91.0)
                    self.assertEqual(host.engine.master_gain, 0.75)
                    self.assertEqual(host.channel_map, {})
                    self.assertEqual(path.read_bytes(), original)
                    self._assert_closed(host)

    def test_shutdown_without_save_propagates_cleanup_error_after_closing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            host = self._host(path)
            failure = RuntimeError("control close failed")
            host.engine.cleanup_error = failure
            with self.assertLogs("vcpi.host", level="ERROR"), \
                    self.assertRaises(RuntimeError) as raised:
                host.shutdown(save=False)
            self.assertIs(raised.exception, failure)
            self.assertFalse(path.exists())
            self._assert_closed(host)


class ShutdownLifecycleTests(unittest.TestCase):
    def test_retiring_solo_during_shutdown_cannot_open_another_strip(self):
        worker = SimpleNamespace(shutdown=lambda: None)
        tracks = [SimpleNamespace(solo=True, render_owner=worker),
                  SimpleNamespace(solo=False, render_owner=worker)]
        engine = SimpleNamespace(running=True, tracks=tracks, flush_controls=lambda: None,
                                 _flush_mixer_logs=lambda **kwargs: None)
        engine.stop = lambda: setattr(engine, "running", False)
        audible = []

        def detach(index):
            tracks[index] = None
            if engine.running and tracks[1] is not None and tracks[0] is None:
                audible.append(2)

        engine.clear_track = detach
        owner = SimpleNamespace(engine=engine, shutdown=engine.stop)
        with patch("vcpi.audio.backend.discover_devices", return_value=[]):
            runtime = _OwnerRuntime(owner, None, None, None, None)
        with patch.object(runtime, "send_updates"):
            runtime.execute("shutdown", {})
        self.assertEqual(audible, [])
        self.assertEqual(tracks, [None, None])

    def test_audio_owner_applies_queued_input_before_shutdown(self):
        engine = RemoteAudioEngine()
        self.addCleanup(engine.shutdown)
        first_send, release = threading.Event(), threading.Event()
        send_input = engine._input_writer.send_bytes
        send_control = engine._control.send_bytes

        def hold_first_input(data):
            first_send.set()
            release.wait(3)
            send_input(data)

        def send_shutdown(data):
            send_control(data)
            release.set()

        with patch.object(engine._input_writer, "send_bytes", new=hold_first_input), \
                patch.object(engine._control, "send_bytes", new=send_shutdown):
            try:
                engine.enqueue_master_gain(0.5)
                self.assertTrue(first_send.wait(1))
                engine.enqueue_master_gain(0.25)
                engine.shutdown()
            finally:
                release.set()

        self.assertEqual(engine.master_gain, 0.25)
        self.assertIsNone(engine.failure)
        self.assertEqual(engine._process.exitcode, 0)

    def test_client_gets_shutdown_reply_before_cleanup_and_socket_removal(self):
        entered, release, listening = (threading.Event() for _ in range(3))
        cleanup_threads = []

        def shutdown(*, save):
            self.assertTrue(save)
            cleanup_threads.append(threading.get_ident())
            entered.set()
            release.wait(3)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "vcpi.sock"
            frame = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
            display = WebDisplay(lambda now: (frame, frame), address=("127.0.0.1", 0))
            host = SimpleNamespace(shutdown=shutdown, loop_recorder=Mock())
            server = VcpiServer(host, path, web_display=display)
            listen = socket.socket.listen

            def listen_and_signal(sock, backlog):
                listen(sock, backlog)
                listening.set()

            worker = threading.Thread(target=server.start, daemon=True)
            with patch.object(socket.socket, "listen", listen_and_signal):
                worker.start()
                try:
                    self.assertTrue(listening.wait(1))
                    with socket.socket(socket.AF_UNIX) as client:
                        client.settimeout(1)
                        client.connect(str(path))
                        with client.makefile("r", encoding="utf-8") as stream:
                            self.assertIsNotNone(_read_response_lines(stream))
                            web_address = display.address
                            with socket.create_connection(web_address, timeout=1):
                                pass
                            client.sendall(b"shutdown\n")
                            self.assertIn("Shutting down vcpi", "\n".join(_read_response_lines(stream)))
                            self.assertEqual(stream.readline(), "")
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(worker.is_alive())
                    self.assertTrue(path.is_socket())
                    with self.assertRaises(ConnectionRefusedError):
                        socket.create_connection(web_address, timeout=1)
                    with socket.socket(socket.AF_UNIX) as late_client:
                        with self.assertRaises(ConnectionRefusedError):
                            late_client.connect(str(path))
                finally:
                    release.set()
                    worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertFalse(path.exists())
            self.assertEqual(cleanup_threads, [worker.ident])

    def test_midi_input_stops_dispatch_before_closing_native_port(self):
        arrived, release, processed = (threading.Event() for _ in range(3))
        events = []
        event = ([0x90, 60, 127], 0.25)

        class Hardware:
            def get_port_count(self):
                return 1

            def get_port_name(self, index):
                return "Test MIDI"

            def open_port(self, index):
                pass

            def get_message(self):
                return event

            def close_port(self):
                events.append(("closed", processed.is_set()))

            def delete(self):
                events.append(("deleted", processed.is_set()))

        def callback(message):
            events.append(message)
            arrived.set()
            release.wait(2)
            processed.set()

        port = MidiInPort()
        closer = threading.Thread(target=port.close, daemon=True)
        with patch("vcpi.midi.HAS_RTMIDI", True), patch("vcpi.midi.rtmidi", SimpleNamespace(MidiIn=Hardware)):
            port.open_input_port("Test MIDI", callback)
            try:
                self.assertTrue(arrived.wait(1))
                closer.start()
                self.assertTrue(port._stop.wait(1))
            finally:
                release.set()
                if closer.ident is not None:
                    closer.join(2)
                else:
                    port.close()
        self.assertEqual(events, [event, ("closed", True), ("deleted", True)])
        self.assertFalse(port.is_open)


class ShutdownTests(unittest.TestCase):
    def test_engine_releases_control_plugin_references_before_returning(self):
        released_on: list[int] = []

        class PluginProbe:
            def __init__(self):
                self.parameter = SimpleNamespace(raw_value=0.0)

            def __del__(self):
                released_on.append(threading.get_ident())

        engine = AudioEngine()
        instrument = PluginProbe()
        effect = PluginProbe()
        master = PluginProbe()
        refs = [weakref.ref(plugin) for plugin in (instrument, effect, master)]
        engine.tracks[0] = InstrumentTrack(
            "probe", "/tmp/probe.vst3", instrument, effects=[effect],
            source_type="vcv",
        )
        engine.master_effects.append(master)
        del instrument, effect, master
        try:
            engine.shutdown()
            self.assertTrue(all(ref() is None for ref in refs))
            self.assertEqual(released_on, [threading.get_ident()] * 3)
            engine.shutdown()
            self.assertEqual(len(released_on), 3)
        finally:
            engine.shutdown()


if __name__ == "__main__":
    unittest.main()
