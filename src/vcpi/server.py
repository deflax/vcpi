"""Unix socket server for vcpi.

Runs VcpiCore headless and accepts CLI connections over a Unix domain socket.
Each connected client gets its own reader thread sharing the same core
instance.  The protocol is line-oriented text:

  client -> server:  one command per line (UTF-8)
  server -> client:  output lines, terminated by a sentinel line

  Completion requests use ``\\x01`` followed by a JSON string containing the
  text before the cursor. Their response is one JSON object line, terminated
  by the same sentinel, and is never dispatched as a CLI command.

  The exact ``\\x02`` request fetches a cached flow snapshot for Rich client
  views; ``\\x02audio`` includes live audio diagnostics for the audio view.
  Both return one JSON object with the same framing and are not CLI commands.

  ``\\x03`` followed by a JSON object is the connection-owned benchmark
  control protocol (start/sample/stop), using the same sentinel framing.

  A ``\\x04`` line at the start of a response requests confirmation.
  Answer with ``\\x04yes`` or ``\\x04no`` on the same connection.

The sentinel is a NUL byte on its own line (``\\x00\\n``).  The client reads
lines until it sees the sentinel, then prints everything before it and
prompts for the next command.

Command execution happens on the **main thread** to preserve ordered control
requests to the native audio ownership processes. Per-client reader threads
enqueue commands and block until the main thread has executed them and posted
the result.
"""

from __future__ import annotations

import io
import json
import logging
import os
import queue
import signal
import socket
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from vcpi.host import VcpiCore
from vcpi.commands.audio_setup import AUDIO_SETUP_REQUEST, audio_setup_request
from vcpi.commands.cli import Confirmation, HostCLI
from vcpi.commands.clock_panel import CLOCK_PANEL_REQUEST, clock_panel_request
from vcpi.commands.completion import complete_line
from vcpi.commands.deck_panel import DECK_PANEL_REQUEST, deck_panel_request
from vcpi.commands.loop_panel import LOOP_PANEL_REQUEST, loop_panel_request
from vcpi.commands.midi_setup import MIDI_SETUP_REQUEST, midi_setup_request
from vcpi.commands.mixer import MIXER_PANEL_REQUEST, mixer_panel_request
from vcpi.commands.parameter_panel import PARAMETER_PANEL_REQUEST, parameter_panel_request
from vcpi.commands.sequencer_panel import SEQUENCER_PANEL_REQUEST, sequencer_panel_request
from vcpi.commands.sessions_panel import SESSIONS_PANEL_REQUEST, sessions_panel_request
from vcpi.commands.signal_panel import SIGNAL_PANEL_REQUEST, signal_panel_request
from vcpi.commands.track_setup import TRACK_SETUP_REQUEST, track_setup_request
from vcpi.paths import DEFAULT_SOCK_PATH, socket_directory_owner
from vcpi.presentation.signal_flow import build_audio_snapshot, build_flow_snapshot

if TYPE_CHECKING:
    from vcpi.commands.sessions_panel import SessionConfirmation
    from vcpi.commands.track_setup import TrackSetupConfirmation
    from vcpi.presentation.screen_web import WebDisplay

# Sentinel that marks the end of a command's output.
END_OF_RESPONSE = "\x00"
CONFIRMATION_REQUEST = "\x04"
MAX_CLIENTS = 16
MAX_REQUEST_BYTES = 64 * 1024  # Includes the terminating newline.


logger = logging.getLogger(__name__)


class _CommandRequest(NamedTuple):
    """A command submitted by a reader thread for main-thread execution."""
    line: str
    client_id: str
    result: threading.Event
    # Mutable container so the main thread can store the result.
    # [0] = output (str | None), [1] = shutdown_requested (bool)
    result_box: list[str | bool | None]
    disconnected: bool = False
    reply_sent: threading.Event | None = None


