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

logger = logging.getLogger(__name__)

_INTERVAL = 0.25
_STALE_AFTER = 3.0
_MAX_CLIENTS = 8
_Frame = tuple[str, bytes]  # ETag and standalone SVG, published together

_PAGE = b'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vcpi dashboard</title>
<style>
* { box-sizing: border-box }
body { margin: 0; height: 100vh; height: 100dvh; display: grid; place-items: center;
       background: #07090c; color: white; font: 1rem system-ui, sans-serif }
main { width: min(100vw, 150vh); width: min(100vw, 150dvh); aspect-ratio: 3 / 2 }
img { width: 100%; height: 100%; display: block; object-fit: contain }
#status, button { position: fixed; padding: .45em .8em; border-radius: .4em }
#status { bottom: .6rem; left: .6rem; background: #762f1b }
button { top: .6rem; right: .6rem; background: #111b; color: white; border: 1px solid #aaa8 }
:fullscreen button { display: none }
</style></head>
<body><main id="screen" aria-label="Dashboard"></main>
<div id="status" role="status">Connecting to vcpi</div>
<button id="fullscreen" hidden>Fullscreen</button>
<script>
const screenView = document.getElementById('screen');
const statusLabel = document.getElementById('status');
const fullscreen = document.getElementById('fullscreen');
if (document.fullscreenEnabled && document.documentElement.requestFullscreen) {
  fullscreen.hidden = false;
  fullscreen.onclick = () => document.documentElement.requestFullscreen().catch(() => {});
}
let tag = null, picture = null;
async function poll() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 3000);
  let delay = 250;
  try {
    const response = await fetch('/screen.svg', {cache: 'no-store', signal: controller.signal,
      headers: tag ? {'If-None-Match': tag} : {}});
    if (response.status !== 304) {
      if (!response.ok) throw new Error('Dashboard unavailable');
      const url = URL.createObjectURL(await response.blob());
      const image = new Image();
      image.alt = 'vcpi dashboard';
      image.src = url;
      try { await image.decode(); }
      catch (error) { URL.revokeObjectURL(url); throw error; }
      screenView.replaceChildren(image);
      if (picture) URL.revokeObjectURL(picture);
      picture = url;
      tag = response.headers.get('ETag');
    }
    statusLabel.hidden = true;
  } catch (error) {
    statusLabel.textContent = 'Disconnected from vcpi';
    statusLabel.hidden = false;
    delay = 1000;
  } finally {
    clearTimeout(timeout);
    setTimeout(poll, delay);
  }
}
poll();
</script></body></html>'''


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
        elif self.path == "/screen.svg":
            frame = self.server.snapshot()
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
    def __init__(self, address: tuple[str, int], snapshot: Callable[[], _Frame | None]):
        self.snapshot = snapshot
        self._clients: set[socket.socket] = set()
        self._lock = Lock()
        self._pool = ThreadPoolExecutor(max_workers=_MAX_CLIENTS, thread_name_prefix="screen-http")
        super().__init__(address, _Handler)

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        # Do not let slow clients fill an unbounded executor queue.
        with self._lock:
            if len(self._clients) == _MAX_CLIENTS:
                self.shutdown_request(request)
                return
            self._clients.add(request)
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
                self._clients.remove(request)

    def server_close(self) -> None:
        super().server_close()
        with self._lock:
            for client in self._clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # Already closed by its handler.
        self._pool.shutdown(wait=True)


class WebDisplay:
    def __init__(self, render: Callable[[float], bytes | None], *,
                 address: tuple[str, int] = ("0.0.0.0", 8420)):
        self._render = render
        self._address = address
        self._server: _Server | None = None
        self._stopping = Event()
        self._lock = Lock()
        self._frame: _Frame | None = None
        self._sampled = float("-inf")
        self._epoch = uuid4().hex
        self._revision = 0

    @property
    def address(self) -> tuple[str, int]:
        """The actual listening address after a successful bind (including port 0)."""
        return self._server.socket.getsockname() if self._server else self._address

    def _snapshot(self) -> _Frame | None:
        with self._lock:
            if time.monotonic() - self._sampled <= _STALE_AFTER:
                return self._frame
            return None

    def _sample(self) -> None:
        try:
            while not self._stopping.is_set():
                now = time.monotonic()
                svg = self._render(now)
                with self._lock:
                    if svg is not None and (self._frame is None or svg != self._frame[1]):
                        self._revision += 1
                        self._frame = (f'"{self._epoch}-{self._revision}"', svg)
                    self._sampled = now  # Unchanged is also a successful sample.
                self._stopping.wait(max(0.0, now + _INTERVAL - time.monotonic()))
        except Exception:
            with self._lock:
                self._sampled = float("-inf")
            logger.exception("LAN dashboard sampler stopped")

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
