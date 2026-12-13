#!/usr/bin/env python3
"""Build the native audio extension for this interpreter and platform."""

from contextlib import contextmanager
import fcntl
import filecmp
from pathlib import Path
import hashlib
from importlib.machinery import EXTENSION_SUFFIXES
import os
import platform
import subprocess
import shlex
import shutil
import sys
import tempfile
import time


OUTPUT_FRAGMENT_BYTES = 4096


def _write_build_fragment(fragment):
    text = fragment.decode("utf-8", errors="replace")
    sys.stdout.write("[build] " + text + ("" if text.endswith("\n") else "\n"))
    sys.stdout.flush()


def run_build_step(command, *, pass_fds=()):
    """Run a build step, streaming prefixed output regardless of logging level."""
    pending = bytearray()
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, pass_fds=pass_fds
    ) as process:
        while chunk := process.stdout.read(OUTPUT_FRAGMENT_BYTES):
            pending.extend(chunk)
            while pending:
                newline = pending.find(b"\n", 0, OUTPUT_FRAGMENT_BYTES)
                if newline >= 0:
                    end = newline + 1
                elif len(pending) >= OUTPUT_FRAGMENT_BYTES:
                    end = OUTPUT_FRAGMENT_BYTES
                else:
                    break
                _write_build_fragment(pending[:end])
                del pending[:end]
        returncode = process.wait()
    if pending:
        _write_build_fragment(pending)
    if returncode:
        sys.stderr.write(
            f"[build] Command failed ({returncode}): {shlex.join(command)}\n"
        )
        sys.stderr.flush()
        raise subprocess.CalledProcessError(returncode, command)


def native_build_directory(root: Path) -> Path:
    """Keep absolute-path CMake caches private to one resolved checkout."""
    root = root.resolve()
    target = f"{sys.platform}-{platform.machine()}-{sys.implementation.cache_tag}"
    checkout = hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
    return root / "build" / "engine" / target / checkout


def _clock_skew(build):
    now = time.time_ns()
    for directory, dirs, files in os.walk(build):
        # FetchContent trees can dwarf the build itself. Never inspect the
        # fetched sources or the separate download/configuration projects.
        dirs[:] = [name for name in dirs if not name.endswith(("-src", "-subbuild"))]
        for name in files:
            if name.endswith((".o", ".a", ".so")) and (Path(directory) / name).stat().st_mtime_ns > now:
                return True
    return False


@contextmanager
def _checkout_lock(root):
    path = root / "build/.vcpi-native.lock"
    inherited = os.environ.pop("VCPI_NATIVE_LOCK_FD", None)
    if inherited is None:
        path.parent.mkdir(exist_ok=True)
        lock = path.open("a")
    else:
        lock = os.fdopen(int(inherited), "a")
    with lock:
        if not os.path.samefile(lock.fileno(), path):
            raise OSError("Native build lock belongs to a different checkout")
        # Never wait on an older updater which already holds the lock but
        # does not pass its descriptor to this script.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OSError("Checkout busy; retry after the current build or update, "
                          "or install the current vcpiadm") from None
        yield lock.fileno()


def _publish(root, build):
    artifact = Path((build / "native-Release.txt").read_text())
    directory = root / "src/vcpi"
    # CPython on macOS uses the same suffix for Intel and Apple Silicon.
    # Linux/Pi suffixes already include the CPU and are backed up in place.
    suffix = EXTENSION_SUFFIXES[0]
    machine = platform.machine()
    if artifact.name.endswith(suffix) and machine not in suffix:
        directory = directory / "_native" / machine
        directory.mkdir(parents=True, exist_ok=True)
    destination = directory / artifact.name
    if destination.exists() and filecmp.cmp(artifact, destination, shallow=False):
        return
    # Never overwrite the inode mapped by a running daemon.
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / artifact.name
        shutil.copy(artifact, staged)
        staged.replace(destination)


def main():
    root = Path(__file__).resolve().parent
    build = native_build_directory(root)
    try:
        with _checkout_lock(root) as lock_fd:
            # Clean only generator outputs, preserving offline dependencies.
            clean = ["--clean-first"] if _clock_skew(build) else []
            run_build_step([
                "cmake", "-S", str(root / "src" / "engine"), "-B", str(build),
                "-DCMAKE_BUILD_TYPE=Release", f"-DPython_EXECUTABLE={sys.executable}",
            ], pass_fds=(lock_fd,))
            # Large JUCE translation units can exhaust memory on small machines.
            jobs = os.environ.get("CMAKE_BUILD_PARALLEL_LEVEL", "2")
            run_build_step(["cmake", "--build", str(build), "--config", "Release",
                            *clean, "--parallel", jobs], pass_fds=(lock_fd,))
            _publish(root, build)
    except subprocess.CalledProcessError as error:
        return error.returncode if error.returncode > 0 else 1
    except OSError as error:
        print(f"[build] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
