#!/usr/bin/env python3
"""Build the native audio extension for this interpreter and platform."""

from pathlib import Path
import hashlib
import os
import platform
import subprocess
import shlex
import sys
import time


OUTPUT_FRAGMENT_BYTES = 4096


def _write_build_fragment(fragment):
    text = fragment.decode("utf-8", errors="replace")
    sys.stdout.write("[build] " + text + ("" if text.endswith("\n") else "\n"))
    sys.stdout.flush()


def run_build_step(command):
    """Run a build step, streaming prefixed output regardless of logging level."""
    pending = bytearray()
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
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


def _clock_skew(root, build):
    now = time.time_ns()
    if any(binary.stat().st_mtime_ns > now for binary in (root / "src/vcpi").glob("_vcpi_native*.so")):
        return True
    for directory, dirs, files in os.walk(build):
        # FetchContent trees can dwarf the build itself. Never inspect the
        # fetched sources or the separate download/configuration projects.
        dirs[:] = [name for name in dirs if not name.endswith(("-src", "-subbuild"))]
        for name in files:
            if name.endswith((".o", ".a")) and (Path(directory) / name).stat().st_mtime_ns > now:
                return True
    return False


def main():
    root = Path(__file__).resolve().parent
    build = native_build_directory(root)
    try:
        # Let the generator clean its own outputs, not the fetched sources
        # or CMake cache needed for an offline rebuild.
        clean = ["--clean-first"] if _clock_skew(root, build) else []
        run_build_step([
            "cmake", "-S", str(root / "src" / "engine"), "-B", str(build),
            "-DCMAKE_BUILD_TYPE=Release", f"-DPython_EXECUTABLE={sys.executable}",
        ])
        # Large JUCE translation units can exhaust memory on small machines.
        jobs = os.environ.get("CMAKE_BUILD_PARALLEL_LEVEL", "2")
        run_build_step(["cmake", "--build", str(build), "--config", "Release", *clean, "--parallel", jobs])
    except subprocess.CalledProcessError as error:
        return error.returncode if error.returncode > 0 else 1
    except OSError as error:
        print(f"[build] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
