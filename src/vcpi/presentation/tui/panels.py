"""Switch Textual pages while the CLI lends them its terminal and command stream."""

from __future__ import annotations

import asyncio
import json
import signal
from collections.abc import Callable
from typing import cast

from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll, Vertical
from textual.message import Message
from textual.screen import Screen
from textual.theme import Theme
from textual.timer import Timer
from textual.widgets import Input, Static

from vcpi.presentation.terminal_text import terminal_literal
from vcpi.presentation.tui import BANGFACE_YELLOW, DVAISKA_GREEN, PANEL_SHORTCUTS, VIOLACEA_VIOLET


PanelFactory = Callable[[Callable[[dict[str, object]], None]], "PanelScreen"]
PanelPages = dict[str, tuple[str, PanelFactory]]

_PAGE_KEYS = {key for key, _ in PANEL_SHORTCUTS}
_PROMPT_KEYS = {"enter": "c-m", "backspace": "c-h", "tab": "c-i"}
_PROMPT_HANDOFF_DELAY = 0.03

_SLATE = "#506176"
_SLATE_HOVER = "#5D7189"
_VCPI_THEME = Theme(
    name="vcpi",
    primary=VIOLACEA_VIOLET,
    success=DVAISKA_GREEN,
    accent=BANGFACE_YELLOW,
    warning=BANGFACE_YELLOW,
    # Keep base colors exact when Textual generates shades. Use the same
    # selection colors in route lists, track lists, and choice buttons.
    variables={
        "primary": VIOLACEA_VIOLET,
        "accent": BANGFACE_YELLOW,
        "warning": BANGFACE_YELLOW,
        "block-cursor-background": VIOLACEA_VIOLET,
        "block-cursor-blurred-background": _SLATE,
        "block-hover-background": _SLATE_HOVER,
        "panel-inactive": _SLATE,
        "panel-hover": _SLATE_HOVER,
    },
)


class PanelReply(Message):
    def __init__(self, lines: list[str]):
        super().__init__()
        text = "\n".join(lines).strip()
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("expected a panel response object")
        except ValueError:
            self.data = None
            self.error = terminal_literal(text) or "No response from the daemon."
        else:
            self.data = data
            self.error = ""


class _CommandPrompt(Static, can_focus=True):
    """Display the CLI's actual buffer; it stays owned by Prompt Toolkit."""

    DEFAULT_CSS = """
    _CommandPrompt { width: 1fr; height: 1; padding: 0 1; background: $surface; }
    _CommandPrompt:focus { background: $boost; }
    """


class _ShortcutTab(Static):
    DEFAULT_CSS = """
    _ShortcutTab { width: auto; height: 1; }
    _ShortcutTab.-active { background: $primary; }
    _ShortcutTab:hover { text-style: underline; }
    """

    def __init__(self, key: str, label: str, *, active: bool):
        super().__init__(Text.assemble((f" {key.upper()} ", f"bold {BANGFACE_YELLOW}"), f"{label} "),
                         classes="-active" if active else None)
        self._key = key

    def on_click(self, event: events.Click) -> None:
        if event.button == 1:
            event.stop()
            self.app.simulate_key(self._key)


class _ShortcutBar(HorizontalScroll, can_focus=False, can_focus_children=False):
    DEFAULT_CSS = """
    _ShortcutBar { height: 1; scrollbar-size: 0 0; }
    """

    def __init__(self, active: str):
        super().__init__(*(_ShortcutTab(key, label, active=key == active) for key, label in PANEL_SHORTCUTS))


