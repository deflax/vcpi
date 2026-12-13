"""Exercise update transactions without an audio device or real systemd."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import configparser
import os
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import patch
import venv


SCRIPT = Path(__file__).resolve().parents[1] / "vcpiadm"


# Each invocation loads a fresh updater. Only the appliance's systemd and
# compiler are substituted; the checkout, runtime files and journal are real.
CRASH_DRIVER = """\
import os, runpy, sys
from pathlib import Path

script, home, target, action = sys.argv[1:]
ns = runpy.run_path(script)["main"].__globals__
deployment = ns["Deployment"](Path(home))
run = ns["run"]
if action == "backup":
    copy = ns["shutil"].copy2
    def interrupt_copy(source, destination, **kwargs):
        copy(source, destination, **kwargs)
        if deployment.backups in Path(destination).parents:
            os._exit(79)
    ns["shutil"].copy2 = interrupt_copy
if action == "committed":
    remove = ns["shutil"].rmtree
    def interrupt_cleanup(path, *args, **kwargs):
        if Path(path).name.startswith("vcpi-snapshot-") and not deployment.pending.exists():
            os._exit(80)
        return remove(path, *args, **kwargs)
    ns["shutil"].rmtree = interrupt_cleanup
prepare = ns["Checkout"].prepare
def stage_files(self, *args):
    prepare(self, *args)
    if action == "prepare":
        os._exit(77)
ns["Checkout"].prepare = stage_files
replace = ns["Checkout"].replace
def switch_file(self, path, old, new, reverse):
    replace(self, path, old, new, reverse)
    if action == "checkout" and not reverse and path == Path("src/vcpi/version"):
        os._exit(74)
    if action == "recover" and reverse and path == Path("patches/voice.pd"):
        os._exit(75)
ns["Checkout"].replace = switch_file
if action == "before-sync":
    ns["sync_python"] = lambda root, stage: os._exit(78)
def status(timeout):
    assert deployment.pending.exists() and deployment.can_start()
    if action == "readiness":
        os._exit(76)
def command(*args, cwd=None, **options):
    if args == ("sudo", "-v"):
        return
    if args[-1] == "build_native.py":
        binary = cwd / "src/vcpi/_vcpi_native_probe.so"
        binary.write_text("partial")
        deployment.session.write_text("partial session")
        if action == "crash":
            os._exit(73)
        if action == "fail":
            raise RuntimeError("broken build")
        binary.write_text((cwd / "src/vcpi/version").read_text())
    else:
        run(*args, cwd=cwd)
ns.update(run=command, service=lambda action: None, wait_for_status=status, ensure_service_guard=lambda **kw: None)
if action != "installer":
    ns["run_installer"] = command
if action == "recover":
    deployment.rollback()
else:
    deployment.update((Path(home) / "remote").as_uri(), target)
"""


@unittest.skipUnless(shutil.which("git"), "requires Git")
class PiUpdaterTests(unittest.TestCase):
    script: dict[str, Any]
    install: Any

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.script = runpy.run_path(str(SCRIPT))["main"].__globals__
        self.install = self.script["Deployment"](self.home)
        self.install.store.mkdir()
        self.session = self.home / ".config/vcpi/session.json"
        self.session.parent.mkdir(parents=True)
        self.session.write_text("base session")
        self.remote = self.home / "remote"
        self.remote.mkdir()
        self.git(self.remote, "init", "-q")
        self.git(self.remote, "config", "user.name", "Test")
        self.git(self.remote, "config", "user.email", "test@example.test")
        self.write(self.remote / ".gitignore", ".venv/\nbuild/\n*.so\nsessions/*.json\n")
        self.write(self.remote / "requirements.txt", "base-deps\n")
        self.write(self.remote / "pyproject.toml", "[build-system]\n")
        self.write(self.remote / "src/vcpi/__init__.py", "")
        self.write(self.remote / "patches/voice.pd", "stock patch")
        self.write(self.remote / "patches/drums.pd", "stock drums")
        self.base = self.commit("base")
        self.root = self.install.live
        self.actions = []
        self.builds = []
        self.installs = []
        self.fail_build = None
        self.real_build = False
        services = patch.dict(self.script, run=self.run_command, run_installer=self.run_command, service=self.service,
                              wait_for_status=lambda timeout: None, ensure_service_guard=lambda **kw: None)
        services.start()
        self.addCleanup(services.stop)

    @staticmethod
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    @staticmethod
    def git(root, *args):
        return subprocess.check_output(("git", *args), cwd=root, text=True, stderr=subprocess.PIPE).strip()

    def commit(self, version, tag=None):
        self.write(self.remote / "src/vcpi/version", version)
        self.git(self.remote, "add", "-A")
        self.git(self.remote, "commit", "-qm", version)
        if tag:
            self.git(self.remote, "tag", "-am", version, tag)
        return self.git(self.remote, "rev-parse", "HEAD")

    def provision(self):
        env = self.root / ".venv"
        venv.EnvBuilder(symlinks=True).create(env)
        self.site, = env.glob("lib/python*/site-packages")
        self.editable = self.site / "vcpi.pth"
        self.editable.write_text(f"{self.root / 'src'}\n")
        for name in self.script["PACKAGE_INPUTS"]:
            shutil.copyfile(self.root / name, self.root / ".venv" / f".vcpi-{name}")
        self.write(self.binary, self.version())

    def install_checkout(self, legacy=False):
        if legacy:
            self.root = self.install.store / "update-old/release"
            self.root.parent.mkdir()
        self.git(self.home, "clone", "-q", "--depth=1", "--no-tags", self.remote.as_uri(), self.root)
        if legacy:
            self.install.live.symlink_to(self.root)
        self.provision()

    @property
    def binary(self):
        return self.root / "src/vcpi/_vcpi_native_probe.so"

    def version(self):
        return (self.root / "src/vcpi/version").read_text()

    def service(self, action):
        if action == "start":
            self.assertTrue(self.install.pending.is_file())
            self.assertTrue(self.install.can_start())
        version = self.root / "src/vcpi/version"
        self.actions.append((action, version.read_text() if version.exists() else None))

    def run_command(self, *args, cwd=None, **options):
        if args == ("sudo", "-v"):
            return
        if args[0] == "cmake":
            subprocess.run(args, cwd=cwd, check=True, capture_output=True)
            return
        if args[0] == "git":
            subprocess.run(args, cwd=cwd, check=True, capture_output=True)
            return
        self.assertEqual(args[0], self.root / ".venv/bin/python")
        self.assertEqual(cwd, self.root)
        if args[1:] == ("-I", "-m", "pip", "install", "-e", "."):
            self.installs.append((self.root / "requirements.txt").read_text())
            self.editable.write_text(f"{cwd / 'src'}\n")
            return
        self.assertEqual(args[1:], ("build_native.py",))
        self.builds.append(self.version())
        if self.real_build:
            subprocess.run(args, cwd=cwd, check=True, capture_output=True, **options)
        else:
            self.write(self.binary, self.version())
        if self.version() == self.fail_build:
            raise RuntimeError("native build failed after writing the binary")

    def assert_revision(self, commit):
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), commit)
        self.assertEqual(self.git(self.root, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")

    def test_service_and_spawned_owner_ignore_other_editable_checkout(self):
        self.install_checkout(legacy=True)
        self.write(self.root / "vcpi.py", "raise SystemExit('working directory shadow')\n")
        self.write(self.remote / "src/vcpi/__init__.py", "raise SystemExit('other checkout')\n")
        self.editable.write_text(f"{self.remote / 'src'}\n")
        self.write(self.root / "src/vcpi/__init__.py", """\
