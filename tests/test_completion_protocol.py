"""Daemon completion framing and prompt insertion without native audio or a TTY."""

import io
import json
import shlex
import socket
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, call, patch

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from _test_context import enter_context

from vcpi.audio.protocol import CUE_PEAKS_OFFSET, DIRECT_PEAKS_OFFSET, HEALTH_SIZE
from vcpi.audio_state import ParameterSnapshot, PluginSnapshot
from vcpi.client import CommandCompleter, _read_response_lines, connect
from vcpi.commands.hints import command_hint
from vcpi.host import VcpiCore
from vcpi.server import VcpiServer


class _CachedEngine:
    def __init__(self):
        plugin = PluginSnapshot(1, parameters={
            "mode": ParameterSnapshot(kind="enum", valid_values=("Quiet Mode", "Loud Mode")),
        }, values={"mode": "Quiet Mode"})
        self.tracks = [SimpleNamespace(plugin=plugin, effects=[], source_type="vcv"), *[None] * 7]
        self.master_effects = []
        self.devices = [{"name": "Output", "max_output_channels": 2,
                         "selector": "Output", "hostapi_name": "ALSA"}]
        self.device_read_threads = []

    @property
    def audio_devices(self):
        self.device_read_threads.append(threading.current_thread())
        return self.devices

    def __getattr__(self, name):
        raise AssertionError(f"completion must not access native engine operation {name}")


