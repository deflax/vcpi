"""Textual dashboard and command prompt for the Unix-socket daemon."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Iterator
from contextlib import suppress
from itertools import cycle
from pathlib import Path
from typing import Any

from prompt_toolkit.history import FileHistory
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import DataTable, Footer, Input, RichLog, Static

from vcpi.client import CONFIRMATION_REQUEST, END_OF_RESPONSE
from vcpi.commands.audio_setup import AUDIO_SETUP_REQUEST
from vcpi.commands.hints import command_hint
from vcpi.paths import DEFAULT_SOCK_PATH, config_dir, connect_socket
from vcpi.presentation.terminal_text import terminal_literal
from vcpi.tui_audio_setup import AudioSetup


_COLUMNS = (("Track", 5), ("Name", 24), ("Source", 6), ("Mute", 4),
            ("Solo", 4), ("Gain", 6), ("Peak (dBFS)", 17))
_TITLES = {"overview": "Overview", "decks": "Decks", "mixer": "Mixer",
           "playlist": "Playlist", "track": "Track Focus", "session": "Session",
           "signal": "Signal Check"}
_DISCONNECT = {"quit", "exit", "EOF", "shutdown"}
_END_FRAME = (END_OF_RESPONSE + "\n").encode()


def _db(value: float | None) -> str:
    return "−∞" if value is None else f"{value:.1f}"


def _meter(peak: float | None) -> Text:
    filled = 0 if peak is None else round(10 * min(1, max(0, (peak + 60) / 60)))
    colour = "red" if peak is not None and peak >= 0 else "green"
    return Text.assemble(("━" * filled, colour), ("─" * (10 - filled), "dim"), f" {_db(peak):>5}")


async def _reply(reader: asyncio.StreamReader) -> list[str]:
    lines: list[str] = []
    while line := await reader.readline():
        if line == _END_FRAME:
            return lines
        lines.append(line[:-1].decode("utf-8", errors="replace"))
    raise ConnectionError("Daemon disconnected")


class _Prompt(Input):
    BINDINGS = [
        Binding("up", "app.history(-1)", show=False),
        Binding("down", "app.history(1)", show=False),
        Binding("tab", "app.complete", show=False),
        Binding("escape", "app.cancel_input", show=False),
        Binding("ctrl+c", "app.cancel_input", show=False),
    ]


class _Mixer(DataTable):
    BINDINGS = [
        Binding("m", "app.switch('mute')", "Mute"),
        Binding("s", "app.switch('solo')", "Solo"),
    ]


class MixerApp(App):
    TITLE = "vcpi dashboard"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    #heading, #status, #label { height: 1; padding: 0 1; }
    #heading { background: $surface; text-style: bold; }
    #dashboard, #tracks { height: 2fr; min-height: 3; }
    #page { height: auto; padding: 0 1; }
    #responses { height: 1fr; min-height: 3; border-top: solid $primary; }
    #command-line { height: 1; }
    #label { width: auto; color: $accent; text-style: bold; }
    #prompt { height: 1; width: 1fr; border: none; padding: 0; }
    #prompt:focus { border: none; }
    """
    BINDINGS = [
        Binding("f2", "audio_setup", "Audio Setup", priority=True),
        Binding("f6", "cycle_focus", "Switch pane", priority=True),
        Binding("ctrl+q", "quit", "Quit client", priority=True),
    ]

    def __init__(self, path: Path):
        super().__init__()
        self.path = path
        self._mixer: dict[str, Any] | None = None
        self._screen: dict[str, Any] | None = None
        self._online = False
        self._confirmation = False
        self._pending: tuple[str, str] | None = None
        self._wake = asyncio.Event()
        self._completion: Iterator[str] | None = None
        self._completion_context: tuple[str, int] | None = None
        self._table = _Mixer(id="tracks", cursor_type="row", zebra_stripes=True)
        self._heading = Static("vcpi dashboard", id="heading", markup=False)
        self._page = Static(id="page", markup=False)
        self._dashboard = VerticalScroll(self._page, id="dashboard")
        self._status = Static("Connecting…", id="status", markup=False)
        self._label = Static("vcpi>", id="label", markup=False)
        self._prompt = _Prompt(id="prompt", select_on_focus=False)
        self._log = RichLog(id="responses", wrap=True, max_lines=3000)
        self._history_file = FileHistory(str(config_dir() / "history"))
        self._history: list[str] = []
        self._history_index = 0
        self._draft = ""

    def compose(self) -> ComposeResult:
        yield self._heading
        yield self._dashboard
        yield self._table
        yield self._log
        yield self._status
        yield Horizontal(self._label, self._prompt, id="command-line")
        yield Footer()

    def on_mount(self) -> None:
        for column, width in _COLUMNS:
            self._table.add_column(column, width=width)
        self._table.display = False
        with suppress(OSError):
            self._history = list(reversed(list(self._history_file.load_history_strings())))
        self._history_index = len(self._history)
        self._prompt.focus()
        self._follow_daemon()

    def _render_snapshot(self, snapshot: dict[str, Any]) -> None:
        previous = self._screen
        if previous == snapshot:
            return
        self._screen = snapshot
        page = snapshot["page"]
        mixer = snapshot["mixer"]
        self._dashboard.display = mixer is None
        if mixer is None and self._table.has_focus:
            self._prompt.focus()
        self._table.display = mixer is not None
        heading = Text(f"vcpi  |  {_TITLES[page]}", style="bold")
        if mixer is not None:
            heading.append(f"  |  {mixer['bpm']:.1f} BPM · "
                           f"{'Playing' if mixer['playing'] else 'Stopped'}  |  Master ")
            heading.append_text(_meter(mixer["master_peak"]))
            heading.append(" dBFS")
            self._render_mixer(mixer)
            if previous is None or previous["page"] != page:
                self._table.move_cursor(row=mixer["focus"] - 1, animate=False)
        elif previous is None or previous["page"] != page or previous["rows"] != snapshot["rows"]:
            rows = Table.grid(padding=(0, 2))
            rows.add_column(style="bold cyan", no_wrap=True, max_width=20)
            rows.add_column()
            for label, value in snapshot["rows"]:
                rows.add_row(Text(terminal_literal(label)), Text(terminal_literal(value)))
            self._page.update(rows)
            if previous is None or previous["page"] != page:
                self._dashboard.scroll_home(animate=False)
        if snapshot["recording"]:
            heading.append(f"  |  {snapshot['recording']}", style="bold red")
        self._heading.update(heading)

    def _render_mixer(self, mixer: dict[str, Any]) -> None:
        previous = self._mixer
        columns = tuple(self._table.columns)
        for number, track in enumerate(mixer["tracks"], 1):
            focused = number == mixer["focus"]
            if (previous is not None and previous["tracks"][number - 1] == track
                    and (previous["focus"] == number) == focused):
                continue
            marker = f"{'▸' if focused else ' '} {number:02}"
            cells = (marker, "—", "", "", "", "", "") if track is None else (
                marker, Text(terminal_literal(track["name"])), track["source"].upper(),
                Text("MUTE", style="yellow") if track["mute"] else "",
                Text("SOLO", style="cyan") if track["solo"] else "",
                _db(track["gain"]), _meter(track["peak"]),
            )
            key = str(number)
            if previous is None:
                self._table.add_row(*cells, key=key)
            else:
                for column, cell in zip(columns, cells):
                    self._table.update_cell(key, column, cell)
        self._mixer = mixer

    def action_audio_setup(self) -> None:
        if isinstance(self.screen, AudioSetup):
            return
        if not self._online or self._pending is not None or self._confirmation:
            self.notify("Wait for the daemon or finish the current command first.", severity="warning")
            return
        self.push_screen(AudioSetup(self._request_audio_setup))

    def _request_audio_setup(self, data: dict[str, object] | None) -> bool:
        payload = "" if data is None else " " + json.dumps(data)
        return self._queue("audio_setup", AUDIO_SETUP_REQUEST + payload)

    def action_cycle_focus(self) -> None:
        if isinstance(self.screen, AudioSetup):
            return
        if self._prompt.has_focus:
            (self._table if self._table.display else self._log).focus()
        elif self._table.has_focus:
            self._log.focus()
        else:
            self._prompt.focus()

    def _refresh_hint(self) -> None:
        if self._confirmation:
            hint = "Load playlist? [y/N] · Esc cancels"
        elif not self._online:
            return
        else:
            hint = command_hint(self._prompt.value[:self._prompt.cursor_position])
            hint = hint or "screen <page> · screen follow · help · Tab completes"
        self._status.update(hint)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refresh_hint()

    def action_history(self, offset: int) -> None:
        if self._confirmation:
            return
        size = len(self._history)
        if self._history_index == size:
            self._draft = self._prompt.value
        self._history_index = min(size, max(0, self._history_index + offset))
        self._prompt.value = self._draft if self._history_index == size else self._history[self._history_index]
        self._prompt.cursor_position = len(self._prompt.value)

    def _queue(self, kind: str, value: str) -> bool:
        if not self._online or self._pending is not None:
            self.bell()
            return False
        self._pending = kind, value
        self._wake.set()
        return True

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._confirmation:
            self._answer(event.value.strip().lower() in ("y", "yes"))
        elif self._submit(event.value):
            self._prompt.clear()

    def _submit(self, text: str) -> bool:
        command = text.strip()
        if not command:
            return True
        if "\n" in text or "\r" in text:
            self._log.write(Text("Enter one command at a time.", style="red"))
            return False
        if command in {"quit", "exit", "EOF"} and not self._online:
            self.exit()
            return True
        if self._confirmation or not self._queue("command", text):
            return False
        self._history.append(text)
        self._history_index = len(self._history)
        self._draft = ""
        self._completion = None
        with suppress(OSError):
            config_dir().mkdir(parents=True, exist_ok=True)
            self._history_file.append_string(text)
        self._log.write(Text(f"vcpi> {terminal_literal(text)}", style="bold cyan"))
        return True

    def _answer(self, yes: bool) -> None:
        if self._queue("confirm", CONFIRMATION_REQUEST + ("yes" if yes else "no")):
            self._prompt.clear()

    def action_cancel_input(self) -> None:
        if self._confirmation:
            self._answer(False)
        else:
            self._prompt.clear()
            self._history_index = len(self._history)
            self._completion = None

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self._mixer is not None:
            self._submit(f"focus {event.cursor_row + 1}")

    def action_switch(self, switch: str) -> None:
        if self._mixer is None:
            return
        index = self._table.cursor_row
        track = self._mixer["tracks"][index]
        if track is not None:
            self._submit(f"set {index + 1} .{switch} {'off' if track[switch] else 'on'}")

    def _input_context(self) -> tuple[str, int]:
        return self._prompt.value, self._prompt.cursor_position

    def _apply_completion(self, prefix: str, cursor: int) -> None:
        value = prefix + self._prompt.value[cursor:]
        self._prompt.value = value
        self._prompt.cursor_position = len(prefix)
        self._completion_context = self._input_context()

    def action_complete(self) -> None:
        if self._confirmation:
            return
        context = self._input_context()
        if self._completion is not None and self._completion_context == context:
            self._apply_completion(next(self._completion), context[1])
        elif self._queue("completion", "\x01" + json.dumps(context[0][:context[1]])):
            self._completion = None
            self._completion_context = context

    def _complete_from_reply(self, lines: list[str]) -> None:
        context = self._input_context()
        if not self._prompt.has_focus or context != self._completion_context or len(lines) != 1:
            return
        text, cursor = context
        try:
            completion = json.loads(lines[0])
            start, matches = completion["start_position"], completion["matches"]
        except (ValueError, KeyError, TypeError):
            return
        if (type(start) is not int or not -cursor <= start <= 0 or not isinstance(matches, list)
                or not matches or any(not isinstance(match, str) or terminal_literal(match) != match
                                      for match in matches)):
            return
        prefix = text[:cursor + start]
        if len(matches) > 1:
            self._log.write(Text("  ".join(matches), style="cyan"))
            self._completion = cycle(prefix + match + " " for match in (*matches[1:], matches[0]))
        self._apply_completion(prefix + matches[0] + " ", cursor)

    def _show_reply(self, command: str, lines: list[str]) -> None:
        self._confirmation = lines[:1] == [CONFIRMATION_REQUEST]
        if self._confirmation:
            self._prompt.focus()
        self._label.update("[y/N]>" if self._confirmation else "vcpi>")
        self._refresh_hint()
        details = lines[1:] if self._confirmation else lines
        if details:
            self._log.write(Text("\n".join(terminal_literal(line) for line in details),
                                 style="red" if details[0].lstrip().startswith("Error:") else ""))
        if command.strip() in _DISCONNECT and not self._confirmation:
            self.exit()

    @work
    async def _follow_daemon(self) -> None:
        while True:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(1)
                    await asyncio.to_thread(connect_socket, sock, self.path)
                    sock.setblocking(False)
                    reader, writer = await asyncio.open_unix_connection(sock=sock)
                    try:
                        await asyncio.wait_for(_reply(reader), 3)  # Consume the daemon banner.
                        self._online = True
                        self._refresh_hint()
                        await self._exchange(reader, writer)
                        return
                    finally:
                        writer.close()
                        with suppress(OSError):
                            await writer.wait_closed()
            except (OSError, asyncio.TimeoutError) as exc:
                self._online = self._confirmation = False
                if isinstance(self.screen, AudioSetup):
                    self.screen.disconnected()
                self._mixer = self._screen = self._pending = None
                self._wake.clear()
                if self._table.has_focus:
                    self._prompt.focus()
                self._table.clear()
                self._table.display = False
                self._dashboard.display = True
                self._page.update("")
                self._label.update("vcpi>")
                self._heading.update("vcpi dashboard · Disconnected")
                detail = ("Socket not found; start vcpid" if isinstance(exc, FileNotFoundError)
                          else str(exc) or "Daemon did not respond")
                self._status.update(terminal_literal(detail) + " · Reconnecting…")
                await asyncio.sleep(1)

    async def _exchange(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        completed: tuple[str, str, list[str]] | None = None
        while True:
            writer.write(b"\x02performance\n")
            reply = await asyncio.wait_for(_reply(reader), 3)
            try:
                snapshot = json.loads("\n".join(reply))
                if not isinstance(snapshot, dict) or "page" not in snapshot:
                    raise ValueError("Missing dashboard page")
            except (ValueError, TypeError) as exc:
                raise ConnectionError("Use a matching vcpi daemon for dashboard data") from exc
            self._render_snapshot(snapshot)
            if completed is not None:
                kind, command, lines = completed
                self._pending = None
                self._wake.clear()
                completed = None
                if kind == "completion":
                    self._complete_from_reply(lines)
                elif kind == "audio_setup":
                    if isinstance(self.screen, AudioSetup):
                        self.screen.receive(lines)
                else:
                    self._show_reply(command, lines)
            try:
                await asyncio.wait_for(self._wake.wait(), 0.2)
            except asyncio.TimeoutError:
                continue
            assert self._pending is not None
            kind, command = self._pending
            writer.write((command + "\n").encode())
            await writer.drain()
            lines = await _reply(reader)
            if kind == "command" and command.strip() in _DISCONNECT:
                self._show_reply(command, lines)
                return
            completed = kind, command, lines


def run(sock_path: str | None) -> None:
    MixerApp(Path(sock_path) if sock_path else DEFAULT_SOCK_PATH).run()