def owner():
    print(__file__)
""")
        self.write(self.root / "src/vcpi/__main__.py", """\
import multiprocessing, sys, vcpi
print(sys.flags.isolated, *sys.argv[1:], vcpi.__file__, flush=True)
worker = multiprocessing.get_context("spawn").Process(target=vcpi.owner)
worker.start()
worker.join()
sys.exit(worker.exitcode)
""")
        unit = configparser.ConfigParser(strict=False)
        unit.read(SCRIPT.parent / "rpi-build/services/payload.service")
        command = shlex.split(unit["Service"]["ExecStart"])
        command = [arg.replace("/home/pi/vcpi", str(self.install.live)) for arg in command]
        # In a readiness probe the updater still holds both launcher locks.
        with self.install.transaction():
            result = subprocess.check_output(command, cwd=self.root, text=True, timeout=5)
        source = self.install.live / "src/vcpi/__init__.py"
        self.assertEqual(result.splitlines(), [
            f"1 serve --socket /run/vcpi/vcpi.sock {source}", str(source),
        ])
        (self.root / "src/vcpi/__init__.py").unlink()
        failed = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Wrong vcpi checkout", failed.stderr)

    def test_equal_size_python_changes_and_failed_restart_do_not_reuse_bytecode(self):
        module = Path("src/vcpi/revision.py")
        self.write(self.remote / module, "version = 'base'\n")
        before = self.commit("base code")
        self.install_checkout()
        self.write(self.remote / module, "version = 'next'\n")
        target = self.commit("next code")
        observed = []

        def loaded_version():
            # Model a Pi whose clock doesn't advance between checkouts.
            os.utime(self.root / module, (1000000000, 1000000000))
            return subprocess.check_output(
                (self.root / ".venv/bin/python", "-I", "-c", "from vcpi.revision import version; print(version)"),
                cwd=self.root, text=True,
            ).strip()

        def status(timeout):
            observed.append(loaded_version())
            if self.version() == "next code":
                raise RuntimeError("unhealthy target")

        self.assertEqual(loaded_version(), "base")
        with patch.dict(self.script, wait_for_status=status):
            with self.assertRaisesRegex(RuntimeError, "unhealthy target"):
                self.install.update(self.remote.as_uri(), target)
        self.assert_revision(before)
        self.assertEqual(observed, ["next", "base"])

    def test_matching_stamps_do_not_mask_another_editable_checkout(self):
        self.install_checkout(legacy=True)
        self.editable.write_text(f"{self.remote / 'src'}\n")
        target = self.commit("python only")
        with patch.dict(os.environ, PYTHONPATH=str(self.root / "src")):
            self.install.update(self.remote.as_uri(), target)
        self.assertEqual(self.installs, ["base-deps\n"])
        self.assertEqual(Path(self.editable.read_text().strip()), self.root / "src")

    def test_shadowed_install_leaves_original_environment_intact(self):
        self.install_checkout()
        self.write(self.site / "vcpi/__init__.py", "")
        target = self.commit("target")
        with self.assertRaisesRegex(RuntimeError, "still cannot find vcpi"):
            self.install.update(self.remote.as_uri(), target)
        self.assertEqual(self.installs, ["base-deps\n"])
        for name in self.script["PACKAGE_INPUTS"]:
            self.assertEqual((self.root / ".venv" / f".vcpi-{name}").read_bytes(), (self.root / name).read_bytes())

    def test_select_tag_and_sha_then_restore_each_revision_offline(self):
        self.install_checkout(legacy=True)
        custom = self.root / "sessions/local.json"
        self.write(custom, "base set")
        cache = self.root / "build/cache-object"
        self.write(cache, "existing native object")
        inode = cache.stat().st_ino
        tagged = self.commit("tagged", tag="release-1")
        later = self.commit("later")

        self.install.update(self.remote.as_uri(), "release-1")
        self.assert_revision(tagged)
        self.assertEqual(self.session.read_text(), "base session")
        self.assertEqual(custom.read_text(), "base set")
        self.session.write_text("tagged session")
        custom.write_text("tagged set")
        self.install.update(self.remote.as_uri(), later.upper())
        self.assert_revision(later)
        self.session.write_text("later session")
        self.write(self.root / "samples/new.wav", "later sample")

        missing_remote = (self.home / "offline").as_uri()
        self.install.update(missing_remote, "release-1")
        self.assert_revision(tagged)
        self.assertEqual(self.binary.read_text(), "tagged")
        self.assertEqual(self.session.read_text(), "tagged session")
        self.assertEqual(custom.read_text(), "tagged set")
        self.assertFalse((self.root / "samples/new.wav").exists())
        self.install.update(missing_remote, self.base)
        self.assert_revision(self.base)
        self.assertEqual(self.binary.read_text(), "base")
        self.assertEqual(self.session.read_text(), "base session")
        self.assertEqual(custom.read_text(), "base set")
        self.install.rollback()
        self.assert_revision(tagged)
        self.assertEqual(self.binary.read_text(), "tagged")
        self.assertEqual(self.builds, ["tagged", "later"])
        self.assertEqual(self.installs, [])
        self.assertEqual(self.install.live.resolve(), self.root)
        self.assertEqual(cache.stat().st_ino, inode)

    def interrupt(self, target, action):
        return subprocess.run(
            (sys.executable, "-c", CRASH_DRIVER, str(SCRIPT), str(self.home), target, action),
            capture_output=True, text=True,
        )

    def interrupt_installer(self, name):
        self.install_checkout()
        writer = """\