class CompletionProtocolTests(unittest.TestCase):
    def setUp(self):
        self.engine = _CachedEngine()
        self.host = SimpleNamespace(engine=self.engine, outputs=SimpleNamespace(devices=lambda direction: self.engine.audio_devices))
        self.server = VcpiServer(cast(VcpiCore, cast(object, self.host)))
        self.sock, peer = socket.socketpair()
        self.sock.settimeout(2)
        self.rfile = self.sock.makefile("r", encoding="utf-8")
        self.wfile = self.sock.makefile("w", encoding="utf-8")
        self.handler = threading.Thread(target=self.server._handle_client, args=(peer,), daemon=True)
        self.handler.start()
        self.addCleanup(self._close_connection)
        self.banner = _read_response_lines(self.rfile) or []
        self.completer = CommandCompleter(self.rfile, self.wfile)

    def _close_connection(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.wfile.close()
        self.rfile.close()
        self.sock.close()
        self.handler.join(timeout=2)

    def _dispatch_pending(self):
        # The socket reader queues work; the test's main thread executes it.
        request = self.server._cmd_queue.get(timeout=2)
        self.server._cmd_queue.put(request)
        self.server._drain_commands()

    def _request(self, line):
        self.wfile.write(line + "\n")
        self.wfile.flush()
        self._dispatch_pending()
        return _read_response_lines(self.rfile)

    def _complete(self, document):
        result = []
        errors = []

        def request():
            try:
                result.extend(self.completer.get_completions(document, CompleteEvent(completion_requested=True)))
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=request, daemon=True)
        thread.start()
        self._dispatch_pending()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive(), "completion response did not finish")
        if errors:
            raise errors[0]
        return result

    def test_root_and_arguments_share_framed_stream_with_normal_commands(self):
        self.assertRegex("\n".join(self.banner), r"(?m)^Revision: \S")
        self.assertIn("License: AGPL-3.0 (see LICENSE); no warranty.", self.banner)
        self.assertIn("Source: https://github.com/deflax/vcpi", self.banner)
        root = self._complete(Document(""))
        self.assertIn("seq ", [item.text for item in root])
        self.assertIn("status ", [item.text for item in self._complete(Document("sta"))])
        options = self._complete(Document("debug o"))
        self.assertEqual([item.text for item in options], ["off ", "on "])
        self.assertIn("mode = Quiet Mode", "\n".join(self._request("get 1 mode")))
        self.assertEqual(self._complete(Document("status ")), [])
        self.assertIn("mode = Quiet Mode", "\n".join(self._request("get 1 mode")))

    def test_signal_reads_bypass_dispatch_and_keep_command_framing(self):
        self.engine._closed = False
        self.engine._failure = None
        self.host.outputs.master_route = None
        self.engine.tracks[0].name = "A\n\x00" + "b" * 1000
        self.engine.tracks[2] = SimpleNamespace(name="")
        health = self.engine._health = [0.0] * HEALTH_SIZE
        health[0] = 1.0
        health[CUE_PEAKS_OFFSET + 1] = 1.0  # No longer a loaded track.
        self.sock.sendall(b"\x05\n")
        self.assertEqual(json.loads(_read_response_lines(self.rfile)[0]), {
            "running": True, "fault": False, "master_routed": False, "master_peak": 0.0, "tracks": [],
        })

        health[CUE_PEAKS_OFFSET] = 0.5
        health[DIRECT_PEAKS_OFFSET + 2] = 0.25
        self.sock.sendall(b"\x05\r\n\x05shutdown\n")
        lines = _read_response_lines(self.rfile)
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["tracks"], [
            [1, "A\n\x00" + "b" * 45, 0.0, 0.5, 0.0], [3, "", 0.0, 0.0, 0.25],
        ])
        self.assertTrue(_read_response_lines(self.rfile)[0].startswith("Error:"))
        self.assertIn("mode = Quiet Mode", "\n".join(self._request("get 1 mode")))

    def test_current_cached_state_is_read_only_on_dispatch_thread(self):
        self.assertIn("Output ", [item.text for item in self._complete(Document("set master .out "))])
        self.engine.devices = [{"name": "New output", "max_output_channels": 2,
                                "selector": "New output", "hostapi_name": "ALSA"}]
        self.assertIn("'New output' ", [item.text for item in self._complete(Document("set master .out "))])
        buffer = Buffer(document=Document('set master .out "New'))
        buffer.apply_completion(self._complete(buffer.document)[0])
        self.assertEqual(shlex.split(buffer.text), ["set", "master", ".out", "New output"])
        self.assertTrue(self.engine.device_read_threads)
        self.assertTrue(all(thread is threading.current_thread()
                            for thread in self.engine.device_read_threads))
        self.assertEqual(self.engine.tracks[0].plugin.values, {"mode": "Quiet Mode"})

    def test_completion_inserts_at_cursor_and_preserves_text_after_it(self):
        before = "debug o"
        document = Document(before + "TAIL", cursor_position=len(before))
        selected = next(item for item in self._complete(document) if item.text == "off ")
        buffer = Buffer(document=document)
        buffer.apply_completion(selected)
        self.assertEqual(buffer.text, "debug off TAIL")
        self.assertEqual(buffer.cursor_position, len("debug off "))

    def test_incomplete_quote_is_replaced_by_parseable_enum_choice(self):
        before = 'set 1 mode "Qu'
        document = Document(before + "TAIL", cursor_position=len(before))
        choices = self._complete(document)
        self.assertEqual(len(choices), 1)
        buffer = Buffer(document=document)
        buffer.apply_completion(choices[0])
        self.assertEqual(shlex.split(buffer.text[:buffer.cursor_position]), ["set", "1", "mode", "Quiet Mode"])
        self.assertEqual(buffer.text[buffer.cursor_position:], "TAIL")
        self.assertIn("mode = Quiet Mode", "\n".join(self._request("get 1 mode")))

    def test_internal_requests_cannot_execute_commands_and_errors_keep_alignment(self):
        for payload in ('{"before":"shutdown"}', '"unterminated', "null", "42"):
            with self.subTest(payload=payload):
                lines = self._request("\x01" + payload)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("Error:"), lines)
                self.assertIn("mode = Quiet Mode", "\n".join(self._request("get 1 mode")))
        for before in ("quit", "shutdown", "shutdown\nquit", "set 1 mode Loud Mode"):
            with self.subTest(before=before):
                lines = self._request("\x01" + json.dumps(before))
                self.assertEqual(len(lines), 1)
                reply = json.loads(lines[0])
                self.assertEqual(set(reply), {"start_position", "matches"})
                self.assertIn("mode = Quiet Mode", "\n".join(self._request("get 1 mode")))
        self.assertEqual(self._request("quit"), ["[Host] Disconnected."])
        self.assertIsNone(_read_response_lines(self.rfile))


