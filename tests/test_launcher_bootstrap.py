"""Both launchers wait for a usable checkout when preparing a shared venv."""

import fcntl
from importlib.machinery import EXTENSION_SUFFIXES
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from venv import EnvBuilder

from _test_context import enter_context


ROOT = Path(__file__).resolve().parents[1]


class LauncherBootstrapTests(unittest.TestCase):
    def _launcher_env(self):
        work = Path(enter_context(self, tempfile.TemporaryDirectory()))
        venv = work / "shared env"
        EnvBuilder(with_pip=False, symlinks=True).create(venv)
        site = next((venv / "lib").glob("python*/site-packages"))
        # Exercise real import resolution with an offline editable install.
        (site / "pip.py").write_text('''\
if __name__ == "__main__":
    import sys
    from pathlib import Path
    checkout = Path(sys.argv[-1])
    Path(__file__).with_name("vcpi.pth").write_text(str(checkout / "src") + "\\n")
''')
        env = {**os.environ, "VENV_DIR": str(venv),
               "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
        return work, site, env

    def test_client_help_ignores_cwd_and_pythonpath(self):
        work, site, env = self._launcher_env()
        extra = work / "extra"
        extra.mkdir()
        env["PYTHONPATH"] = str(extra)
        for directory in (work, extra):
            for name in ("vcpi.py", "pip.py", "sitecustomize.py"):
                (directory / name).write_text("raise SystemExit('shadow module executed')")

        result = subprocess.run([ROOT / "vcpi", "--help"], cwd=work, env=env,
                                capture_output=True, text=True, timeout=5)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--socket", result.stdout)
        self.assertTrue((site / "vcpi.pth").exists())

    def test_wrong_origin_after_install_stops_launch_and_clears_stamps(self):
        work, site, env = self._launcher_env()
        # PYTHONPATH suggests a good checkout, but a stale module in the venv
        # still takes precedence over the editable install's .pth entry.
        env["PYTHONPATH"] = str(ROOT / "src")
        (site / "vcpi.py").write_text("print('wrong checkout launched')")
        stamps = []
        for name in ("requirements.txt", "pyproject.toml"):
            stamp = Path(env["VENV_DIR"]) / f".vcpi-{name}"
            shutil.copyfile(ROOT / name, stamp)
            stamps.append(stamp)

        result = subprocess.run([ROOT / "vcpi", "--help"], cwd=work, env=env,
                                capture_output=True, text=True, timeout=5)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(ROOT / "src"), result.stderr)
        self.assertNotIn("wrong checkout launched", result.stdout)
        self.assertTrue((site / "vcpi.pth").exists())
        for stamp in stamps:
            self.assertFalse(stamp.exists())

    def _checkout(self, root):
        package = root / "src" / "vcpi"
        package.mkdir(parents=True)
        shutil.copy2(ROOT / "src/vcpi/_bootstrap_venv.py", package)
        for name in ("vcpi", "vcpid", "requirements.txt", "pyproject.toml"):
            shutil.copy2(ROOT / name, root)
        return package

    def test_pending_installation_protects_shared_environment_but_not_other_checkouts(self):
        work, site, env = self._launcher_env()
        env["HOME"] = str(work)
        (work / ".vcpi-updates").mkdir()
        (work / ".vcpi-updates/pending").write_text("preparing\n")
        live = work / "vcpi"
        live.mkdir()
        (live / ".venv").symlink_to(env["VENV_DIR"])
        package = self._checkout(work / "other")
        (package / "__init__.py").touch()
        (package / "__main__.py").write_text('print("client")\n')
        result = subprocess.run([work / "other/vcpi"], env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("vcpiadm --rollback", result.stderr)
        self.assertFalse((site / "vcpi.pth").exists())

        (live / ".venv").unlink()
        result = subprocess.run([work / "other/vcpi"], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "client")

    def test_deployment_cannot_switch_files_during_launcher_handoff(self):
        work, _, env = self._launcher_env()
        env["HOME"] = str(work)
        root = work / "vcpi"
        package = self._checkout(root)
        (root / ".venv").symlink_to(env["VENV_DIR"])
        (root / "build_native.py").touch()
        (package / "__init__.py").write_text(f"__path__.append({str(ROOT / 'src/vcpi')!r})\n")
        # Pause at the venv interpreter boundary, even before site initialization.
        python = Path(env["VENV_DIR"]) / "bin/python"
        python.with_name("python-real").symlink_to(sys.executable)
        python.unlink()
        python.write_text("""#!/bin/sh
if [ "$3" = run ]; then
    python3 -I "$HOME/try-update.py" blocked before-import || exit 1
fi
exec "$(dirname "$0")/python-real" "$@"
""")
        python.chmod(0o755)
        (work / "try-update.py").write_text(f"""\
from pathlib import Path
import os, runpy, sys
install = runpy.run_path({str(ROOT / 'vcpiadm')!r})["Deployment"](Path.home())

def try_update(expected, phase):
    try:
        with install.transaction():
            outcome = "allowed"
    except RuntimeError as error:
        if "manual launcher" not in str(error):
            raise
        outcome = "blocked"
    if outcome != expected:
        raise SystemExit(f"{{phase}}: update {{outcome}}, expected {{expected}}")
    print(phase)

if __name__ == "__main__":
    try_update(*sys.argv[1:])
    if "INTERRUPT" in os.environ:
        install.pending.touch()
""")
        (package / "__main__.py").write_text("""\
import runpy, sys
from pathlib import Path
probe = runpy.run_path(str(Path.home() / "try-update.py"))
probe["try_update"]("blocked", "imported")
if sys.argv[1] == "cli":
    from vcpi.main import main
    main()
""")
        (package / "client.py").write_text("""\
import runpy
from pathlib import Path
def connect(path, *, panels=True):
    probe = runpy.run_path(str(Path.home() / "try-update.py"))
    probe["try_update"]("allowed", "connected")
""")
        for launcher in ("vcpi", "vcpid"):
            with self.subTest(launcher=launcher):
                result = subprocess.run([root / launcher], env=env, capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = ["before-import", "imported"]
                if launcher == "vcpi":
                    expected.append("connected")
                self.assertEqual(result.stdout.splitlines(), expected)
                result = subprocess.run([root / launcher], env={**env, "INTERRUPT": "1"},
                                        capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout.splitlines(), ["before-import"])
                self.assertIn("vcpiadm --rollback", result.stderr)
                (work / ".vcpi-updates/pending").unlink()

    def test_editable_install_switched_during_build_does_not_redirect_daemon_or_worker(self):
        work, _, env = self._launcher_env()
        daemon = self._checkout(work / "daemon")
        client = self._checkout(work / "client")
        for package in (daemon, client):
            (package / "__init__.py").write_text('''\
def report_native():
    from importlib.util import find_spec
    print(find_spec("vcpi._vcpi_native").origin)
''')
            (package / "__main__.py").write_text('''\
import multiprocessing
import sys
import vcpi
print(*sys.argv[1:], vcpi.__file__, flush=True)
if sys.argv[1] == "serve":
    worker = multiprocessing.get_context("spawn").Process(target=vcpi.report_native)
    worker.start()
    worker.join()
    sys.exit(worker.exitcode)
''')
        # The second launcher completes its editable install before the first
        # one execs Python. Only resolve the extension; do not load native code.
        (work / "daemon/build_native.py").write_text('''\
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
import subprocess
root = Path(__file__).parent
(root / "src/vcpi" / ("_vcpi_native" + EXTENSION_SUFFIXES[0])).touch()
subprocess.run([root.parent / "client/vcpi", "second"], check=True)
''')
        result = subprocess.run([work / "daemon/vcpid", "first"], cwd=work, env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"cli second {client.resolve() / '__init__.py'}",
            f"serve first {daemon.resolve() / '__init__.py'}",
            str(daemon.resolve() / ("_vcpi_native" + EXTENSION_SUFFIXES[0])),
        ])

    def test_daemons_using_distinct_venvs_serialize_one_checkout_build(self):
        work, _, env = self._launcher_env()
        root = work / "checkout"
        package = self._checkout(root)
        (package / "__init__.py").touch()
        (package / "__main__.py").write_text('print("started")\n')
        (root / "build_native.py").write_text("""\
import os
from pathlib import Path
import sys
name = os.environ["BUILDER"]
root = Path(__file__).parent
with (root / "builds").open("a") as log:
    print(name, "begin", file=log, flush=True)
    if name == "first":
        (root / "building").touch()
        sys.stdin.readline()
    print(name, "end", file=log)
""")
        second_venv = shutil.copytree(env["VENV_DIR"], work / "second env", symlinks=True)

        def launch(name, venv):
            child = subprocess.Popen(
                [root / "vcpid"], env={**env, "BUILDER": name, "VENV_DIR": str(venv)},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.addCleanup(child.communicate)
            self.addCleanup(lambda: child.poll() is None and child.kill())
            return child

        first = launch("first", env["VENV_DIR"])
        deadline = time.monotonic() + 5
        while not (root / "building").exists():
            self.assertIsNone(first.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        second = launch("second", second_venv)
        with self.assertRaises(subprocess.TimeoutExpired):
            second.communicate(timeout=0.5)
        for child in (first, second):
            output, _ = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, output)
            self.assertEqual(output.strip(), "started")
        self.assertEqual((root / "builds").read_text().splitlines(), [
            "first begin", "first end", "second begin", "second end",
        ])

    def test_failed_writer_keeps_its_lock_until_descendants_finish(self):
        for action, kill_launcher in (("build", False), ("pip", False), ("pip", True)):
            with self.subTest(action=action, kill_launcher=kill_launcher):
                self._assert_writer_keeps_lock(action, kill_launcher)

    def _assert_writer_keeps_lock(self, action, kill_launcher):
        work, site, env = self._launcher_env()
        root = work / "checkout"
        (self._checkout(root) / "__init__.py").touch()
        # Installer and compiler descendants don't inherit the lock fd.
        compiler = """\
from pathlib import Path
import sys
Path("writing").touch()
sys.stdin.readline()
Path("finished").touch()
"""
        wrapper = f"""\
if __name__ == "__main__":
    import os, signal, subprocess, sys
    subprocess.Popen([sys.executable, "-c", {compiler!r}], cwd={str(root)!r})
    os.kill(os.getpid(), signal.SIGKILL)
"""
        if action == "build":
            (root / "build_native.py").write_text(wrapper)
            executable = root / "vcpid"
            lock_path = root / "build/.vcpi-native.lock"
        else:
            (site / "pip.py").write_text(wrapper)
            executable = root / "vcpi"
            lock_path = Path(env["VENV_DIR"]) / ".vcpi-bootstrap.lock"
        launcher = subprocess.Popen(
            [executable], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not (root / "writing").exists():
                self.assertIsNone(launcher.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            if kill_launcher:
                launcher.kill()
                launcher.wait(timeout=5)
            else:
                with self.assertRaises(subprocess.TimeoutExpired):
                    launcher.wait(timeout=0.25)
            with lock_path.open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            output, _ = launcher.communicate(input="finish\n", timeout=5)
        self.assertNotEqual(launcher.returncode, 0, output)
        self.assertTrue((root / "finished").is_file())
        if not kill_launcher:
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_client_waits_for_daemon_bootstrap_of_incomplete_venv(self):
        root = Path(enter_context(self, tempfile.TemporaryDirectory()))
        self._checkout(root)

        venv = root / "shared env"
        python = venv / "bin" / "python"
        python.parent.mkdir(parents=True)
        (venv / "pyvenv.cfg").touch()
        python.write_text(f"#!{sys.executable}\n" + '''
import sys
import time
from pathlib import Path
root = Path(__file__).parents[2]
args = sys.argv[1:]
if args.pop(0) != '-I':
    raise SystemExit('expected isolated Python')
pip_ready = root / 'pip-ready'
installed = root / 'installed'
if args[:2] == ['-c', 'import pip']:
    raise SystemExit(not pip_ready.exists())
if args[0].endswith('_bootstrap_venv.py') and args[1] == 'check':
    raise SystemExit(not installed.exists())
if args[:2] == ['-m', 'ensurepip']:
    (root / 'preparing').touch()
    deadline = time.monotonic() + 5
    while not (root / 'release').exists():
        if time.monotonic() >= deadline:
            raise SystemExit('test did not release bootstrap')
        time.sleep(0.01)
    pip_ready.touch()
elif args[:2] == ['-m', 'pip']:
    if not pip_ready.exists():
        raise SystemExit('launch raced ahead of pip setup')
    if '-e' in args:
        with installed.open('a') as log:
            print('installed', file=log)
elif args[0].endswith('build_native.py'):
    if not installed.exists():
        raise SystemExit('build raced ahead of installation')
    (root / 'built').touch()
elif args[0].endswith('_bootstrap_venv.py') and args[1] == 'run' and installed.exists():
    print(args[2])
else:
    raise SystemExit(f'unexpected call: {args}')
''')
        python.chmod(0o755)
        env = {**os.environ, "VENV_DIR": str(venv),
               "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}

        def launch(name):
            child = subprocess.Popen([root / name], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, env=env)
            self.addCleanup(child.wait)
            self.addCleanup(lambda: child.poll() is None and child.kill())
            return child

        daemon = launch("vcpid")
        deadline = time.monotonic() + 3
        try:
            while not (root / "preparing").exists():
                self.assertIsNone(daemon.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            client = launch("vcpi")
            with self.assertRaises(subprocess.TimeoutExpired):
                client.communicate(timeout=0.25)
        finally:
            (root / "release").touch()

        for child, mode in ((daemon, "serve"), (client, "cli")):
            output, _ = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, output)
            self.assertEqual(output.strip(), mode)
        self.assertEqual((root / "installed").read_text(), "installed\n")
        self.assertTrue((root / "built").exists())