from pathlib import Path
import sys
Path("writing").touch()
sys.stdin.readline()
Path("src/vcpi/_vcpi_native_probe.so").write_text("late write")
"""
        if name == "pip.py":
            self.write(self.remote / "requirements.txt", "target-deps\n")
            self.write(self.site / name, writer)
        else:
            if sys.platform == "linux":
                # The build wrapper exits, but a compiler with no inherited
                # updater descriptors is still writing to the installation.
                writer = f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {writer!r}])"
            self.write(self.remote / name, writer)
        target = self.commit("target")
        updater = subprocess.Popen(
            (sys.executable, "-c", CRASH_DRIVER, str(SCRIPT), str(self.home), target, "installer"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not (self.root / "writing").exists():
                self.assertIsNone(updater.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            updater.kill()
            updater.wait(timeout=5)
            with self.assertRaisesRegex(RuntimeError, "Another vcpi update"):
                self.install.rollback()
            self.assert_revision(target)
        finally:
            if updater.poll() is None:
                updater.kill()
            updater.communicate(input="finish\n", timeout=5)
        self.assertEqual(self.binary.read_text(), "late write")
        self.install.rollback()
        self.assert_revision(self.base)
        self.assertEqual(self.binary.read_text(), "base")

    def test_pip_excludes_recovery_after_updater_is_killed(self):
        self.interrupt_installer("pip.py")

    def test_native_writer_excludes_recovery_after_updater_is_killed(self):
        self.interrupt_installer("build_native.py")

    def test_interrupted_backup_reclaims_only_the_unpublished_copy(self):
        self.install_checkout()
        target = self.commit("target")
        self.install.update(self.remote.as_uri(), target)
        self.install.rollback()
        directory = self.install.backups / self.base
        latest = (directory / "latest").resolve(strict=True)
        other = directory / "snapshot-other"
        self.write(other / "files", "unrelated")
        self.write(self.root / "samples/local.wav", "recording")
        failed = self.interrupt(target, "backup")
        self.assertEqual(failed.returncode, 79, failed.stderr)
        partial, = directory.glob("snapshot-*/assets/samples/local.wav")
        self.assertEqual(partial.read_text(), "recording")
        self.install.rollback()
        self.assertEqual(set(directory.glob("snapshot-*")), {latest, other})
        self.assertEqual((directory / "latest").resolve(strict=True), latest)
        self.assertEqual((other / "files").read_text(), "unrelated")
        self.assertEqual((self.root / "samples/local.wav").read_text(), "recording")
        self.assertTrue(self.install.can_start())

    def test_interrupted_committed_cleanup_reclaims_stage_without_reverting(self):
        self.install_checkout()
        self.write(self.remote / "requirements.txt", "target-deps\n")
        self.write(self.site / "pip.py",
                   "import pathlib, sys; pathlib.Path(sys.prefix, 'installed').write_text('target')")
        installed = self.root / ".venv/installed"
        installed.write_text("base")
        other = self.root / ".git/vcpi-snapshot-other/files"
        self.write(other, "unrelated")
        target = self.commit("target")
        failed = self.interrupt(target, "committed")
        self.assertEqual(failed.returncode, 80, failed.stderr)
        self.assertTrue(self.install.can_start())
        parked, = (self.root / ".git").glob("vcpi-snapshot-*/venv/installed")
        self.assertEqual(parked.read_text(), "base")
        self.install.update(self.remote.as_uri(), target)
        self.assertFalse(parked.parents[1].exists())
        self.assert_revision(target)
        self.assertEqual(self.actions, [])
        self.assertEqual(installed.read_text(), "target")
        self.assertEqual(other.read_text(), "unrelated")
        self.assertEqual(self.install.previous.read_text().strip(), self.base)

    def test_interrupted_preparation_reclaims_only_its_staged_files(self):
        self.install_checkout()
        other = self.root / ".git/vcpi-snapshot-other/files"
        self.write(other, "unrelated")
        target = self.commit("target")
        failed = self.interrupt(target, "prepare")
        self.assertEqual(failed.returncode, 77, failed.stderr)
        self.assertFalse(self.install.can_start())
        stage, = (self.root / ".git").glob("vcpi-snapshot-*/incoming/src/vcpi/version")
        self.assertEqual(stage.read_text(), "target")
        with patch.dict(self.script, wait_for_status=lambda timeout: self.fail("no status")):
            with self.assertRaisesRegex(AssertionError, "no status"):
                self.install.rollback()
        self.assertFalse(stage.parents[3].exists())
        self.install.rollback()
        self.assertTrue(self.install.can_start())
        self.assertEqual(other.read_text(), "unrelated")
        self.assertEqual(self.version(), "base")

    def test_interrupted_checkout_replays_mixed_tree_and_own_git_locks(self):
        self.install_checkout()
        self.write(self.remote / "patches/voice.pd", "new stock patch")
        self.write(self.remote / "src/vcpi/added", "new source")
        self.write(self.remote / "zzz", "not installed yet")
        target = self.commit("target")
        failed = self.interrupt(target, "checkout")
        self.assertEqual(failed.returncode, 74, failed.stderr)
        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.version(), "target")
        self.assertFalse((self.root / "zzz").exists())
        self.assertTrue((self.root / ".git/index.lock").exists())
        self.assertFalse(self.install.can_start())
        self.write(self.root / "src/local", "new local source")
        self.write(self.root / "sessions/late.json", "unsaved set")
        retry = self.interrupt(target, "recover")
        self.assertEqual(retry.returncode, 75, retry.stderr)
        self.assertFalse(self.install.can_start())
        self.install.rollback()
        self.assert_revision(self.base)
        self.assertEqual(self.version(), "base")
        self.assertEqual((self.root / "patches/voice.pd").read_text(), "stock patch")
        self.assertFalse((self.root / "src/vcpi/added").exists())
        self.assertEqual((self.root / "src/local").read_text(), "new local source")
        self.assertEqual((self.root / "sessions/late.json").read_text(), "unsaved set")
        self.assertFalse((self.root / ".git/index.lock").exists())
        self.assertFalse((self.root / ".git/HEAD.lock").exists())
        self.assertTrue(self.install.can_start())

    def test_recovery_refuses_foreign_index_lock_and_unsaved_tracked_edit(self):
        self.install_checkout()
        target = self.commit("target")
        failed = self.interrupt(target, "crash")
        self.assertEqual(failed.returncode, 73, failed.stderr)
        lock = self.root / ".git/index.lock"
        lock.write_text("someone else's Git operation")
        with self.assertRaises(FileExistsError):
            self.install.rollback()
        self.assertEqual(lock.read_text(), "someone else's Git operation")
        lock.unlink()
        source = self.root / "src/vcpi/version"
        source.write_text("user change")
        with self.assertRaisesRegex(RuntimeError, "Checkout conflict"):
            self.install.rollback()
        self.assertEqual(source.read_text(), "user change")
        self.assertFalse(self.install.can_start())
        source.rename(self.root / "saved-version")
        self.install.rollback()
        self.assertEqual(self.version(), "base")

    def test_readiness_permit_does_not_survive_killed_updater(self):
        self.install_checkout()
        self.write(self.remote / "requirements.txt", "target-deps\n")
        self.write(self.site / "pip.py", """\