class PanelScreen(Screen[None]):
    DEFAULT_CSS = """
    PanelScreen { layout: vertical; }
    PanelScreen .panel-page { height: 1fr; }
    PanelScreen .split-page { height: 1fr; padding: 1 2; }
    PanelScreen .split-browser { height: 1fr; }
    PanelScreen .split-sidebar { width: 24; height: 1fr; }
    PanelScreen .split-detail { width: 1fr; height: 1fr; padding: 0 1; }
    PanelScreen .panel-heading { color: $accent; text-style: bold; }
    PanelScreen .panel-action {
        height: 1;
        border-top: none !important;
        border-bottom: none !important;
    }
    PanelScreen .panel-action:focus { text-style: bold reverse; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.command_prompt = _CommandPrompt(markup=False)

    @property
    def _panel_app(self) -> _PanelApp:
        return cast(_PanelApp, self.app)

    def compose(self) -> ComposeResult:
        with Vertical(classes="panel-page"):
            yield from self.compose_page()
        self.command_prompt.update(self._panel_app.prompt)
        yield self.command_prompt
        yield _ShortcutBar(self._panel_app.active_page)

    def compose_page(self) -> ComposeResult:
        raise NotImplementedError

    def return_to_prompt(self) -> None:
        self._panel_app.action_return_to_prompt()

    async def on_panel_reply(self, reply: PanelReply) -> None:
        app = self._panel_app
        pending = app.pending
        await self.receive_reply(reply)
        app.finish_reply(pending)

    async def receive_reply(self, reply: PanelReply) -> None:
        raise NotImplementedError


class _PanelApp(App[list[KeyPress]]):
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding(key, "return_to_prompt" if key == "f1" else f"open_page({key!r})",
                label, show=False, priority=True)
        for key, label in PANEL_SHORTCUTS
    ]

    def __init__(self, pages: PanelPages, initial: str, prompt: Text,
                 request: Callable[[str, dict[str, object]], list[str]]):
        super().__init__()
        self.register_theme(_VCPI_THEME)
        self.theme = _VCPI_THEME.name
        self.prompt = prompt
        self._pages = pages
        self._page = initial
        self._next_page = initial
        self._request = request
        self._returning = False
        self._keys: list[KeyPress] = []
        self._prompt_drain: Timer | None = None
        self.pending: asyncio.Task[None] | None = None
        self.connection_error: OSError | None = None

    @property
    def active_page(self) -> str:
        return self._page

    def on_mount(self) -> None:
        # Switch only between pushed screens: Textual's default screen has no result callback.
        self.push_screen(self._make_page(self._page))

    def _make_page(self, key: str) -> PanelScreen:
        protocol, factory = self._pages[key]
        page = factory(lambda data: self._send(page, protocol, data))
        return page

    def action_open_page(self, key: str) -> None:
        if not self._returning:
            self._next_page = key
            self._advance()

    def action_return_to_prompt(self) -> None:
        self._returning = True
        # Textual posts keys individually from its terminal thread and flushes
        # stdin when it exits. Give the rest of the same input burst time to arrive.
        if self._prompt_drain is None:
            self._prompt_drain = self.set_timer(_PROMPT_HANDOFF_DELAY, self._finish_prompt_input)
        else:
            self._prompt_drain.reset()

    def _finish_prompt_input(self) -> None:
        self._prompt_drain = None
        self._advance()

    def _advance(self) -> None:
        if self.pending is not None:
            return
        if self._returning:
            if self._prompt_drain is None:
                self.exit(self._keys)
        elif self._next_page != self._page:
            self._page = self._next_page
            self.switch_screen(self._make_page(self._page))

    async def on_event(self, event: events.Event) -> None:
        if not isinstance(event, (events.Key, events.Paste)) or event.is_forwarded:
            await super().on_event(event)
            return
        focused = self.focused
        # Leave text fields and switch activation alone; other typing is a command.
        typing_command = not isinstance(focused, Input) and (
            isinstance(event, events.Paste) or event.is_printable and event.key != "space"
        )
        if self._returning or isinstance(focused, _CommandPrompt) or typing_command:
            if isinstance(event, events.Paste):
                self._keys.append(KeyPress(Keys.BracketedPaste, event.text))
                self.action_return_to_prompt()
                return
            if event.key not in _PAGE_KEYS:
                if event.key == "escape" and not self._returning:
                    self.action_return_to_prompt()
                    return
                if event.key != "shift+tab" or self._returning:
                    key = _prompt_key(event)
                    if key is not None:
                        self._keys.append(key)
                        self.action_return_to_prompt()
                        return
        await super().on_event(event)

    def _send(self, page: PanelScreen, protocol: str, data: dict[str, object]) -> None:
        if page is self.screen:
            self.pending = asyncio.create_task(self._exchange(page, protocol, data))

    async def _exchange(self, page: PanelScreen, protocol: str, data: dict[str, object]) -> None:
        try:
            lines = await asyncio.to_thread(self._request, protocol, data)
        except OSError as exc:
            self.connection_error = exc
            self.exit()
        else:
            if self.is_running:
                page.post_message(PanelReply(lines))

    def finish_reply(self, pending: asyncio.Task[None] | None) -> None:
        # The page can submit another queued edit while handling this reply.
        if self.pending is pending:
            self.pending = None
            if self._returning or self._next_page != self._page:
                self.call_later(self._advance)


def _prompt_key(event: events.Key) -> KeyPress | None:
    if event.is_printable and event.character is not None:
        return KeyPress(event.character)
    key = _PROMPT_KEYS.get(event.key, event.key).replace("ctrl+", "c-").replace("shift+", "s-")
    try:
        return KeyPress(Keys(key))
    except ValueError:
        return None


async def run_panels(pages: PanelPages, initial: str, prompt: Text,
                     request: Callable[[str, dict[str, object]], list[str]]) -> list[KeyPress]:
    app = _PanelApp(pages, initial, prompt, request)
    loop = asyncio.get_running_loop()
    task_factory = loop.get_task_factory()
    handlers = {sig: signal.getsignal(sig) for sig in (
        signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT, signal.SIGTTIN, signal.SIGTTOU,
    )}
    try:
        keys = await app.run_async()
    finally:
        # Textual installs its own terminal handlers and task factory.
        loop.set_task_factory(task_factory)
        for sig, handler in handlers.items():
            if handler is not None:
                signal.signal(sig, handler)
        # The panel borrows the REPL stream. Finish reading before the shell resumes.
        if app.pending is not None:
            await app.pending
    if app.connection_error is not None:
        raise app.connection_error
    return keys or []
