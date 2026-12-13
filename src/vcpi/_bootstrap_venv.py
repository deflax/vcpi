"""Prepare the checkout's virtual environment before either launcher uses it."""

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path


_INPUTS = ("requirements.txt", "pyproject.toml")
_CHECKOUT_CHECK = """
import importlib.util
from pathlib import Path
import sys
spec = importlib.util.find_spec('vcpi')
expected = Path(sys.argv[1]) / 'src' / 'vcpi' / '__init__.py'
raise SystemExit(spec is None or spec.origin is None or Path(spec.origin).resolve() != expected)
"""


def _prepare(root: Path, venv: Path):
    python = venv / "bin" / "python"
    isolated = [python, "-I"]
    check_checkout = [*isolated, "-c", _CHECKOUT_CHECK, root]
    stamps = [(root / name, venv / f".vcpi-{name}") for name in _INPUTS]
    needs_venv = not os.access(python, os.X_OK) or not (venv / "pyvenv.cfg").is_file()
    if (not needs_venv
            and all(stamp.is_file() and source.read_bytes() == stamp.read_bytes() for source, stamp in stamps)
            and subprocess.run(check_checkout).returncode == 0):
        return

    pip_install = [*isolated, "-m", "pip", "install"]
    if needs_venv:
        subprocess.run([sys.executable, "-I", "-m", "venv", venv], check=True)
        subprocess.run([*pip_install, "--upgrade", "pip"], check=True)
    elif subprocess.run([*isolated, "-c", "import pip"], capture_output=True).returncode:
        # An interrupted first launcher may have created Python but not pip.
        subprocess.run([*isolated, "-m", "ensurepip", "--upgrade"], check=True)
        subprocess.run([*pip_install, "--upgrade", "pip"], check=True)

    for _, stamp in stamps:
        stamp.unlink(missing_ok=True)
    subprocess.run([*pip_install, "-e", root], check=True)
    if subprocess.run(check_checkout).returncode:
        sys.exit(f"After installation, {python} still cannot find vcpi in {root / 'src'}")
    for source, stamp in stamps:
        shutil.copyfile(source, stamp)


def main():
    root = Path(__file__).resolve().parents[2]
    venv = Path(sys.argv[1]).resolve()
    venv.mkdir(parents=True, exist_ok=True)
    # Keep one inode for both launchers, even across a failed preparation.
    with (venv / ".vcpi-bootstrap.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            _prepare(root, venv)
        except subprocess.CalledProcessError as error:
            return error.returncode if error.returncode > 0 else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