from pathlib import Path
import sys
Path(sys.prefix, "installed").write_text("target")
""")
        package = self.root / ".venv/installed"
        package.write_text("base")
        target = self.commit("target")
        failed = self.interrupt(target, "readiness")
        self.assertEqual(failed.returncode, 76, failed.stderr)
        self.assert_revision(target)
        self.assertEqual(package.read_text(), "target")
        self.assertFalse(self.install.can_start())
        self.assertFalse(self.install.previous.exists())
        with patch.dict(self.script, wait_for_status=lambda timeout: self.fail("no status")):
            with self.assertRaisesRegex(AssertionError, "no status"):
                self.install.rollback()
        self.assertEqual(self.actions[-1], ("stop", "base"))
        self.assertFalse(self.install.can_start())
        self.assertEqual(package.read_text(), "base")
        self.install.rollback()
        self.assertTrue(self.install.can_start())
        self.assert_revision(self.base)
        self.assertEqual(package.read_text(), "base")

    def test_interrupted_checkout_repaired_by_fresh_same_target_updater(self):
        self.install_checkout()
        working = self.commit("working")
        target = self.commit("target")
        self.install.update(self.remote.as_uri(), working)
        self.session.write_text("working session")

        crash = self.interrupt(target, "crash")
        self.assertEqual(crash.returncode, 73, crash.stderr)
        self.assert_revision(target)
        self.assertEqual(self.binary.read_text(), "partial")
        self.assertEqual(self.install.previous.read_text().strip(), self.base)
        failed_retry = self.interrupt(target, "fail")
        self.assertNotEqual(failed_retry.returncode, 0)
        self.assertIn("broken build", failed_retry.stderr)
        self.assert_revision(working)
        self.assertEqual(self.binary.read_text(), "working")
        self.assertEqual(self.session.read_text(), "working session")
        self.assertEqual(self.install.previous.read_text().strip(), self.base)

        self.assertEqual(self.interrupt(target, "crash").returncode, 73)
        success = self.interrupt(target, "succeed")
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assert_revision(target)
        self.assertEqual(self.binary.read_text(), "target")
        self.assertEqual(self.install.previous.read_text().strip(), working)


    def test_interrupted_publish_blocks_launchers_until_environment_recovery(self):
        for path in ("vcpi", "vcpid", "src/vcpi/_bootstrap_venv.py"):
            shutil.copy2(SCRIPT.parent / path, self.remote / path)
        self.base = self.commit("provisioned")
        self.install_checkout(legacy=True)
        self.write(self.remote / "requirements.txt", "target-deps\n")
        target = self.commit("target")
        dependency = self.site / "dependency.py"
        dependency.write_text("working")
        self.write(self.site / "pip.py", f"open({str(dependency)!r}, 'w').write('replaced')\n")
        failed = self.interrupt(target, "before-sync")
        self.assertEqual(failed.returncode, 78, failed.stderr)
        self.assert_revision(target)

        venv = self.install.live / ".venv"
        for launcher in ("vcpi", "vcpid"):
            result = subprocess.run(
                [self.install.live / launcher], capture_output=True, text=True, timeout=5,
                env={**os.environ, "HOME": str(self.home), "VENV_DIR": str(venv)},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("vcpiadm --rollback", result.stderr)
            self.assertEqual((venv / ".vcpi-requirements.txt").read_text(), "base-deps\n")
        self.install.rollback()
        self.assert_revision(self.base)
        self.assertEqual(dependency.read_text(), "working")
        self.assertTrue(self.install.can_start())

    def test_client_waits_for_failed_checkout_and_dependency_recovery(self):
        bootstrap = Path("src/vcpi/_bootstrap_venv.py")
        shutil.copyfile(SCRIPT.parent / bootstrap, self.remote / bootstrap)
        self.base = self.commit("provisioned")
        self.install_checkout(legacy=True)
        self.write(self.remote / "requirements.txt", "target-deps\n")
        broken = self.commit("broken")
        self.fail_build = "broken"
        venv = self.root / ".venv"
        client_driver = """\
from pathlib import Path
import runpy, sys
bootstrap = Path(sys.argv.pop(1))
runpy.run_path(str(bootstrap))["main"]()
print(bootstrap.with_name("version").read_text())
"""
        checkout = self.script["Checkout"]
        publish = checkout.install

        def install(state, *, reverse=False):
            nonlocal client
            publish(state, reverse=reverse)
            if not reverse:
                client = subprocess.Popen(
                    [sys.executable, "-I", "-c", client_driver, self.install.live / bootstrap, "prepare", venv],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
                self.addCleanup(client.wait)
                self.addCleanup(lambda: client.poll() is None and client.kill())
            with self.assertRaises(subprocess.TimeoutExpired):
                client.communicate(timeout=0.25)

        client = None
        with patch.object(checkout, "install", install):
            with self.assertRaisesRegex(RuntimeError, "native build failed"):
                self.install.update(self.remote.as_uri(), broken)
        output, _ = client.communicate(timeout=5)
        self.assertEqual(client.returncode, 0, output)
        self.assertEqual(output.strip(), "provisioned")
        self.assertEqual(self.installs, ["target-deps\n"])

    def test_installed_entry_point_survives_transaction_cleanup(self):
        self.install_checkout(legacy=True)
        self.write(self.remote / "requirements.txt", "target-deps\n")
        self.write(self.site / "pip.py", r"""\
