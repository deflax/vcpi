"""CLI client that connects to a running vcpi server over a Unix socket.

Usage::

    python main.py cli [--socket PATH]

Default PATH is auto-selected:
  $XDG_RUNTIME_DIR/vcpi/vcpi.sock
  fallback: /tmp/vcpi-<uid>/vcpi.sock
  root fallback: /run/vcpi/vcpi.sock

Or directly::

    python -c "from vcpi.client import connect; connect()"
"""

from __future__ import annotations

import json
import socket
import sys
from collections.abc import Iterable
from pathlib import Path
from threading import Lock

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app, set_app
from prompt_toolkit.application.run_in_terminal import in_terminal
from prompt_toolkit.completion import Completer, Completion, CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.filters import Condition, has_completions, has_focus, is_done
from prompt_toolkit.formatted_text import FormattedText, fragment_list_width
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, FloatContainer, FormattedTextControl, HSplit, Layout, Window
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.text import Text

from vcpi._branding import DISPLAY_NAME
from vcpi.commands.audio_setup import AUDIO_SETUP_REQUEST
from vcpi.commands.clock_panel import CLOCK_PANEL_REQUEST
from vcpi.commands.deck_panel import DECK_PANEL_REQUEST
from vcpi.commands.hints import command_hint
from vcpi.commands.loop_panel import LOOP_PANEL_REQUEST
from vcpi.commands.midi_setup import MIDI_SETUP_REQUEST
from vcpi.commands.mixer import MIXER_PANEL_REQUEST
from vcpi.commands.parameter_panel import PARAMETER_PANEL_REQUEST
from vcpi.commands.sequencer_panel import SEQUENCER_PANEL_REQUEST
from vcpi.commands.sessions_panel import SESSIONS_PANEL_REQUEST
from vcpi.commands.signal_panel import SIGNAL_PANEL_REQUEST
from vcpi.commands.track_setup import TRACK_SETUP_REQUEST
from vcpi.presentation.client_display import display_response
from vcpi.presentation.command_completion import MUTED_PROMPT_TEXT, completion_row
from vcpi.presentation.flow_display import display_flow
from vcpi.presentation.logo import logo_colour
from vcpi.presentation.show_request import parse_show
from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui import PANEL_SHORTCUTS
from vcpi.paths import DEFAULT_SOCK_PATH, connect_socket

# Must match the sentinel used by server.py
END_OF_RESPONSE = "\x00"
CONFIRMATION_REQUEST = "\x04"

_PROMPT_TEXT = f"{DISPLAY_NAME}> "
_PROMPT = FormattedText([
    (f"#{bytes(logo_colour(i, i, 3, 3)).hex()}", letters)
    for i, letters in enumerate((DISPLAY_NAME[:1], DISPLAY_NAME[1:2], DISPLAY_NAME[2:]))
] + [("", _PROMPT_TEXT[len(DISPLAY_NAME):])])


def _prompt_hint() -> str:
    buffer = get_app().current_buffer
    if buffer.name != DEFAULT_BUFFER or buffer.complete_state is not None:
        return ""
    return command_hint(buffer.document.text_before_cursor)


def _install_command_toolbar(layout: Layout, shortcuts: ConditionalContainer | None) -> None:
    # Keep PromptSession's buffer and bindings, but replace its floating menus.
    for container in layout.walk():
        if isinstance(container, FloatContainer):
            container.floats[:] = [
                item for item in container.floats
                if not isinstance(item.content, (CompletionsMenu, MultiColumnCompletionsMenu))
            ]

    def suggestions() -> FormattedText:
        app = get_app()
        width = app.output.get_size().columns - 2
        return FormattedText([("", " "), *completion_row(app.current_buffer.complete_state, width)])

    completions = ConditionalContainer(
        Window(FormattedTextControl(suggestions), height=1, wrap_lines=False),
        filter=has_focus(DEFAULT_BUFFER) & has_completions & ~is_done,
    )
    layout.container = HSplit([completions, shortcuts, layout.container] if shortcuts is not None
                              else [completions, layout.container])