class CommandHintTests(unittest.TestCase):
    def test_hints_describe_targets_parameters_and_values(self):
        examples = {
            "set ": "track 1–16, master, or cue",
            "set 3 ": "Choose a parameter",
            "set 3 .mute o": "Set mute: on or off",
            "set 3 .gain ": "gain (0 to 1)",
            "set 3 fx ": "1-based effect index",
            'set 3 fx 2 "Dry Wet" ': "Enter a value",
            "set master 2 ": "Choose a parameter",
            "set cue .mix ": "mix (0 to 1)",
            "track 3 deck seek 2": "position in seconds",
            'track 3 deck "song.wav" --bpm-hint ': "60–200 BPM",
        }
        for before, fragment in examples.items():
            with self.subTest(before=before):
                self.assertIn(fragment, command_hint(before))

    def test_route_hints_handle_partial_and_complete_quoted_endpoints(self):
        self.assertIn("audio endpoint", command_hint('set master .out "USB '))
        self.assertIn("left channel", command_hint('set master .out "USB Interface" '))
        self.assertIn("right channel", command_hint('set master .out "USB Interface" 1 '))
        self.assertEqual(command_hint("set master .out off "), "")

    def test_no_hint_when_there_is_no_argument_to_describe(self):
        for before in ("", " ", "set", "unknown ", "status ", "set 17 ",
                       "set 3 .gain 0.5 ", "track 3 deck seek 12 ", "track master deck seek "):
            with self.subTest(before=before):
                self.assertEqual(command_hint(before), "")


class ClientSubmissionTests(unittest.TestCase):
    def prepare_client(self, replies):
        self.output = enter_context(self, redirect_stdout(io.StringIO()))
        self.errors = enter_context(self, redirect_stderr(io.StringIO()))
        enter_context(self, patch("vcpi.client.connect_socket"))
        sock = enter_context(self, patch("vcpi.client.socket.socket")).return_value
        self.writer = Mock()
        sock.makefile.side_effect = [io.StringIO("Ready\n\x00\n" + replies), self.writer]

    def prompt(self, *commands):
        enter_context(self, patch("sys.stdin.isatty", return_value=True))
        enter_context(self, patch.object(self.output, "isatty", return_value=True))
        enter_context(self, patch("vcpi.client.Path.mkdir"))
        session = enter_context(self, patch("vcpi.client.PromptSession")).return_value
        session.prompt.side_effect = (*commands, EOFError)

    def test_multiline_prompt_is_rejected_before_command_or_show_dispatch(self):
        self.prepare_client("Still aligned\n\x00\n")
        self.prompt("status\nshutdown", "show\n1", "save\rquit", "status")
        connect()
        self.assertEqual(self.writer.write.call_args_list, [call("status\n")])
        self.assertEqual(self.errors.getvalue().count("embedded newlines"), 3)
        self.assertIn("Still aligned", self.output.getvalue())

    def test_plain_client_quotes_external_controls_but_keeps_response_lines(self):
        self.prepare_client("  Café [bold]\x1b\x07\n  File\rname\x9b\n\x00\n")
        with patch("sys.stdin", io.StringIO("status\n")):
            connect()
        self.assertIn("  Café [bold]\\x1b\\x07\n  File\\rname\\x9b\n", self.output.getvalue())

    def test_show_error_quotes_unstructured_daemon_text(self):
        self.prepare_client("Bad\x1b metadata\x08\n\x00\n")
        self.prompt("show")
        connect()
        self.assertIn(r"Bad\x1b metadata\x08", self.output.getvalue())

    def test_piped_command_requires_a_complete_reply(self):
        self.prepare_client("done\n\x00\nunfinished\n")
        with patch("sys.stdin", io.StringIO("status\nsave\nshutdown\n")), \
                self.assertRaises(SystemExit) as failure:
            connect()
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("closed the connection", self.errors.getvalue())
        self.assertEqual(self.writer.write.call_args_list, [call("status\n"), call("save\n")])

    def test_broken_pipe_fails_without_reading_more_commands(self):
        self.prepare_client("")
        self.writer.flush.side_effect = BrokenPipeError("broken pipe")
        with patch("sys.stdin", io.StringIO("status\nshutdown\n")), \
                self.assertRaises(SystemExit) as failure:
            connect()
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("broken pipe", self.errors.getvalue())
        self.writer.write.assert_called_once_with("status\n")

    def test_interactive_show_disconnect_is_fatal(self):
        self.prepare_client("")
        self.prompt("show", "shutdown")
        with self.assertRaises(SystemExit) as failure:
            connect()
        self.assertEqual(failure.exception.code, 1)
        self.writer.write.assert_called_once_with("\x02\n")

    def test_acknowledged_disconnect_ends_the_command_stream_successfully(self):
        for command in ("quit", "exit", "shutdown", "EOF"):
            with self.subTest(command=command), patch("sys.stdin", io.StringIO(f"{command}\nstatus\n")):
                self.prepare_client("Goodbye\n\x00\n")
                connect()
                self.assertIn("Goodbye", self.output.getvalue())
                self.assertEqual(self.errors.getvalue(), "")
                self.writer.write.assert_called_once_with(command + "\n")

    def test_rejected_uppercase_commands_do_not_end_piped_input(self):
        unknown = "".join(f"*** Unknown syntax: {command}\n\x00\n"
                          for command in ("SHUTDOWN", "QUIT", "EXIT"))
        self.prepare_client(unknown + "Still connected\n\x00\n")
        with patch("sys.stdin", io.StringIO("SHUTDOWN\nQUIT\nEXIT\nstatus\n")):
            connect()
        self.assertIn("Still connected", self.output.getvalue())
        self.assertEqual(self.writer.write.call_args_list,
                         [call(command + "\n") for command in ("SHUTDOWN", "QUIT", "EXIT", "status")])


