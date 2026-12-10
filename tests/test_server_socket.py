"""Socket startup must preserve files and listeners that it doesn't own."""

import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vcpi.server import VcpiServer


class SocketPathTests(unittest.TestCase):
    path: Path
    server: VcpiServer

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "vcpi.sock"
        self.server = VcpiServer(Mock(), self.path)
        self.addCleanup(self.server.shutdown)

    def test_existing_file_or_symlink_is_preserved(self):
        self.path.write_text("saved set")
        for path in (self.path, self.path.with_name("link.sock")):
            with self.subTest(path=path):
                if path != self.path:
                    path.symlink_to(self.path)
                self.server.sock_path = path
                with patch.object(socket.socket, "accept", side_effect=OSError), \
                        self.assertRaisesRegex(FileExistsError, "non-socket"):
                    self.server.start()
                self.assertEqual(path.read_text(), "saved set")

    def test_active_socket_survives_second_start_attempt(self):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.path))
            listener.listen(4)
            with patch.object(socket.socket, "accept", side_effect=OSError), \
                    self.assertRaisesRegex(FileExistsError, "already accepting"):
                self.server.start()
            self.server.shutdown()
            with socket.socket(socket.AF_UNIX) as peer:
                peer.connect(str(self.path))

    def test_stale_socket_is_replaced_and_removed_on_shutdown(self):
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        with patch.object(socket.socket, "accept", side_effect=OSError):
            self.server.start()
        self.assertTrue(self.path.is_socket())
        self.server.shutdown()
        self.assertFalse(self.path.exists())