from pathlib import Path
import sys
script = Path(sys.prefix, "bin/probe")
script.write_text(f"#!{sys.executable}\nimport sys; print(sys.prefix)\n")
script.chmod(0o755)
""")
        result = self.interrupt(self.commit("target"), "succeed")
        self.assertEqual(result.returncode, 0, result.stderr)
        command = self.install.live / ".venv/bin/probe"
        prefix = subprocess.check_output([command], text=True).strip()
        self.assertEqual(Path(prefix).resolve(), self.root / ".venv")

    def test_partial_pip_failure_recovers_offline_without_reinstalling(self):
        self.install_checkout(legacy=True)
        self.write(self.remote / "requirements.txt", "target-deps\n")
        target = self.commit("target")
        package = self.site / "dependency.py"
        package.write_text("working")
        stamp = self.root / ".venv/.vcpi-requirements.txt"
        original = stamp.stat()

        def offline(*args, cwd):
            self.installs.append(self.version())
            package.write_text("partial")
            self.editable.unlink()
            self.binary.unlink()
            self.session.write_text("partial session")
            raise RuntimeError("package index unavailable")

        with patch.dict(self.script, run_installer=offline):
            with self.assertRaisesRegex(RuntimeError, "^package index unavailable$"):
                self.install.update(self.remote.as_uri(), target)

        self.assertEqual(self.installs, ["target"])
        self.assert_revision(self.base)
        self.assertEqual(package.read_text(), "working")
        self.assertEqual(self.editable.read_text(), f"{self.root / 'src'}\n")
        self.assertTrue(os.path.samestat(original, stamp.stat()))
        self.assertEqual(stamp.read_text(), "base-deps\n")
        self.assertEqual(self.binary.read_text(), "base")
        self.assertEqual(self.session.read_text(), "base session")
        self.assertEqual(self.actions[-1], ("start", "base"))
        self.assertFalse(self.install.pending.exists())

    def test_failed_build_restores_checkout_binary_and_changed_dependencies(self):
        self.install_checkout()
        self.write(self.remote / "requirements.txt", "target-deps\n")
        broken = self.commit("broken")
        self.fail_build = "broken"

        with self.assertRaisesRegex(RuntimeError, "native build failed"):
            self.install.update(self.remote.as_uri(), broken)

        self.assert_revision(self.base)
        self.assertEqual(self.actions, [("stop", "base"), ("start", "base")])
        self.assertEqual(self.binary.read_text(), "base")
        self.assertEqual(self.session.read_text(), "base session")
        self.assertEqual(self.installs, ["target-deps\n"])

    def test_unhealthy_revision_restores_session_and_keeps_previous_rollback(self):
        self.install_checkout()
        working = self.commit("working")
        broken = self.commit("broken")

        def status(timeout):
            if self.version() == "broken":
                self.session.write_text("broken session")
                raise RuntimeError("no status response")

        with patch.dict(self.script, wait_for_status=status):
            self.install.update(self.remote.as_uri(), working)
            self.session.write_text("working session")
            with self.assertRaisesRegex(RuntimeError, "no status response"):
                self.install.update(self.remote.as_uri(), broken)
            self.assert_revision(working)
            self.assertEqual(self.session.read_text(), "working session")
            self.install.rollback()

        self.assert_revision(self.base)
        self.assertEqual(self.session.read_text(), "base session")

    def test_failed_stop_keeps_running_target_intact_until_recovery(self):
        self.install_checkout()
        target = self.commit("target")

        def service(action):
            self.service(action)
            if self.version() == "target" and action == "stop":
                raise RuntimeError("stop failed")

        def status(timeout):
            self.session.write_text("target session")
            raise RuntimeError("no status response")

        with patch.dict(self.script, service=service, wait_for_status=status):
            with self.assertRaisesRegex(RuntimeError, "stop failed"):
                self.install.update(self.remote.as_uri(), target)
        self.assert_revision(target)
        self.assertEqual(self.version(), "target")
        self.assertEqual(self.binary.read_text(), "target")
        self.assertEqual(self.session.read_text(), "target session")
        self.assertFalse(self.install.can_start())
        self.install.rollback()
        self.assertEqual(self.actions[-2:], [("stop", "target"), ("start", "base")])
        self.assert_revision(self.base)
        self.assertEqual(self.session.read_text(), "base session")

    def test_interrupted_stop_after_start_error_does_not_revert_live_files(self):
        self.install_checkout()
        target = self.commit("target")

        def service(action):
            self.service(action)
            if self.version() == "target":
                if action == "start":
                    raise RuntimeError("start failed")
                raise KeyboardInterrupt

        with patch.dict(self.script, service=service):
            with self.assertRaises(KeyboardInterrupt):
                self.install.update(self.remote.as_uri(), target)
        self.assert_revision(target)
        self.assertEqual(self.binary.read_text(), "target")
        self.assertFalse(self.install.can_start())
        self.install.rollback()
        self.assert_revision(self.base)

    def test_restore_tracked_asset_edits_and_absences(self):
        self.install_checkout()
        voice, drums = self.root / "patches/voice.pd", self.root / "patches/drums.pd"
        voice.write_text("my patch")
        drums.unlink()
        self.session.unlink()
        release = self.commit("next")

        self.install.update(self.remote.as_uri(), release)
        self.assertEqual(voice.read_text(), "my patch")
        self.assertEqual(drums.read_text(), "stock drums")
        self.session.write_text("next session")
        voice.write_text("later edit")
        self.install.rollback()

        self.assertEqual(voice.read_text(), "my patch")
        self.assertFalse(drums.exists())
        self.assertFalse(self.session.exists())

    def test_rollback_restores_linked_session_target_or_its_absence(self):
        self.install_checkout()
        destination = self.home / "sets/active.json"
        self.session.unlink()
        self.session.symlink_to("../../sets/active.json")
        target = self.commit("next")

        self.install.update(self.remote.as_uri(), target)
        self.write(destination, "next session")
        self.install.rollback()
        self.assertTrue(self.session.is_symlink())
        self.assertFalse(destination.exists())

        self.write(destination, "base session")
        self.install.rollback()
        self.assertEqual(destination.read_text(), "next session")
        self.install.rollback()
        self.assertEqual(self.session.readlink(), Path("../../sets/active.json"))
        self.assertEqual(destination.read_text(), "base session")

    def test_failed_return_recovers_automatic_session_in_legacy_assets(self):
        self.install_checkout(legacy=True)
        destination = self.root / "sessions/active.json"
        self.session.unlink()
        self.session.symlink_to("../../vcpi/sessions/active.json")
        self.write(destination, "base session")
        target = self.commit("next")
        self.install.update(self.remote.as_uri(), target)
        destination.write_text("next session")

        def status(timeout):
            if self.version() == "base":
                self.assertEqual(self.session.read_text(), "base session")
                # The daemon can also atomically save during a failed start.
                temporary = destination.with_suffix(".tmp")
                temporary.write_text("failed attempt")
                temporary.replace(destination)
                raise RuntimeError("no response")

        with patch.dict(self.script, wait_for_status=status):
            with self.assertRaisesRegex(RuntimeError, "^no response$"):
                self.install.rollback()
        self.assert_revision(target)
        self.assertTrue(self.install.can_start())
        self.assertEqual(self.session.readlink(), Path("../../vcpi/sessions/active.json"))
        self.assertEqual(destination.read_text(), "next session")
        self.install.rollback()
        self.assert_revision(self.base)
        self.assertEqual(destination.read_text(), "base session")

    def test_switch_leaves_new_ignored_assets_outside_the_snapshot_alone(self):
        self.install_checkout()
        release = self.commit("next")
        added = self.root / "sessions/late.json"
        save = self.install.save

        def late_file(root, commit):
            backup = save(root, commit)
            self.write(added, "late set")
            return backup

        with patch.object(self.install, "save", late_file):
            self.install.update(self.remote.as_uri(), release)
        self.assert_revision(release)
        self.assertEqual(added.read_text(), "late set")

    def test_switch_preserves_assets_created_or_edited_after_snapshot(self):
        self.install_checkout()
        release = self.commit("next")
        self.install.update(self.remote.as_uri(), release)
        local = self.root / "samples/late.wav"
        voice = self.root / "patches/voice.pd"
        voice.write_text("saved patch")
        save = self.install.save

        def late_files(root, commit):
            backup = save(root, commit)
            self.write(local, "recording")
            voice.write_text("newer patch")
            return backup

        with patch.object(self.install, "save", late_files):
            with self.assertRaisesRegex(RuntimeError, "Asset conflict: patches/voice.pd"):
                self.install.rollback()
        self.assert_revision(release)
        self.assertEqual(local.read_text(), "recording")
        self.assertEqual(voice.read_text(), "newer patch")
        self.assertFalse(self.install.pending.exists())

    def test_recovery_preserves_edits_to_partially_installed_saved_assets(self):
        self.install_checkout()
        local = self.root / "sessions/local.json"
        self.write(local, "base set")
        target = self.commit("target")
        self.install.update(self.remote.as_uri(), target)
        local.write_text("target set")
        self.install.rollback()
        failed = self.interrupt(target, "checkout")
        self.assertEqual(failed.returncode, 74, failed.stderr)
        self.assertEqual(local.read_text(), "target set")
        local.write_text("late edit")
        with self.assertRaisesRegex(RuntimeError, "Asset conflict: sessions/local.json"):
            self.install.rollback()
        self.assertEqual(local.read_text(), "late edit")
        self.assertFalse(self.install.can_start())
        local.rename(self.root / "sessions/rescued.json")
        self.install.rollback()
        self.assertEqual(local.read_text(), "base set")
        self.assertEqual((self.root / "sessions/rescued.json").read_text(), "late edit")

    def test_asset_conflict_leaves_checkout_and_local_file_unchanged(self):
        self.install_checkout()
        branch = self.git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        local = self.root / "patches/voice.pd"
        local.write_text("my patch")
        self.write(self.remote / "patches/voice.pd", "new stock patch")
        release = self.commit("conflict")

        with self.assertRaisesRegex(RuntimeError, "Asset conflict: patches/voice.pd"):
            self.install.update(self.remote.as_uri(), release)

        self.assertEqual(self.git(self.root, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(self.root, "rev-parse", "--abbrev-ref", "HEAD"), branch)
        self.assertEqual(local.read_text(), "my patch")
        self.assertEqual(self.git(self.remote, "show", f"{release}:patches/voice.pd"), "new stock patch")
        self.assertEqual(self.actions, [("stop", "base"), ("start", "base")])

    def test_dirty_source_is_not_overwritten_or_deployed(self):
        self.install_checkout()
        release = self.commit("next")
        self.write(self.root / "src/vcpi/version", "local source")

        with self.assertRaisesRegex(RuntimeError, "local source changes"):
            self.install.update(self.remote.as_uri(), release)

        self.assertEqual(self.version(), "local source")
        self.assertEqual(self.actions, [])

    def file_directory_transitions(self):
        leaf = self.remote / "patches/voice.pd"
        branch = self.remote / "src/config"
        self.write(branch / "nested/value", "original")
        before = self.commit("before")
        self.install_checkout()
        leaf.unlink()
        self.write(leaf / "nested/voice", "target voice")
        shutil.rmtree(branch)
        self.write(branch, "flat")
        return before, self.commit("after")

    def test_file_directory_switch_and_rollback_in_both_directions(self):
        before, target = self.file_directory_transitions()
        self.install.update(self.remote.as_uri(), target)
        self.assertEqual((self.root / "patches/voice.pd/nested/voice").read_text(), "target voice")
        self.assertEqual((self.root / "src/config").read_text(), "flat")
        self.install.rollback()
        self.assert_revision(before)
        self.assertEqual((self.root / "patches/voice.pd").read_text(), "stock patch")
        self.assertEqual((self.root / "src/config/nested/value").read_text(), "original")

    def test_directory_to_file_refuses_untracked_content_and_restores_siblings(self):
        self.write(self.remote / "src/config/nested/value", "original")
        before = self.commit("before")
        self.install_checkout()
        local = self.root / "src/config/private"
        self.write(local, "local")
        shutil.rmtree(self.remote / "src/config")
        self.write(self.remote / "src/config", "flat")
        target = self.commit("after")

        with self.assertRaisesRegex(RuntimeError, "Checkout conflict: src/config"):
            self.install.update(self.remote.as_uri(), target)
        self.assert_revision(before)
        self.assertEqual(local.read_text(), "local")
        self.assertEqual((self.root / "src/config/nested/value").read_text(), "original")
        self.assertTrue(self.install.can_start())

    def test_recovery_preserves_late_file_inside_new_directory_and_can_retry(self):
        self.install_checkout()
        leaf = self.remote / "patches/voice.pd"
        leaf.unlink()
        self.write(leaf / "nested/voice", "target voice")
        target = self.commit("after")
        failed = self.interrupt(target, "crash")
        self.assertEqual(failed.returncode, 73, failed.stderr)
        local = self.root / "patches/voice.pd/recording"
        self.write(local, "late recording")

        with self.assertRaisesRegex(RuntimeError, "Asset conflict: patches/voice.pd"):
            self.install.rollback()
        self.assertEqual(local.read_text(), "late recording")
        self.assertFalse(self.install.can_start())
        local.rename(self.home / "saved")
        self.install.rollback()
        self.assert_revision(self.base)
        self.assertEqual((self.root / "patches/voice.pd").read_text(), "stock patch")
        self.assertTrue(self.install.can_start())

    def test_interrupted_file_directory_transitions_recover_in_dependency_order(self):
        before, target = self.file_directory_transitions()
        failed = self.interrupt(target, "checkout")
        self.assertEqual(failed.returncode, 74, failed.stderr)
        retry = self.interrupt(target, "recover")
        self.assertEqual(retry.returncode, 75, retry.stderr)
        self.install.rollback()
        self.assert_revision(before)
        self.assertEqual((self.root / "patches/voice.pd").read_text(), "stock patch")
        self.assertEqual((self.root / "src/config/nested/value").read_text(), "original")
        self.assertTrue(self.install.can_start())

    def test_image_snapshot_can_be_restored_without_relocating_it(self):
        self.write(self.root / "src/vcpi/version", "locally edited image")
        self.write(self.root / "src/vcpi/__init__.py", "")
        self.write(self.root / ".vcpi-revision", self.base + "\n")
        self.write(self.root / "requirements.txt", "base-deps\n")
        self.write(self.root / "pyproject.toml", "[build-system]\n")
        self.write(self.root / "patches/voice.pd", "stock patch")
        self.write(self.root / "build/CMakeCache.txt", "image cache")
        self.provision()
        release = self.commit("new")

        self.install.update(self.remote.as_uri(), release)
        self.assert_revision(release)
        snapshot = self.install.previous.read_text().strip()
        self.assertNotEqual(snapshot, self.base)
        self.install.rollback()

        self.assert_revision(snapshot)
        self.assertEqual(self.version(), "locally edited image")
        self.assertEqual(self.binary.read_text(), "locally edited image")
        self.assertEqual((self.root / "patches/voice.pd").read_text(), "stock patch")
        self.assertEqual((self.root / "build/CMakeCache.txt").read_text(), "image cache")
        self.assertEqual(self.builds, ["new"])

    def test_rollback_restores_binary_with_missing_or_incomplete_build_cache(self):
        shutil.copyfile(SCRIPT.parent / "build_native.py", self.remote / "build_native.py")
        project = self.remote / "src/engine/CMakeLists.txt"
        self.write(project, "cmake_minimum_required(VERSION 3.22)\nproject(probe NONE)\n"
                            'include("${FETCHCONTENT_BASE_DIR}/dep.cmake")\n')
        before = self.commit("before")
        self.install_checkout()
        build = self.script["native_build_dir"](self.root)
        base = build / "_deps"
        self.write(build / "CMakeCache.txt", f"FETCHCONTENT_BASE_DIR:PATH={base}\n")
        self.write(base / "dep.cmake", "# cached dependency\n")
        project.unlink()
        target = self.commit("after")
        self.install.update(self.remote.as_uri(), target)
        (base / "dep.cmake").unlink()
        self.session.write_text("target session")

        self.install.rollback()
        self.assert_revision(before)
        self.assertEqual(self.binary.read_text(), "before")
        self.assertEqual(self.session.read_text(), "base session")
        self.assertTrue(self.install.can_start())
        self.install.rollback()
        self.assert_revision(target)
        shutil.rmtree(build)
        self.install.rollback()
        self.assert_revision(before)
        self.assertEqual(self.binary.read_text(), "before")
        self.assertTrue(self.install.can_start())
        self.assertEqual(self.builds, ["after"])

    def install_native_probe(self):
        shutil.copyfile(SCRIPT.parent / "build_native.py", self.remote / "build_native.py")
        engine = self.remote / "src/engine"
        self.write(engine / "CMakeLists.txt",
                   "cmake_minimum_required(VERSION 3.22)\nproject(probe C)\n"
                   "add_executable(probe main.c)\n"
                   "set_target_properties(probe PROPERTIES OUTPUT_NAME _vcpi_native_probe.so)\n"
                   'file(GENERATE OUTPUT "native-$<CONFIG>.txt" CONTENT "$<TARGET_FILE:probe>")\n')
        self.write(engine / "main.c", '#include <stdio.h>\nint main(void) { puts("base"); }\n')
        self.base = self.commit("native base")
        self.install_checkout()
        self.real_build = True
        self.run_command(self.root / ".venv/bin/python", "build_native.py", cwd=self.root)

    @unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"), "requires CMake and C")
    def test_build_after_failed_update_does_not_link_rejected_objects(self):
        self.install_native_probe()
        self.write(self.remote / "src/engine/main.c", '#include <stdio.h>\nint main(void) { puts("broken"); }\n')
        broken = self.commit("broken")
        self.git(self.remote, "checkout", "--detach", self.base)
        next_release = self.commit("python only")
        self.fail_build = "broken"

        with self.assertRaisesRegex(RuntimeError, "native build failed"):
            self.install.update(self.remote.as_uri(), broken)
        self.assert_revision(self.base)
        self.install.update(self.remote.as_uri(), next_release)
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "base")

    @unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"), "requires CMake and C")
    def test_skewed_image_and_rollback_do_not_shadow_new_sources(self):
        self.install_native_probe()
        build = self.script["native_build_dir"](self.root)
        obj, = build.rglob("main.c.o")
        dependency = build / "_deps/vendor-src/prebuilt.a"
        self.write(dependency, "dependency")
        future = time.time() + 3600
        cached = Path((build / "native-Release.txt").read_text())
        for artifact in (obj, self.binary, cached, dependency):
            os.utime(artifact, (future, future))
        main = self.remote / "src/engine/main.c"
        main.write_text('#include <stdio.h>\nint main(void) { puts("updated"); }\n')
        target = self.commit("updated")
        self.install.update(self.remote.as_uri(), target)
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "updated")
        os.utime(obj, (future, future))
        os.utime(cached, (future, future))
        self.install.rollback()
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "base")
        self.assertLess(self.binary.stat().st_mtime, future)
        self.assertFalse(obj.exists())
        self.assertFalse(cached.exists())
        self.assertEqual(dependency.read_text(), "dependency")
        self.run_command(self.root / ".venv/bin/python", "build_native.py", cwd=self.root)
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "base")

    @unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"), "requires CMake and C")
    def test_cmake_reuses_objects_and_builds_correctly_after_binary_restore(self):
        self.install_native_probe()
        engine = self.remote / "src/engine"
        obj, = (self.root / "build").rglob("main.c.o")
        compiled_at = obj.stat().st_mtime_ns
        python_only = self.commit("python only")
        self.write(engine / "main.c", '#include <stdio.h>\nint main(void) { puts("changed"); }\n')
        changed = self.commit("native changed")
        self.git(self.remote, "checkout", "--detach", python_only)
        after_restore = self.commit("new after restore")

        self.install.update(self.remote.as_uri(), python_only)
        self.assertEqual(obj.stat().st_mtime_ns, compiled_at)
        self.install.update(self.remote.as_uri(), changed)
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "changed")
        self.install.rollback()
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "base")
        self.install.update(self.remote.as_uri(), after_restore)
        self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), "base")
        self.assertEqual(self.builds, ["native base", "python only", "native changed", "new after restore"])

    @unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"), "requires CMake and C")
    def test_pins_refresh_on_update_and_survive_disconnected_rollback(self):
        dependency = self.home / "dependency"
        dependency.mkdir()
        self.git(dependency, "init", "-q")
        self.git(dependency, "config", "user.name", "Test")
        self.git(dependency, "config", "user.email", "test@example.test")
        engine = self.remote / "src/engine"
        shutil.copyfile(SCRIPT.parent / "build_native.py", self.remote / "build_native.py")
        self.write(engine / "main.c", '#include <stdio.h>\n#include "value.h"\n'
                                      'int main(void) { puts(VALUE); }\n')

        def revision(value, *, legacy=False):
            self.write(dependency / "value.h", f'#define VALUE "{value}"\n')
            self.git(dependency, "add", "value.h")
            self.git(dependency, "commit", "-qm", value)
            pin = self.git(dependency, "rev-parse", "HEAD")
            # Unlike a local commit SHA, a tracking branch ordinarily contacts
            # its remote on reconfigure. The offline checks hide that remote.
            self.git(dependency, "branch", "pin-" + pin)
            self.write(engine / "CMakeLists.txt",
                       "cmake_minimum_required(VERSION 3.22)\nproject(probe C)\ninclude(FetchContent)\n"
                       f'FetchContent_Declare(dep GIT_REPOSITORY "{dependency.as_uri()}" GIT_TAG pin-{pin})\n'
                       "FetchContent_MakeAvailable(dep)\nadd_executable(probe main.c)\n"
                       'target_include_directories(probe PRIVATE "${dep_SOURCE_DIR}")\n'
                       "set_target_properties(probe PROPERTIES OUTPUT_NAME _vcpi_native_probe.so)\n"
                       + ('set_target_properties(probe PROPERTIES RUNTIME_OUTPUT_DIRECTORY '
                          '"${CMAKE_CURRENT_SOURCE_DIR}/../vcpi")\n' if legacy else
                          'file(GENERATE OUTPUT "native-$<CONFIG>.txt" CONTENT "$<TARGET_FILE:probe>")\n'))
            return self.commit(value)

        self.base = revision("one")
        self.install_checkout()
        self.real_build = True
        self.run_command(self.root / ".venv/bin/python", "build_native.py", cwd=self.root)
        build = self.script["native_build_dir"](self.root)
        self.run_command("cmake", "-S", self.root / "src/engine", "-B", build,
                         "-DFETCHCONTENT_FULLY_DISCONNECTED=ON", cwd=self.root)
        two = revision("two")
        # A previous-generation target has no native_build_directory helper
        # and uses the ABI directory directly, including on offline launches.
        self.write(self.remote / "build_native.py", """\
