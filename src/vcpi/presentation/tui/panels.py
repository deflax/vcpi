"""Run on-demand Textual screens while the REPL releases the terminal."""

import asyncio
import json
import signal
from collections.abc import Callable

from textual.app import App
from textual.message import Message
from textual.screen import Screen
from textual.theme import Theme

from vcpi.presentation.terminal_text import terminal_literal


PanelFactory = Callable[[Callable[[dict[str, object]], None]], Screen]

_VIOLET = "#8404D9"
_GREEN = "#00C600"
_YELLOW = "#FFE037"
_VCPI_THEME = Theme(
    name="vcpi",
    primary=_VIOLET,
    success=_GREEN,
    accent=_YELLOW,
    warning=_YELLOW,
    # Keep the base colors exact when Textual generates shades for the theme.
    variables={"primary": _VIOLET, "accent": _YELLOW, "warning": _YELLOW},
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


class _PanelApp(App[None]):
    ENABLE_COMMAND_PALETTE = False

    def __init__(self, factory: PanelFactory, request: Callable[[dict[str, object]], list[str]]):
        super().__init__()
        self.register_theme(_VCPI_THEME)
        self.theme = _VCPI_THEME.name
        self._request = request
        self._panel = factory(self._send)
        self.pending: asyncio.Task[None] | None = None
        self.connection_error: OSError | None = None

    def get_default_screen(self) -> Screen:
        return self._panel

    def _send(self, data: dict[str, object]) -> None:
        self.pending = asyncio.create_task(self._exchange(data))

    async def _exchange(self, data: dict[str, object]) -> None:
        try:
            lines = await asyncio.to_thread(self._request, data)
        except OSError as exc:
            self.connection_error = exc
            self.exit()
        else:
            if self.is_running:
                self._panel.post_message(PanelReply(lines))


async def run_panel(factory: PanelFactory, request: Callable[[dict[str, object]], list[str]]) -> None:
    app = _PanelApp(factory, request)
    loop = asyncio.get_running_loop()
    task_factory = loop.get_task_factory()
    handlers = {sig: signal.getsignal(sig) for sig in (
        signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT, signal.SIGTTIN, signal.SIGTTOU,
    )}
    try:
        await app.run_async()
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
