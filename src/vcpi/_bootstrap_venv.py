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
def _lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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


def main():
    root = Path(__file__).resolve().parents[2]
    action = sys.argv.pop(1)
    if action == "check":
        return int(not _matches_checkout(root))
    if action == "run":
        # Another checkout can replace the editable install after preparation,
        # especially during the native build. Spawned audio owners inherit this
        # search path and resolve vcpi._vcpi_native in the same package.
        sys.path.insert(0, str(root / "src"))
        if not _matches_checkout(root):
            sys.exit(f"Cannot launch vcpi from {root / 'src'}")
        runpy.run_module("vcpi", run_name="__main__", alter_sys=True)
        return 0
    if action not in ("prepare", "build"):
        sys.exit(f"Unknown launcher action: {action}")

    venv = Path(sys.argv[1]).resolve()
    # Different venvs can still publish to the same checkout. Take the
    # checkout lock first, as vcpiadm does, but let clients use the venv
    # while the incremental native build is running.
    native = _lock(root / "build/.vcpi-native.lock") if action == "build" else nullcontext()
    try:
        with native as build_fd:
            with _lock(venv / ".vcpi-bootstrap.lock") as bootstrap_fd:
                # The updater may have died after publishing new package
                # inputs but before saving the old environment. Its locks
                # are gone; only the journal survives until recovery.
                home = Path.home()
                live = home / "vcpi"
                if ((home / ".vcpi-updates/pending").exists()
                        and (live.resolve() == root or (live / ".venv").resolve() == venv)):
                    sys.exit("Interrupted vcpi update; run vcpiadm --rollback before launching")
                _prepare(root, venv, bootstrap_fd)
            if build_fd is not None:
                _build(root, venv, build_fd)
    except subprocess.CalledProcessError as error:
        return error.returncode if error.returncode > 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
