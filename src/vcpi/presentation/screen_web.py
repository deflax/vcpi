"""Read-only LAN mirror of the dashboard. HTTP clients never access the host."""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Lock, Thread
from uuid import uuid4

from vcpi._branding import DISPLAY_NAME
from vcpi.presentation.screen_state import SAMPLE_ERRORS

logger = logging.getLogger(__name__)

_INTERVAL = 0.25
_STALE_AFTER = 3.0
_MAX_CLIENTS = 8
_FRAME_ROUTES = {"/screen.svg": 0, "/screen-wide.svg": 1}
_Frame = tuple[str, bytes]  # ETag and standalone SVG, published together

_PAGE = b'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>@brand@ dashboard</title>
<style>
* { box-sizing: border-box }
body { margin: 0; height: 100vh; height: 100dvh;
       background: #07090c; color: white; font: 1rem system-ui, sans-serif }
main { height: 100% }
img { width: 100%; height: 100%; display: block; object-fit: contain }
#status, #fullscreen, #fullscreen-help { padding: .45em .8em; border-radius: .4em }
#status { position: fixed; bottom: .6rem; left: .6rem; background: #762f1b }
#fullscreen-controls { position: fixed; top: .6rem; right: .6rem;
                       max-width: calc(100% - 1.2rem); text-align: right }
#fullscreen { min-height: 44px; background: #111b; color: white; border: 1px solid #aaa8 }
#fullscreen-help { max-width: 22rem; margin: .4rem 0 0;
                   background: #111; border: 1px solid #aaa8; text-align: left }
