"""Prepare a shared virtual environment and run vcpi from this checkout."""

from contextlib import contextmanager, nullcontext
import ctypes
import fcntl
import importlib.util
import os
import runpy
import shutil
import subprocess
import sys
import time
from pathlib import Path


_INPUTS = ("requirements.txt", "pyproject.toml")


def _matches_checkout(root: Path) -> bool:
    spec = importlib.util.find_spec("vcpi")
    expected = root / "src" / "vcpi" / "__init__.py"
    return spec is not None and spec.origin is not None and Path(spec.origin).resolve() == expected


def _prepare(root: Path, venv: Path, lock_fd: int):
    def install(command):
        # A terminated launcher must not let another writer overtake pip.
        subprocess.run(command, check=True, pass_fds=(lock_fd,))

    python = venv / "bin" / "python"
    isolated = [python, "-I"]
    check_checkout = [*isolated, __file__, "check"]
    stamps = [(root / name, venv / f".vcpi-{name}") for name in _INPUTS]
    needs_venv = not os.access(python, os.X_OK) or not (venv / "pyvenv.cfg").is_file()
    if (not needs_venv
            and all(stamp.is_file() and source.read_bytes() == stamp.read_bytes() for source, stamp in stamps)
            and subprocess.run(check_checkout).returncode == 0):
        return

    pip_install = [*isolated, "-m", "pip", "install"]
    if needs_venv:
        install([sys.executable, "-I", "-m", "venv", venv])
        install([*pip_install, "--upgrade", "pip"])
    elif subprocess.run([*isolated, "-c", "import pip"], capture_output=True).returncode:
        # An interrupted first launcher may have created Python but not pip.
        install([*isolated, "-m", "ensurepip", "--upgrade"])
        install([*pip_install, "--upgrade", "pip"])

    for _, stamp in stamps:
        stamp.unlink(missing_ok=True)
    install([*pip_install, "-e", root])
    if subprocess.run(check_checkout).returncode:
        sys.exit(f"After installation, {python} still cannot find vcpi in {root / 'src'}")
    for source, stamp in stamps:
        shutil.copyfile(source, stamp)


@contextmanager
def _lock(path: Path, mode=fcntl.LOCK_EX):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, mode)
        yield lock.fileno()


def _build(root: Path, venv: Path, lock_fd: int):
    # A killed build_native.py can leave CMake or a compiler writing after
    # closing all inherited descriptors. Keep our lock until they finish.
    if sys.platform == "linux":
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        PR_SET_CHILD_SUBREAPER = 36
        if prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "Cannot supervise native build")

    command = [venv / "bin/python", "-I", root / "build_native.py"]
    env = {**os.environ, "VCPI_NATIVE_LOCK_FD": str(lock_fd)}
    with subprocess.Popen(command, pass_fds=(lock_fd,), env=env, start_new_session=True) as build:
        code = build.wait()
        if sys.platform == "linux":
            while True:
                try:
                    _, status = os.wait()
                except ChildProcessError:
                    break
                code = code or os.waitstatus_to_exitcode(status)
            # The supervisor now execs the daemon; don't make it responsible
            # for reaping unrelated descendants of plugins or audio owners.
            if prctl(PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0) != 0:
                raise OSError(ctypes.get_errno(), "Cannot end native build supervision")
        else:
            # macOS has no subreaper. Wait for the isolated build group,
            # including any compilers reparented to launchd.
            while True:
                try:
                    os.killpg(build.pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
    if code:
        raise subprocess.CalledProcessError(code, command)


def _deployment_lock(root: Path, venv: Path):
    home = Path.home()
    live = home / "vcpi"
    if live.resolve() != root and (live / ".venv").resolve() != venv:
        return nullcontext()
    store = home / ".vcpi-updates"
    store.mkdir(mode=0o700, exist_ok=True)
    return _lock(store / "lock", fcntl.LOCK_SH)


def _check_pending():
    if (Path.home() / ".vcpi-updates/pending").exists():
        sys.exit("Interrupted vcpi update; run vcpiadm --rollback before launching")


def main():
    root = Path(__file__).resolve().parents[2]
    action = sys.argv.pop(1)
    if action == "check":
        return int(not _matches_checkout(root))
    if action == "run":
        descriptor = sys.argv.pop(2)
        lease = nullcontext()
        if descriptor != "-":
            fd = int(descriptor)
            os.set_inheritable(fd, False)
            lease = os.fdopen(fd, "a")
            _check_pending()
        # Another checkout can replace the editable install after preparation,
        # especially during the native build. Spawned audio owners inherit this
        # search path and resolve vcpi._vcpi_native in the same package.
        sys.path.insert(0, str(root / "src"))
        if not _matches_checkout(root):
            sys.exit(f"Cannot launch vcpi from {root / 'src'}")
        # The CLI releases the lease after importing its client. A manual
        # server must exclude deployment until it gives up the server lock.
        with lease as lock:
            runpy.run_module("vcpi", run_name="__main__", alter_sys=True,
                             init_globals={"_vcpi_deployment_lock": lock})
        return 0
    if action not in ("cli", "serve"):
        sys.exit(f"Unknown launcher action: {action}")

    venv = Path(sys.argv.pop(1)).resolve()
    # Different venvs can still publish to the same checkout. Take the
    # checkout lock first, as vcpiadm does, but let clients use the venv
    # while the incremental native build is running.
    native = _lock(root / "build/.vcpi-native.lock") if action == "serve" else nullcontext()
    try:
        # Match vcpiadm's order: deployment, checkout, venv. Keep just the
        # shared deployment lease across exec, before Python reads any .pth
        # files. The updater's own systemd start never takes this lease.
        with _deployment_lock(root, venv) as lease_fd:
            if lease_fd is not None:
                _check_pending()
            with native as build_fd:
                with _lock(venv / ".vcpi-bootstrap.lock") as bootstrap_fd:
                    _prepare(root, venv, bootstrap_fd)
                if build_fd is not None:
                    _build(root, venv, build_fd)
            python = venv / "bin/python"
            descriptor = "-"
            if lease_fd is not None:
                os.set_inheritable(lease_fd, True)
                descriptor = str(lease_fd)
            os.execv(python, [python, "-I", __file__, "run", action, descriptor, *sys.argv[1:]])
    except subprocess.CalledProcessError as error:
        return error.returncode if error.returncode > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