def _panel_navigation(completer: CommandCompleter) -> tuple[KeyBindings, ConditionalContainer]:
    bindings = KeyBindings()
    panel_running = False

    @Condition
    def empty_command() -> bool:
        buffer = get_app().current_buffer
        return not buffer.text.strip() and buffer.complete_state is None

    @bindings.add("enter", filter=has_focus(DEFAULT_BUFFER) & empty_command)
    def ignore_empty_command(event) -> None:
        # An empty Enter should not close and recreate the prompt and toolbar.
        if event.current_buffer.text:
            event.current_buffer.document = Document()

    def request(protocol: str, data: dict[str, object]) -> list[str]:
        lines = completer.exchange(protocol + " " + json.dumps(data))
        if lines is None:
            raise ConnectionError("daemon closed the connection before completing its response")
        return lines

    def open_panel(app, initial: str) -> None:
        nonlocal panel_running
        if panel_running:
            return
        from vcpi.presentation.tui.audio_setup import AudioSetup
        from vcpi.presentation.tui.clock import ClockPanel
        from vcpi.presentation.tui.decks import DecksPanel
        from vcpi.presentation.tui.loop_recorder import LoopRecorderPanel
        from vcpi.presentation.tui.midi_setup import MidiSetup
        from vcpi.presentation.tui.mixer import MixerPanel
        from vcpi.presentation.tui.panels import run_panels
        from vcpi.presentation.tui.parameters import ParameterPanel
        from vcpi.presentation.tui.sequencer import SequencerPanel
        from vcpi.presentation.tui.sessions import SessionsPanel
        from vcpi.presentation.tui.signal_check import SignalCheckPanel
        from vcpi.presentation.tui.track_setup import TrackSetup

        pages = {
            "f2": (AUDIO_SETUP_REQUEST, AudioSetup),
            "f3": (MIDI_SETUP_REQUEST, MidiSetup),
            "f4": (TRACK_SETUP_REQUEST, TrackSetup),
            "f5": (MIXER_PANEL_REQUEST, MixerPanel),
            "f6": (PARAMETER_PANEL_REQUEST, ParameterPanel),
            "f7": (DECK_PANEL_REQUEST, DecksPanel),
            "f8": (LOOP_PANEL_REQUEST, LoopRecorderPanel),
            "f9": (CLOCK_PANEL_REQUEST, ClockPanel),
            "f10": (SEQUENCER_PANEL_REQUEST, SequencerPanel),
            "f11": (SIGNAL_PANEL_REQUEST, SignalCheckPanel),
            "f12": (SESSIONS_PANEL_REQUEST, SessionsPanel),
        }
        prompt = Text.assemble(*((part, style) for style, part in _PROMPT))

        def edit_prompt(key: KeyPress) -> None:
            with set_app(app):
                if key.key == Keys.ControlC:
                    app.current_buffer.reset()
                    app.current_buffer.load_history_if_not_yet_loaded()
                    return
                app.key_processor.feed(key)
                app.key_processor.process_keys()

        panel_running = True

        async def open_panel() -> None:
            nonlocal panel_running
            try:
                async with in_terminal():
                    keys = await run_panels(pages, initial, prompt, request, app.current_buffer, edit_prompt)
                if keys:
                    app.key_processor.feed_multiple(keys, first=True)
                    app.key_processor.process_keys()
            except OSError as exc:
                app.exit(exception=exc)
            finally:
                panel_running = False

        app.create_background_task(open_panel())

    def on_key(event) -> None:
        open_panel(event.app, event.key_sequence[-1].key.value)

    shortcuts = FormattedText()
    for key, label, color in PANEL_SHORTCUTS:
        if key == "f1":
            continue
        bindings.add(key)(on_key)
        shortcuts.extend(((color, key.upper()), ("", f" {label} ")))
    width = fragment_list_width(shortcuts)
    split = (len(shortcuts) // 2 + 1) // 2 * 2
    wide = ((shortcuts, width),)
    wrapped = tuple((row, fragment_list_width(row)) for row in (shortcuts[:split], shortcuts[split:]))

    def toolbar_text() -> FormattedText:
        hint = _prompt_hint()
        columns = get_app().output.get_size().columns
        bar = FormattedText([("class:bottom-toolbar.text", hint), ("", "\n")]) if hint else FormattedText()
        for i, (row, row_width) in enumerate(wide if columns >= width else wrapped):
            if i:
                bar.append(("", "\n"))
            if row_width < columns:
                bar.append(("", " " * (columns - row_width)))
            bar.extend(row)
        return bar

    # Keep shortcuts visible even on terminals without a cursor-position report.
    toolbar = ConditionalContainer(
        Window(FormattedTextControl(toolbar_text), style="class:bottom-toolbar",
               dont_extend_height=True, wrap_lines=False),
        filter=~is_done,
    )
    return bindings, toolbar


def connect(sock_path: str | Path | None = None, *, panels: bool = True):
    """Connect to the vcpi server and run an interactive REPL."""
    path = Path(sock_path) if sock_path else DEFAULT_SOCK_PATH

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connect_socket(sock, path)
    except OSError as e:
        sock.close()
        if isinstance(e, FileNotFoundError):
            print(terminal_literal(f"Error: socket {path} not found. Is the server running?"), file=sys.stderr)
        else:
            print(terminal_literal(f"Error: cannot connect to {path}: {e}"), file=sys.stderr)
        if isinstance(e, ConnectionRefusedError):
            print("The daemon may still be shutting down.", file=sys.stderr)
        sys.exit(1)

    # Only LF frames the protocol. Preserve embedded CR for literal display.
    rfile = sock.makefile("r", encoding="utf-8", errors="replace", newline="\n")
    wfile = sock.makefile("w", encoding="utf-8")

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    console = Console() if interactive else None

    try:
        # Keep socket cleanup active during banner and completion requests too.
        if not _read_response(rfile, console):
            print("Error: daemon closed the connection before its banner. "
                  "The client limit may be reached.", file=sys.stderr)
            sys.exit(1)
        if interactive:
            history_path = Path("~/.config/vcpi/history").expanduser()
            history_path.parent.mkdir(parents=True, exist_ok=True)
        completer = CommandCompleter(rfile, wfile) if interactive else None
        navigation = _panel_navigation(completer) if completer is not None and panels else None
        bindings = (navigation[0] if navigation else KeyBindings()) if interactive else None
        if bindings is not None:
            @bindings.add("escape", filter=has_focus(DEFAULT_BUFFER) & has_completions)
            def cancel_completion(event) -> None:
                event.current_buffer.cancel_completion()

        session = (
            PromptSession(
                completer=completer,
                history=FileHistory(history_path),
                complete_while_typing=False,
                reserve_space_for_menu=0,
                key_bindings=bindings,
                bottom_toolbar=None if navigation else _prompt_hint,
                style=Style.from_dict({
                    "bottom-toolbar": "noreverse",
                    "bottom-toolbar.text": MUTED_PROMPT_TEXT,
                }),
            )
            if interactive else None
        )
        if session is not None:
            _install_command_toolbar(session.layout, navigation[1] if navigation else None)
        while True:
            try:
                line = session.prompt(_PROMPT) if session else input(_PROMPT_TEXT)
            except KeyboardInterrupt:
                # Ctrl-C: cancel current input line and keep the client open.
                print()
                continue
            except EOFError:
                # Ctrl-D -> disconnect gracefully
                print()
                break

            if "\n" in line or "\r" in line:
                print("Error: submit one command at a time; embedded newlines are not allowed.",
                      file=sys.stderr)
                continue

            command = line.strip().split(maxsplit=1)
            if console is not None and command and command[0] == "show":
                try:
                    view = parse_show(command[1] if len(command) > 1 else "")
                    snapshot = _fetch_flow_snapshot(rfile, wfile, live_audio=view == "audio")
                    display_flow(console, snapshot, view)
                    continue
                except ValueError as error:
                    console.print(terminal_literal(f"Error: {error}"), markup=False, style="bold red")
                    continue

            wfile.write(line + "\n")
            wfile.flush()

            if not _read_response(rfile, console, line, wfile=wfile):
                raise ConnectionError("daemon closed the connection before completing its response")

            if len(command) == 1 and command[0] in {"quit", "exit", "shutdown", "EOF"}:
                # Explicit disconnect command completed.
                break

    except OSError as error:
        print(terminal_literal(f"Error: {error}"), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print()
    finally:
        try:
            wfile.close()
        except OSError:
            pass
        try:
            rfile.close()
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


class CommandCompleter(Completer):
    """Request the daemon's cached-state completions over the command stream."""

    def __init__(self, rfile, wfile):
        super().__init__()
        self.rfile = rfile
        self.wfile = wfile
        self._stream_lock = Lock()

    def exchange(self, line: str) -> list[str] | None:
        # Panel refreshes can run concurrently with completion while editing.
        with self._stream_lock:
            self.wfile.write(line + "\n")
            self.wfile.flush()
            return _read_response_lines(self.rfile)

    def get_completions(
        self, document: Document, complete_event: CompleteEvent,
    ) -> Iterable[Completion]:
        before = document.text_before_cursor
        try:
            lines = self.exchange("\x01" + json.dumps(before))
        except (OSError, ValueError):
            return

        if lines is None or len(lines) != 1:
            return
        try:
            response = json.loads(lines[0])
        except (ValueError, TypeError):
            return
        if not isinstance(response, dict) or set(response) != {"start_position", "matches"}:
            return
        start = response["start_position"]
        matches = response["matches"]
        if type(start) is not int or not -len(before) <= start <= 0:
            return
        if not isinstance(matches, list) or any(not isinstance(name, str) for name in matches):
            return

        for name in matches:
            if terminal_literal(name) == name:
                yield Completion(name + " ", start_position=start, display=name)


def _read_response(rfile, console: Console | None = None, command: str = "", *, wfile=None) -> bool:
    """Display one response and answer a playlist confirmation if requested."""
    while True:
        lines = _read_response_lines(rfile)
        if lines is None:
            return False
        confirm = wfile is not None and lines[:1] == [CONFIRMATION_REQUEST]
        if confirm:
            lines = lines[1:]
        if console is not None:
            display_response(console, command, lines)
        else:
            for line in lines:
                print(terminal_literal(line))
        if not confirm:
            return True

        try:
            answer = input("Load playlist? [y/N] ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print()
            answer = ""
        wfile.write(CONFIRMATION_REQUEST + ("yes" if answer in {"y", "yes"} else "no") + "\n")
        wfile.flush()


def _fetch_flow_snapshot(rfile, wfile, *, live_audio: bool = False) -> dict:
    """Consume a complete response before reporting a malformed flow snapshot."""
    wfile.write("\x02audio\n" if live_audio else "\x02\n")
    wfile.flush()
    lines = _read_response_lines(rfile)
    if lines is None:
        raise OSError("server disconnected")
    try:
        snapshot = json.loads("\n".join(lines))
    except ValueError as error:
        raise ValueError("\n".join(lines) or "empty flow response") from error
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("title"), str):
        raise ValueError("invalid flow snapshot")
    sections = snapshot.get("sections")
    if not isinstance(sections, list) or not sections:
        raise ValueError("invalid flow sections")
    for section in sections:
        if not isinstance(section, dict):
            raise ValueError("invalid flow section")
        if any(not isinstance(section.get(key), str) for key in ("id", "title")):
            raise ValueError("invalid flow section heading")
        columns, rows = section.get("columns"), section.get("rows")
        if (not isinstance(columns, list) or not columns
                or any(not isinstance(column, str) for column in columns)
                or not isinstance(rows, list)
                or any(not isinstance(row, list) or len(row) != len(columns)
                       or any(not isinstance(cell, str) for cell in row) for row in rows)):
            raise ValueError("invalid flow table")
        parent = section.get("parent")
        if parent is not None and not isinstance(parent, str):
            raise ValueError("invalid flow parent")
        if "description" in section and not isinstance(section["description"], str):
            raise ValueError("invalid flow description")
        states = section.get("cell_states")
        if states is not None and (
                not isinstance(states, list) or len(states) != len(rows)
                or any(not isinstance(row, list) or len(row) != len(columns)
                       or any(state not in (None, "healthy", "warning", "error", "neutral")
                              for state in row) for row in states)):
            raise ValueError("invalid flow cell states")
        gains = section.get("gain_values")
        if gains is not None and (not isinstance(gains, dict)
                                  or any(not isinstance(value, str) for value in gains.values())):
            raise ValueError("invalid overview gain values")
    return snapshot


def _read_response_lines(rfile) -> list[str] | None:
    """Read one protocol response and return all lines before sentinel."""
    lines: list[str] = []
    while True:
        line = rfile.readline()
        if not line:
            # EOF -- server closed the connection
            return None
        line = line.rstrip("\n")
        if line == END_OF_RESPONSE:
            return lines
        lines.append(line)