from pathlib import Path
import platform, subprocess, sys
if __name__ == "__main__":
    build = Path("build/engine") / f"{sys.platform}-{platform.machine()}-{sys.implementation.cache_tag}"
    subprocess.run(["cmake", "-S", "src/engine", "-B", build], check=True)
    subprocess.run(["cmake", "--build", build], check=True)
""")
        three = revision("three", legacy=True)
        self.install.update(self.remote.as_uri(), two)

        def assert_program(value):
            self.assertEqual(subprocess.check_output([self.binary], text=True).strip(), value)

        def offline_build(value):
            self.binary.unlink()
            self.run_command(self.root / ".venv/bin/python", "build_native.py", cwd=self.root)
            assert_program(value)

        assert_program("two")
        hidden = dependency.rename(self.home / "unavailable")
        offline_build("two")
        self.install.rollback()
        offline_build("one")
        hidden.rename(dependency)
        self.install.update(self.remote.as_uri(), three)
        assert_program("three")
        dependency.rename(hidden)
        offline_build("three")


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.script = runpy.run_path(str(SCRIPT))["main"].__globals__

    def test_recovery_upgrades_unbounded_shutdown_even_when_start_is_guarded(self):
        active = {
            "ExecCondition": self.script["SERVICE_GUARD"], "KillMode": "process",
            "TimeoutStopUSec": "infinity", "SendSIGKILL": "no",
            "ExecStart": "{ path=/home/pi/vcpi/.venv/bin/python ; argv[]=/home/pi/vcpi/.venv/bin/python "
                         "-m vcpi serve --socket /run/vcpi/vcpi.sock ; ignore_errors=no ; }",
        }
        installed = {}

        def show(*args, **kwargs):
            return "".join(f"{key}={value}\n" for key, value in active.items())

        def run(*args):
            if args[:2] == ("sudo", "install"):
                for setting in Path(args[-2]).read_text().splitlines():
                    if "=" in setting:
                        key, value = setting.split("=", 1)
                        installed[key.replace("TimeoutStopSec", "TimeoutStopUSec")] = value
            elif args == ("sudo", "systemctl", "daemon-reload"):
                active.update(installed)

        with patch.object(subprocess, "check_output", show), patch.dict(self.script, run=run):
            self.script["ensure_service_guard"](recovering=True)
        self.assertEqual(active["KillMode"], "mixed")
        self.assertEqual(active["SendSIGKILL"], "yes")
        self.assertGreater(int(active["TimeoutStopUSec"].removesuffix("s")), 0)
        self.assertEqual(active["ExecCondition"], self.script["SERVICE_GUARD"])
        unit = configparser.ConfigParser(strict=False)
        unit.read(SCRIPT.parent / "rpi-build/services/payload.service")
        self.assertEqual(active["ExecStart"], unit["Service"]["ExecStart"])

    def test_isolated_stock_command_is_upgraded_but_not_custom_arguments(self):
        unit = configparser.ConfigParser(strict=False)
        unit.read(SCRIPT.parent / "rpi-build/services/payload.service")
        stock = "/home/pi/vcpi/.venv/bin/python -I -m vcpi serve --socket /run/vcpi/vcpi.sock"
        for extra in ("", " --no-restore"):
            with self.subTest(extra=extra):
                command = stock + extra

                def show(*args, **kwargs):
                    return (f"ExecCondition={self.script['SERVICE_GUARD']}\nKillMode=mixed\n"
                            "SendSIGKILL=yes\nTimeoutStopUSec=30s\n"
                            f"ExecStart={{ path=/home/pi/vcpi/.venv/bin/python ; argv[]={command} ; }}\n")

                def run(*args):
                    nonlocal command
                    if args[:2] == ("sudo", "install"):
                        override = configparser.ConfigParser(strict=False)
                        override.read(args[-2])
                        command = override["Service"]["ExecStart"]

                with patch.object(subprocess, "check_output", show), patch.dict(self.script, run=run):
                    self.script["ensure_service_guard"]()
                self.assertEqual(command, stock + extra if extra else unit["Service"]["ExecStart"])

    def test_stop_policy_override_must_take_effect_before_recovery(self):
        settings = f"ExecCondition={self.script['SERVICE_GUARD']}\nKillMode=mixed\nSendSIGKILL=yes\n"
        with (patch.object(subprocess, "check_output", return_value=settings + "TimeoutStopUSec=infinity\n"),
              patch.dict(self.script, run=lambda *args: None)):
            with self.assertRaisesRegex(RuntimeError, "bounded shutdown"):
                self.script["ensure_service_guard"](recovering=True)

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

    def test_slow_session_gets_multiple_short_probes_until_startup_deadline(self):
        class Clock:
            now = 0.0

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        clock = Clock()

        def delayed_status(probe_deadline):
            self.assertLessEqual(probe_deadline - clock.now, self.script["PROBE_TIMEOUT"])
            clock.now = probe_deadline
            return clock.now >= 120  # Slow but healthy plugin/session restore.

        with patch.dict(self.script, time=clock, probe_status=delayed_status):
            with self.assertRaisesRegex(RuntimeError, "within 45s"):
                self.script["wait_for_status"](45)
            self.assertEqual(clock.now, 45)
            clock.now = 0
            self.script["wait_for_status"](self.script["Deployment"](self.home).startup_timeout)

    def test_startup_timeout_rejects_out_of_range_values(self):
        for value in ("0", "3601"):
            result = subprocess.run((sys.executable, SCRIPT, "--startup-timeout", value, "release"),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("--startup-timeout must be between", result.stderr)


if __name__ == "__main__":
    unittest.main()
