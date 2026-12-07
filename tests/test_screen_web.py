"""Exercise the dashboard as seen by LAN clients, including daemon restarts."""

import socket
import time
import unittest
from http.client import HTTPConnection
from queue import Empty, SimpleQueue
from threading import Event
from unittest.mock import patch

from vcpi.presentation import screen_web
from vcpi.presentation.screen_web import WebDisplay


_FIRST = b'<svg xmlns="http://www.w3.org/2000/svg"><text>First</text></svg>'
_SECOND = _FIRST.replace(b"First", b"Second")
_LOOPBACK = ("127.0.0.1", 0)


def changes():
    frames = SimpleQueue()

    def render(now):
        try:
            return frames.get_nowait()
        except Empty:
            return None

    return frames, render


def request(display, path="/screen.svg", *, method="GET", tag=None):
    client = HTTPConnection(*display.address, timeout=2)
    try:
        client.request(method, path, headers={} if tag is None else {"If-None-Match": tag})
        response = client.getresponse()
        return response.status, response.headers, response.read()
    finally:
        client.close()


class WebDisplayTests(unittest.TestCase):
    def start(self, render, address=_LOOPBACK):
        display = WebDisplay(render, address=address)
        self.addCleanup(display.close)
        display.start()
        return display

    def await_status(self, display, status, *, tag=None):
        deadline = time.monotonic() + 3
        while True:
            result = request(display, tag=tag)
            if result[0] == status:
                return result
            if time.monotonic() >= deadline:
                self.fail(f"Expected HTTP {status}, last response: {result!r}")
            time.sleep(0.02)

    def test_view_and_frame_available_to_independent_get_and_head_clients(self):
        frames, render = changes()
        display = self.start(render)
        status, headers, page = request(display, "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertIn(b"vcpi dashboard", page)
        status, headers, body = request(display, "/", method="HEAD")
        self.assertEqual((status, int(headers["Content-Length"]), body), (200, len(page), b""))

        status, headers, _ = request(display, tag="*")
        self.assertEqual((status, headers["Cache-Control"]), (503, "no-store"))
        frames.put(_FIRST)
        _, headers, svg = self.await_status(display, 200)
        self.assertEqual(headers.get_content_type(), "image/svg+xml")
        self.assertEqual(headers["Cache-Control"], "no-cache")
        self.assertEqual(svg, _FIRST)
        tag = headers["ETag"]
        self.assertIsNotNone(tag)
        status, headers, body = request(display, method="HEAD")
        self.assertEqual((status, int(headers["Content-Length"]), headers["ETag"], body),
                         (200, len(_FIRST), tag, b""))
        for validator in (tag, f'"other", W/{tag}', "*"):
            with self.subTest(validator=validator):
                status, headers, body = request(display, tag=validator)
                self.assertEqual((status, headers["ETag"], body), (304, tag, b""))

        frames.put(_SECOND)
        _, headers, svg = self.await_status(display, 200, tag=tag)
        self.assertNotEqual(headers["ETag"], tag)
        self.assertEqual(svg, _SECOND)

    def test_first_frame_after_restart_does_not_match_old_validator(self):
        frames, render = changes()
        frames.put(_FIRST)
        first = self.start(render)
        _, headers, _ = self.await_status(first, 200)
        old_tag = headers["ETag"]
        address = first.address
        first.close()

        frames, render = changes()
        frames.put(_SECOND)
        second = self.start(render, address=address)
        _, headers, body = self.await_status(second, 200, tag=old_tag)
        self.assertNotEqual(headers["ETag"], old_tag)
        self.assertEqual(body, _SECOND)

    def test_stalled_sampling_expires_but_an_idle_dashboard_stays_fresh(self):
        # The picture must survive more than its freshness window as long as
        # the sampler still checks it. Then pause sampling without closing HTTP.
        pause, paused, resume = Event(), Event(), Event()

        def render(now):
            if pause.is_set():
                paused.set()
                resume.wait()
            return _FIRST

        with patch.object(screen_web, "_STALE_AFTER", 0.8):
            display = self.start(render)
            self.addCleanup(resume.set)
            _, headers, _ = self.await_status(display, 200)
            tag = headers["ETag"]
            time.sleep(1)
            self.assertEqual(request(display, tag=tag)[0], 304)
            pause.set()
            self.assertTrue(paused.wait(2))
            _, headers, _ = self.await_status(display, 503, tag=tag)
            self.assertEqual(headers["Cache-Control"], "no-store")
            resume.set()
            self.await_status(display, 304, tag=tag)

    def test_only_fixed_read_routes_are_served(self):
        _, render = changes()
        display = self.start(render)
        for path in ("/command", "/etc/passwd", "/../pyproject.toml", "/src/"):
            with self.subTest(path=path):
                self.assertEqual(request(display, path)[0], 404)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, headers, _ = request(display, method=method)
                self.assertEqual(status, 405)
                self.assertEqual(headers["Allow"], "GET, HEAD")

    def test_incomplete_client_does_not_hold_up_frames_or_shutdown(self):
        frames, render = changes()
        frames.put(_FIRST)
        display = self.start(render)
        _, headers, _ = self.await_status(display, 200)
        with socket.create_connection(display.address, timeout=2) as slow:
            slow.sendall(b"GET /screen.svg HTTP/1.1\r\n")
            frames.put(_SECOND)
            _, _, body = self.await_status(display, 200, tag=headers["ETag"])
            self.assertEqual(body, _SECOND)
            display.close()
            self.assertEqual(slow.recv(1), b"")

    def test_bind_failure_is_nonfatal_and_close_is_idempotent(self):
        called = Event()
        with socket.socket() as occupied:
            occupied.bind(_LOOPBACK)
            occupied.listen()
            display = WebDisplay(lambda now: called.set(), address=occupied.getsockname())
            display.close()
            with self.assertLogs(screen_web.logger, level="WARNING"):
                display.start()
            display.close()
            display.close()
        self.assertFalse(called.is_set())