:fullscreen #fullscreen-controls { display: none }
:-webkit-full-screen #fullscreen-controls { display: none }
</style></head>
<body><main id="screen" aria-label="Dashboard"></main>
<div id="status" role="status">Connecting to @brand@</div>
<div id="fullscreen-controls">
<button id="fullscreen" type="button" aria-controls="fullscreen-help" hidden>Fullscreen</button>
<p id="fullscreen-help" hidden>This browser can't make the dashboard fullscreen
from this tab. On iPhone or iPad, open it in Safari, then choose
<strong>Share &rarr; Add to Home Screen</strong>. Leave <strong>Open as Web App</strong>
on if shown, then launch the dashboard from its Home Screen icon.</p>
</div>
<script>
const screenView = document.getElementById('screen');
const statusLabel = document.getElementById('status');
const fullscreen = document.getElementById('fullscreen');
const fullscreenHelp = document.getElementById('fullscreen-help');
if (!navigator.standalone && !matchMedia('(display-mode: standalone)').matches) {
  const root = document.documentElement;
  const enterFullscreen = (document.fullscreenEnabled && root.requestFullscreen) ||
                          (document.webkitFullscreenEnabled && root.webkitRequestFullscreen);
  function showFullscreenHelp(open) {
    fullscreenHelp.hidden = !open;
    fullscreen.setAttribute('aria-expanded', String(open));
  }
  fullscreen.hidden = false;
  if (!enterFullscreen) showFullscreenHelp(false);
  root.addEventListener('webkitfullscreenerror', () => showFullscreenHelp(true));
  fullscreen.onclick = async () => {
    if (!enterFullscreen || !fullscreenHelp.hidden) {
      showFullscreenHelp(fullscreenHelp.hidden);
      return;
    }
    try { await enterFullscreen.call(root); }
    catch (error) { showFullscreenHelp(true); }
  };
}
const wide = matchMedia('(min-aspect-ratio: 5/3)');
let tag = null, picture = null, displayedWide = null;
async function poll() {
  const useWide = wide.matches;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 3000);
  let delay = 250;
  try {
    const response = await fetch(useWide ? '/screen-wide.svg' : '/screen.svg', {
      cache: 'no-store', signal: controller.signal,
      headers: displayedWide === useWide && tag ? {'If-None-Match': tag} : {}});
    if (response.status !== 304) {
      if (!response.ok) throw new Error('Dashboard unavailable');
      const blob = await response.blob();
      if (useWide !== wide.matches) return;
      const url = URL.createObjectURL(blob);
      const image = new Image();
      image.alt = '@brand@ dashboard';
      image.src = url;
      try { await image.decode(); }
      catch (error) { URL.revokeObjectURL(url); throw error; }
      if (useWide !== wide.matches) { URL.revokeObjectURL(url); return; }
      screenView.replaceChildren(image);
      if (picture) URL.revokeObjectURL(picture);
      picture = url;
      displayedWide = useWide;
      tag = response.headers.get('ETag');
    }
    if (useWide === wide.matches) statusLabel.hidden = true;
  } catch (error) {
    if (useWide !== wide.matches) return;
    statusLabel.textContent = 'Disconnected from @brand@';
    statusLabel.hidden = false;
    delay = 1000;
  } finally {
    clearTimeout(timeout);
    setTimeout(poll, useWide === wide.matches ? delay : 0);
  }
}
poll();
</script></body></html>'''.replace(b"@brand@", DISPLAY_NAME.encode("ascii"))


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 2.0

    def log_message(self, format: str, *args) -> None:
        logger.debug("%s: " + format, self.client_address[0], *args)

    def _reply(self, status: int, body: bytes = b"", media: str = "text/plain",
               etag: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Cache-Control", "no-cache" if status in (200, 304) else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if etag is not None:
            self.send_header("ETag", etag)
        if status == 405:
            self.send_header("Allow", "GET, HEAD")
        if status != 304:
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/":
            self._reply(200, _PAGE, "text/html; charset=utf-8")
        elif (layout := _FRAME_ROUTES.get(self.path)) is not None:
            frame = self.server.snapshot(layout)
            if frame is None:
                self._reply(503, b"Dashboard unavailable\n")
                return
            etag, svg = frame
            validators = self.headers.get_all("If-None-Match", [])
            if any(tag.strip().removeprefix("W/") in (etag, "*")
                   for line in validators for tag in line.split(",")):
                self._reply(304, etag=etag)
            else:
                self._reply(200, svg, "image/svg+xml", etag)
        else:
            self._reply(404, b"Not found\n")

    do_HEAD = do_GET

    def _read_only(self) -> None:
        self._reply(405, b"Read only\n")

    do_POST = do_PUT = do_PATCH = do_DELETE = _read_only


class _Server(HTTPServer):
    def __init__(self, address: tuple[str, int], snapshot: Callable[[int], _Frame | None]):
        self.snapshot = snapshot
        self._clients: dict[socket.socket, float] = {}
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=_MAX_CLIENTS, thread_name_prefix="screen-http")
        super().__init__(address, _Handler)

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        # Do not let slow clients fill an unbounded executor queue.
        with self._lock:
            if len(self._clients) == _MAX_CLIENTS:
                self.shutdown_request(request)
                return
            self._clients[request] = time.monotonic() + _Handler.timeout
        self._pool.submit(self._handle, request, client_address)

    def _handle(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        try:
            self.finish_request(request, client_address)
        except ConnectionError:
            pass  # The browser left or the server interrupted an active client.
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            with self._lock:
                del self._clients[request]

    def service_actions(self) -> None:
        # A socket timeout alone restarts on every read. The listener also
        # bounds total request time, even while a partial header is arriving.
        self._interrupt_clients(time.monotonic())

    def _interrupt_clients(self, now: float) -> None:
        with self._lock:
            for client, deadline in self._clients.items():
                if now < deadline:
                    continue
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # Already closed by its handler.

    def server_close(self) -> None:
        super().server_close()
        self._interrupt_clients(float("inf"))
        self._pool.shutdown(wait=True)


class WebDisplay:
    def __init__(self, render: Callable[[float], tuple[bytes | None, bytes | None]], *,
                 address: tuple[str, int] = ("0.0.0.0", 8420)):
        self._render = render
        self._address = address
        self._server: _Server | None = None
        self._stopping = Event()
        self._lock = Lock()
        self._frames: list[_Frame | None] = [None, None]
        self._sampled = float("-inf")
        self._epoch = uuid4().hex
        self._revision = 0

    @property
    def address(self) -> tuple[str, int]:
        """The actual listening address after a successful bind (including port 0)."""
        return self._server.socket.getsockname() if self._server else self._address

    def _snapshot(self, layout: int) -> _Frame | None:
        with self._lock:
            if time.monotonic() - self._sampled <= _STALE_AFTER:
                return self._frames[layout]
            return None

    def _sample(self) -> None:
        failed = False
        while not self._stopping.is_set():
            now = time.monotonic()
            try:
                updates = self._render(now)
            except SAMPLE_ERRORS + (OSError,):
                # Keep the last good frames only until their normal expiry.
                if not failed:
                    logger.exception("LAN dashboard sample failed")
                failed = True
            else:
                failed = False
                with self._lock:
                    for layout, svg in enumerate(updates):
                        if svg is None:
                            continue
                        frame = self._frames[layout]
                        if frame is None or svg != frame[1]:
                            self._revision += 1
                            self._frames[layout] = (f'"{self._epoch}-{self._revision}"', svg)
                    self._sampled = now  # Unchanged is also a successful sample.
            self._stopping.wait(max(0.0, now + _INTERVAL - time.monotonic()))

    def start(self) -> None:
        if self._server is not None:
            return
        try:
            server = _Server(self._address, self._snapshot)
        except OSError as error:
            logger.warning("LAN dashboard unavailable at %s:%d: %s", *self._address, error)
            return
        self._stopping.clear()
        self._sampler = Thread(target=self._sample, name="screen-sampler", daemon=True)
        self._listener = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1},
                                name="screen-listener", daemon=True)
        try:
            self._listener.start()
            self._sampler.start()
        except RuntimeError:
            if self._listener.is_alive():
                server.shutdown()
                self._listener.join()
            server.server_close()
            raise
        self._server = server
        logger.info("LAN dashboard listening on port %d", self.address[1])

    def close(self) -> None:
        if (server := self._server) is None:
            return
        self._stopping.set()
        try:
            server.shutdown()
            self._listener.join()
            server.server_close()
        finally:
            self._sampler.join()  # No callback may access the host after close returns.
            self._sampled = float("-inf")
            self._server = None
