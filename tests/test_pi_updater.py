"""Exercise update transactions without an audio device or real systemd."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import runpy
import shutil
import socket
import subprocess
import tempfile
from typing import Any
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "vcpiadm"


class PiUpdaterTests(unittest.TestCase):
    home: Path
    script: dict[str, Any]
    install: Any
    session: Path

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.script = runpy.run_path(str(SCRIPT))["main"].__globals__
        self.install = self.script["Deployment"](self.home)
        self.install.store.mkdir()
        self.make_release(self.install.live, "original")
        self.session = self.install.config / "session.json"
        self.session.parent.mkdir(parents=True)
        self.session.write_text("original session")

    def make_release(self, path: Path, version: str):
        python = path / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.touch()
        (path / "version").write_text(version)

    def release(self, version: str) -> tuple[Path, Path]:
        work = Path(tempfile.mkdtemp(prefix="update-", dir=self.install.store))
        target = work / "release"
        self.make_release(target, version)
        return work, target

    def version(self):
        return (self.install.live / "version").read_text()

    def test_cutover_and_manual_rollback_restore_original_path_and_session(self):
        work, target = self.release("new")
        custom = self.install.live / "sessions/local.json"
        custom.parent.mkdir()
        custom.write_text("custom set")
        started = []

        def systemctl(action):
            if action == "start":
                started.append(self.version())

        with patch.dict(self.script, run=lambda *args: None, service=systemctl, wait_for_status=lambda: None):
            self.install.switch(work, target)
            self.assertEqual(self.install.live.resolve(), target)
            self.assertEqual((self.install.live / "sessions/local.json").read_text(), "custom set")
            self.session.write_text("new session")
            self.install.rollback()

        self.assertEqual(started, ["new", "original"])
        self.assertFalse(self.install.live.is_symlink())
        self.assertFalse(self.install.record.exists())
        self.assertEqual(self.session.read_text(), "original session")
        backup, = self.install.store.glob("rollback-*/config/session.json")
        self.assertEqual(backup.read_text(), "new session")

    def test_retention_keeps_active_and_two_inactive_releases_and_preserves_rollback(self):
        targets = []

        def versions_on_disk():
            paths = [self.install.original, *self.install.store.glob("update-*/release")]
            return {(path / "version").read_text() for path in paths if path.is_dir()}

        with patch.dict(self.script, run=lambda *args: None, service=lambda action: None,
                        wait_for_status=lambda: None):
            for number in range(1, 5):
                work, target = self.release(f"release {number}")
                self.install.switch(work, target)
                os.utime(work, (number, number))
                targets.append(target)
                self.session.write_text(f"session {number}")

            self.assertEqual(self.install.live.resolve(), targets[-1])
            self.assertEqual(versions_on_disk(), {"release 2", "release 3", "release 4"})
            self.install.rollback()

        self.assertEqual(self.install.live.resolve(), targets[-2])
        self.assertEqual(self.session.read_text(), "session 3")
        self.assertEqual(versions_on_disk(), {"release 2", "release 3", "release 4"})

    def test_unhealthy_release_cannot_replace_the_active_release_or_session(self):
        first_work, first = self.release("first")
        broken_work, broken = self.release("broken")

        def status():
            if self.version() == "broken":
                self.session.write_text("broken session")
                raise RuntimeError("no status response")

        with patch.dict(self.script, run=lambda *args: None, service=lambda action: None, wait_for_status=status):
            self.install.switch(first_work, first)
            self.session.write_text("working session")
            with self.assertRaisesRegex(RuntimeError, "no status response"):
                self.install.switch(broken_work, broken)
            self.assertEqual(self.install.live.resolve(), first)
            self.assertEqual(self.session.read_text(), "working session")
            self.install.rollback()  # The failed update didn't replace the previous rollback record.
        self.assertEqual(self.version(), "original")

    def test_asset_conflict_leaves_both_files_untouched(self):
        work, target = self.release("new")
        for tree, content in ((self.install.live, "my patch"), (target, "new stock patch")):
            path = tree / "patches/voice.pd"
            path.parent.mkdir()
            path.write_text(content)
        with patch.dict(self.script, run=lambda *args: None, service=lambda action: None, wait_for_status=lambda: None):
            with self.assertRaisesRegex(RuntimeError, "Asset conflict: patches/voice.pd"):
                self.install.switch(work, target)
        self.assertEqual(self.version(), "original")
        self.assertEqual((self.install.live / "patches/voice.pd").read_text(), "my patch")
        self.assertEqual((target / "patches/voice.pd").read_text(), "new stock patch")

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_fetch_pins_the_tag_and_failed_build_leaves_the_daemon_alone(self):
        remote = self.home / "remote"
        remote.mkdir()

        def git(*args: str):
            subprocess.run(("git", *args), cwd=remote, check=True, capture_output=True)

        git("init", "-q")
        (remote / "marker").write_text("tagged revision")
        git("add", "marker")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "release")
        git("tag", "release-1")
        (remote / "marker").write_text("later revision")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qam", "later")

        def fail_build(*args: str, cwd: Path | None = None):
            if args[0] == "git":
                return subprocess.run(args, cwd=cwd, check=True, capture_output=True)
            self.assertEqual(args[0], "python3")
            assert cwd is not None
            self.assertEqual((cwd / "marker").read_text(), "tagged revision")
            raise RuntimeError("build setup failed")

        with patch.dict(self.script, run=fail_build):
            with self.assertRaisesRegex(RuntimeError, "build setup failed"):
                self.install.update(remote.as_uri(), "release-1")
        self.assertEqual(self.version(), "original")
        self.assertEqual(list(self.install.store.iterdir()), [])

    def test_readiness_waits_for_status_not_just_socket_or_banner(self):
        path = str(self.home / "test.sock")

        def serve(listener):
            for response in (b"Error: not ready\n\0\n", b"Host status\n\0\n"):
                with listener.accept()[0] as conn, conn.makefile("rb") as stream:
                    conn.settimeout(2)
                    conn.sendall(b"Welcome\n\0\n")
                    self.assertEqual(stream.readline(), b"status\n")
                    conn.sendall(response)

        with socket.socket(socket.AF_UNIX) as listener, ThreadPoolExecutor(1) as pool:
            listener.settimeout(2)
            listener.bind(path)
            listener.listen()
            task = pool.submit(serve, listener)
            with patch.dict(self.script, SOCKET=path):
                self.script["wait_for_status"](timeout=2)
            task.result(timeout=2)


if __name__ == "__main__":
    unittest.main()