class CompletionReplyBoundaryTests(unittest.TestCase):
    def test_invalid_replies_are_silent_fully_consumed_and_never_commands(self):
        invalid_frames = (
            "Error: unsupported request\n",
            '{"matches": [\n',
            '{}\n',
            '[]\n',
            '{"start_position": true, "matches": []}\n',
            '{"start_position": -99, "matches": ["wrong"]}\n',
            '{"start_position": 1, "matches": []}\n',
            '{"start_position": 0, "matches": [7]}\n',
            '{"start_position": 0, "matches": [], "extra": 1}\n',
            '{"start_position": 0, "matches": []}\nunexpected output\n',
        )
        for frame in invalid_frames:
            with self.subTest(frame=frame):
                reader = io.StringIO(frame + "\x00\nnormal command result\n\x00\n")
                writer = io.StringIO()
                completer = CommandCompleter(reader, writer)
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    suggestions = list(completer.get_completions(Document("sta"), CompleteEvent()))
                self.assertEqual(suggestions, [])
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(writer.getvalue(), '\x01"sta"\n')
                self.assertEqual(_read_response_lines(reader), ["normal command result"])

    def test_controls_cannot_be_displayed_or_inserted_as_completions(self):
        frame = json.dumps({"start_position": 0, "matches": ["Safe", "Bad\x1b", "Bad\x9b"]})
        completer = CommandCompleter(io.StringIO(frame + "\n\x00\n"), io.StringIO())
        suggestions = list(completer.get_completions(Document(""), CompleteEvent()))
        self.assertEqual([item.text for item in suggestions], ["Safe "])

    def test_closed_or_unframed_stream_yields_no_suggestions(self):
        for text in ("", '{"start_position": 0, "matches": []}\n'):
            with self.subTest(text=text):
                completer = CommandCompleter(io.StringIO(text), io.StringIO())
                self.assertEqual(list(completer.get_completions(Document(""), CompleteEvent())), [])
        reader, writer = io.StringIO(), io.StringIO()
        writer.close()
        self.assertEqual(list(CommandCompleter(reader, writer).get_completions(Document(""), CompleteEvent())), [])
        reader, writer = io.StringIO(), io.StringIO()
        reader.close()
        self.assertEqual(list(CommandCompleter(reader, writer).get_completions(Document(""), CompleteEvent())), [])


if __name__ == "__main__":
    unittest.main()