class VcpiServer:
    """Headless VcpiCore daemon with a Unix socket control interface."""

    def __init__(self, host: VcpiCore, sock_path: Path = DEFAULT_SOCK_PATH, *,
                 web_display: WebDisplay | None = None, autosave_interval: int = 0):
        self.host = host
        self.sock_path = sock_path
        self._web_display = web_display
        self._autosave_interval = autosave_interval
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False
        self._server_sock: socket.socket | None = None
        self._clients: set[socket.socket] = set()
        self._socket_identity: tuple[int, int] | None = None
        self._running = False
        self._serving_started = False
        # Commands enqueued by reader threads, executed on the main thread.
        self._cmd_queue: queue.Queue[_CommandRequest] = queue.Queue()
        self._benchmark_owner: str | None = None
        self._confirmations: dict[str, Confirmation] = {}
        self._session_confirmations: dict[str, SessionConfirmation] = {}
        self._track_setup_confirmations: dict[str, TrackSetupConfirmation] = {}

    # ------------------------------------------------------------------

    def start(self):
        """Bind the Unix socket and accept connections in a loop.

        The main thread alternates between accepting new connections and
        executing queued commands so that all CLI work (including native
        plugin loading) runs on the main thread.
        """
        # Authentication of a per-user directory must precede even a stale
        # socket probe: never connect to or remove entries in an unsafe one.
        try:
            owner = socket_directory_owner(self.sock_path, create=True)
        except PermissionError as exc:
            raise PermissionError(
                f"{exc}. Use --socket with a trusted, writable directory"
            ) from exc
        self._remove_stale_socket(owner)

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server_sock = listener
        listener.bind(str(self.sock_path))
        bound = self.sock_path.lstat()
        self._socket_identity = (bound.st_dev, bound.st_ino)
        # Keep group access for shared endpoints, including the Pi service.
        os.chmod(self.sock_path, 0o600 if owner is not None else 0o770)
        listener.listen(4)
        listener.settimeout(0.05)

        try:
            if self._web_display is not None:
                self._web_display.start()
            self._serving_started = self._running = True
            logger.info("listening on %s", self.sock_path)
            interval = self._autosave_interval
            next_save = time.monotonic() + interval if interval else None
            while self._running:
                # 1. Accept new connections (non-blocking, short timeout)
                try:
                    conn, _ = listener.accept()
                    self._start_client(conn)
                except socket.timeout:
                    pass
                except OSError:
                    break

                # 2. Execute one batch, even if clients keep refilling the queue.
                self._drain_commands()
                if self._running and self._benchmark_owner is None:
                    self.host.loop_recorder.poll()

                # Use the same main thread as explicit saves and plugin commands.
                if self._running and next_save is not None and time.monotonic() >= next_save:
                    # A master-FX checkpoint pauses the output stream. Keep this
                    # checkpoint due until the benchmark releases its timing lease.
                    if self._benchmark_owner is not None and self.host.engine.master_effects:
                        continue
                    try:
                        self.host.save_session()
                    except Exception:
                        logger.exception("automatic session save failed")
                    next_save = time.monotonic() + interval
        finally:
            self._close_listener()

    def _remove_stale_socket(self, owner: int | None):
        try:
            existing = self.sock_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(existing.st_mode):
            raise FileExistsError(f"refusing to replace non-socket path '{self.sock_path}'")
        if owner is not None and existing.st_uid != owner:
            raise PermissionError(f"unsafe socket owner for '{self.sock_path}'")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(0.1)
            try:
                peer.connect(str(self.sock_path))
            except FileNotFoundError:
                return
            except ConnectionRefusedError:
                pass
            else:
                raise FileExistsError(f"socket '{self.sock_path}' is already accepting connections")
        current = self.sock_path.lstat()
        if (current.st_dev, current.st_ino) != (existing.st_dev, existing.st_ino):
            raise FileExistsError(f"socket path '{self.sock_path}' changed during startup")
        self.sock_path.unlink()

    def _drain_commands(self):
        """Give a full set of clients a turn, then revisit accepts and autosave."""
        for _ in range(MAX_CLIENTS):
            try:
                req = self._cmd_queue.get_nowait()
            except queue.Empty:
                return
            try:
                if req.disconnected:
                    self._confirmations.pop(req.client_id, None)
                    self._session_confirmations.pop(req.client_id, None)
                    self._track_setup_confirmations.pop(req.client_id, None)
                    if (monitor := getattr(getattr(self.host, "midi", None), "monitor", None)) is not None:
                        monitor.close(req.client_id)
                    self._release_benchmark(req.client_id)
                    req.result_box[:] = [None, False]
                    continue
                output, shutdown = self._run_command(req.line, req.client_id)
                req.result_box[:] = [output, shutdown]
            except Exception as exc:
                req.result_box[:] = [f"Error: {exc}\n", False]
                continue
            finally:
                req.result.set()
            if shutdown:
                # Let the reader flush the acknowledgement before a slow save.
                # Teardown failures belong to the daemon, not the command reply.
                if req.reply_sent is not None:
                    req.reply_sent.wait(timeout=0.25)
                self.shutdown()
                return

    def _close_listener(self):
        with self._shutdown_lock:
            self._running = False
            listener, self._server_sock = self._server_sock, None
        self._release_benchmark(self._benchmark_owner)
        if listener is not None:
            try:
                listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                listener.close()
            except OSError:
                pass
        # Keep the socket path until host teardown finishes. New connections
        # fail promptly while the listener is closed.

    def shutdown(self):
        """Stop the server and shut down the host exactly once."""
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
            # Interrupt makefile() reads and blocked writes. The requesting
            # reader has already flushed the shutdown reply in _drain_commands.
            for conn in self._clients:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            while True:
                try:
                    req = self._cmd_queue.get_nowait()
                except queue.Empty:
                    break
                req.result_box[:] = ["  Shutting down vcpi...\n", True]
                req.result.set()

        self._close_listener()
        try:
            if self._web_display is not None:
                self._web_display.close()
        except Exception:
            logger.exception("web display shutdown failed")
        try:
            self.host.shutdown(save=self._serving_started)
        except Exception:
            logger.exception("host shutdown failed")
            raise
        finally:
            if self._socket_identity is not None:
                try:
                    current = self.sock_path.lstat()
                    if (current.st_dev, current.st_ino) == self._socket_identity:
                        self.sock_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.exception("could not remove daemon socket")
                self._socket_identity = None

    # ------------------------------------------------------------------

    def _submit_command(self, line: str, client_id: str,
                        reply_sent: threading.Event) -> tuple[str | None, bool]:
        """Enqueue a command for main-thread execution and block for the result."""
        evt = threading.Event()
        box: list[str | bool | None] = [None, False]
        with self._shutdown_lock:
            if self._shutdown_done:
                return "  Shutting down vcpi...\n", True
            self._cmd_queue.put(_CommandRequest(line, client_id, evt, box, reply_sent=reply_sent))
        _ = evt.wait()
        output, shutdown = box[0], box[1]
        if output is not None and not isinstance(output, str):
            raise RuntimeError("command output must be a string or None")
        if not isinstance(shutdown, bool):
            raise RuntimeError("shutdown flag must be a boolean")
        return output, shutdown

    @staticmethod
    def _write_response(stream, output: str = ""):
        # Keep the wire delimiter out of display text. JSON replies already
        # encode NUL as text, so this also preserves their original values.
        if output:
            stream.write(output.replace(END_OF_RESPONSE, r"\x00"))
            if not output.endswith("\n"):
                stream.write("\n")
        stream.write(END_OF_RESPONSE + "\n")
        stream.flush()

    def _start_client(self, conn: socket.socket):
        """Bound live sessions independently of the listener's pending queue."""
        with self._shutdown_lock:
            if self._shutdown_done or len(self._clients) >= MAX_CLIENTS:
                conn.close()
                return
            self._clients.add(conn)
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket):
        """Serve one connected CLI client (reader thread — I/O only)."""
        client_id = f"client-{uuid.uuid4().hex}"
        logger.info("%s connected", client_id)
        reply_sent = threading.Event()
        try:
            rfile = conn.makefile("rb")
            wfile = conn.makefile("w", encoding="utf-8", errors="backslashreplace")

            # Send the banner on connect
            banner = (HostCLI.intro or "").lstrip("\n")
            self._write_response(wfile, banner + "\n")

            while frame := rfile.readline(MAX_REQUEST_BYTES):
                if not frame.endswith(b"\n"):
                    # Do not dispatch a truncated command or parse its tail as
                    # a second request. No unbounded drain to find the newline.
                    self._write_response(
                        wfile, f"Error: incomplete or oversized request (limit {MAX_REQUEST_BYTES} bytes).")
                    break
                line = frame.rstrip(b"\r\n").decode("utf-8", errors="replace")

                if not line:
                    self._write_response(wfile)
                    continue

                # Submit to main thread and wait for result
                output, shutdown_requested = self._submit_command(line, client_id, reply_sent)

                if output is None:
                    # quit / exit / EOF  -> close this client
                    self._write_response(wfile, "[Host] Disconnected.")
                    logger.info("%s requested disconnect", client_id)
                    break

                self._write_response(wfile, output)

                if shutdown_requested:
                    reply_sent.set()
                    logger.info("%s requested daemon shutdown", client_id)
                    break

        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            logger.warning("%s connection error: %s", client_id, e)
        finally:
            reply_sent.set()
            for stream in (locals().get("rfile"), locals().get("wfile")):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                conn.close()
            except OSError:
                pass
            # Cleanup must run on the control thread, not this socket reader.
            with self._shutdown_lock:
                if not self._shutdown_done:
                    self._cmd_queue.put(_CommandRequest(
                        "", client_id, threading.Event(), [None, False], disconnected=True))
                self._clients.discard(conn)
            logger.info("%s disconnected", client_id)

    def _release_benchmark(self, client_id):
        if client_id is None or self._benchmark_owner != client_id:
            return
        try:
            self.host.engine.request("benchmark", enabled=False)
        except Exception as exc:
            logger.exception("benchmark timing cleanup failed")
            return str(exc)
        finally:
            self._benchmark_owner = None

    def _benchmark_request(self, line, client_id):
        try:
            request = json.loads(line[1:])
            if not isinstance(request, dict) or set(request) != {"action"}:
                raise ValueError("benchmark request requires only an action")
            action = request["action"]
            if action not in {"start", "sample", "stop"}:
                raise ValueError("unknown benchmark action")
            if action == "start":
                if self._benchmark_owner is not None:
                    raise RuntimeError("a benchmark already owns timing on this daemon")
                self._benchmark_owner = client_id
                try:
                    snapshot = self.host.engine.request("benchmark", enabled=True)
                except BaseException:
                    self._release_benchmark(client_id)
                    raise
            else:
                if self._benchmark_owner != client_id:
                    raise RuntimeError("this connection does not own a benchmark")
                if action == "stop":
                    error = self._release_benchmark(client_id)
                    if error is not None:
                        raise RuntimeError(f"timing cleanup failed: {error}")
                    return json.dumps({"ok": True}) + "\n", False
                snapshot = self.host.engine.request("benchmark")
            snapshot["daemon_pid"] = os.getpid()
            snapshot["sampled_at"] = time.monotonic()
            return json.dumps({"ok": True, "snapshot": snapshot}) + "\n", False
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}) + "\n", False

    def _run_command(self, line: str, client_id: str) -> tuple[str | None, bool]:
        """Execute one CLI command and capture its printed output.

        Returns the captured output string, or ``None`` if the command
        requests a disconnect (quit/exit/EOF). The boolean indicates
        whether daemon shutdown was requested.

        Must be called on the main thread.
        """
        if line.startswith("\x03"):
            return self._benchmark_request(line, client_id)
        if line.startswith(AUDIO_SETUP_REQUEST + " "):
            payload = line[len(AUDIO_SETUP_REQUEST) + 1:]
            return json.dumps(audio_setup_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(PARAMETER_PANEL_REQUEST + " "):
            payload = line[len(PARAMETER_PANEL_REQUEST) + 1:]
            return json.dumps(parameter_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(MIXER_PANEL_REQUEST + " "):
            payload = line[len(MIXER_PANEL_REQUEST) + 1:]
            return json.dumps(mixer_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(DECK_PANEL_REQUEST + " "):
            payload = line[len(DECK_PANEL_REQUEST) + 1:]
            return json.dumps(deck_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(MIDI_SETUP_REQUEST + " "):
            payload = line[len(MIDI_SETUP_REQUEST) + 1:]
            return json.dumps(midi_setup_request(self.host, payload, client_id), separators=(",", ":")) + "\n", False
        if line.startswith(TRACK_SETUP_REQUEST + " "):
            payload = line[len(TRACK_SETUP_REQUEST) + 1:]
            response = track_setup_request(self.host, payload, self._track_setup_confirmations, client_id)
            return json.dumps(response, separators=(",", ":")) + "\n", False
        if line.startswith(SESSIONS_PANEL_REQUEST + " "):
            payload = line[len(SESSIONS_PANEL_REQUEST) + 1:]
            response = sessions_panel_request(self.host, payload, self._session_confirmations, client_id)
            return json.dumps(response, separators=(",", ":")) + "\n", False
        if line.startswith(CLOCK_PANEL_REQUEST + " "):
            payload = line[len(CLOCK_PANEL_REQUEST) + 1:]
            return json.dumps(clock_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(SEQUENCER_PANEL_REQUEST + " "):
            payload = line[len(SEQUENCER_PANEL_REQUEST) + 1:]
            return json.dumps(sequencer_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(SIGNAL_PANEL_REQUEST + " "):
            payload = line[len(SIGNAL_PANEL_REQUEST) + 1:]
            return json.dumps(signal_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        if line.startswith(LOOP_PANEL_REQUEST + " "):
            payload = line[len(LOOP_PANEL_REQUEST) + 1:]
            return json.dumps(loop_panel_request(self.host, payload), separators=(",", ":")) + "\n", False
        buf = io.StringIO()

        def defer_confirmation(action: Confirmation):
            self._confirmations[client_id] = action

        cli = HostCLI(self.host, stdout=buf, owns_host=False, confirm=defer_confirmation)
        cli.use_rawinput = False

        if line.startswith("\x01"):
            try:
                before = json.loads(line[1:])
                if not isinstance(before, str):
                    raise ValueError("completion request must contain a JSON string")
                return json.dumps(complete_line(cli, before)) + "\n", False
            except Exception as exc:
                return f"Error: {exc}\n", False

        if line in ("\x02", "\x02audio"):
            try:
                snapshot = build_audio_snapshot(self.host) if line == "\x02audio" else build_flow_snapshot(self.host)
                return json.dumps(snapshot, ensure_ascii=True, separators=(",", ":")) + "\n", False
            except Exception as exc:
                return f"Error: {exc}\n", False

        confirmation = self._confirmations.pop(client_id, None)
        if line.startswith(CONFIRMATION_REQUEST):
            if confirmation is None:
                return "Error: no deck load is awaiting confirmation.\n", False
            if line == CONFIRMATION_REQUEST + "yes":
                return confirmation().replace(CONFIRMATION_REQUEST, r"\x04"), False
            return "  Deck load cancelled.\n", False

        # cmd.Cmd.onecmd() returns True when the command wants to exit.
        stop = cli.onecmd(line)

        output = buf.getvalue().replace(CONFIRMATION_REQUEST, r"\x04")
        if client_id in self._confirmations:
            output = CONFIRMATION_REQUEST + "\n" + output
        shutdown_requested = bool(getattr(cli, "_shutdown_requested", False))

        if shutdown_requested:
            logger.info("cli %s -> shutdown", client_id)
            return output, True

        # quit/exit/EOF tell cmd.Cmd to stop -- but for the *server* we
        # only disconnect this client, we never shut down the host.
        if stop:
            logger.info("cli %s -> disconnect", client_id)
            return None, False

        return output, False


def run_server(host: VcpiCore, sock_path: str | None = None, *, autosave_interval: int):
    """Convenience entry point used by ``main.py``."""
    from vcpi.presentation.screen_dashboard import svg_renderer
    from vcpi.presentation.screen_state import ScreenSampler
    from vcpi.presentation.screen_web import WebDisplay

    path = Path(sock_path) if sock_path else DEFAULT_SOCK_PATH
    display = WebDisplay(svg_renderer(ScreenSampler(host)))
    server = VcpiServer(host, path, web_display=display, autosave_interval=autosave_interval)

    def _shutdown(signum, frame):
        del signum, frame
        if server._shutdown_done:
            return  # A second Ctrl-C must not interrupt resource cleanup.
        logger.info("shutting down")
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.start()
    finally:
        server.shutdown()
