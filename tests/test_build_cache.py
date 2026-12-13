"""Build caches stay private to a checkout and publish the selected target."""

from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from build_native import _publish, native_build_directory


ROOT = Path(__file__).resolve().parents[1]
PROBE_OUTPUT = 'file(GENERATE OUTPUT "native-$<CONFIG>.txt" CONTENT "$<TARGET_FILE:cache_probe>")\n'


class WorkerImportTests(unittest.TestCase):
    def test_new_workers_still_resolve_their_build_after_another_cpu_publishes(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            package = checkout / "src/vcpi"
            package.mkdir(parents=True)
            shutil.copyfile(ROOT / "src/vcpi/__init__.py", package / "__init__.py")
            for machine in ("cpu_one", "cpu_two"):
                with patch("platform.machine", return_value=machine):
                    build = native_build_directory(checkout)
                    build.mkdir(parents=True)
                    artifact = build / ("_vcpi_native" + EXTENSION_SUFFIXES[0])
                    artifact.write_text(machine)
                    (build / "native-Release.txt").write_text(str(artifact))
                    _publish(checkout, build)

            # Use a fresh interpreter, not an already imported module or
            # mapped inode. Inspect the resolved file without loading code.
            probe = """\
from importlib.util import find_spec
from pathlib import Path
import platform, sys
platform.machine = lambda: sys.argv[1]
sys.path.insert(0, sys.argv[2])
print(Path(find_spec("vcpi._vcpi_native").origin).read_text())
"""
            for machine in ("cpu_one", "cpu_two"):
                result = subprocess.check_output(
                    [sys.executable, "-I", "-c", probe, machine, checkout / "src"], text=True,
                )
                self.assertEqual(result.strip(), machine)


@unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"),
                     "requires CMake and a C compiler")
class RelocatedBuildTests(unittest.TestCase):
    def build(self, checkout):
        (checkout / "src/vcpi").mkdir(exist_ok=True)
        result = subprocess.run(
            [sys.executable, str(checkout / "build_native.py")], cwd=checkout,
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        executable = checkout / "src/vcpi/cache_probe"
        return subprocess.check_output([str(executable)], text=True).strip()

    def test_copied_cache_is_preserved_and_relocated_source_is_compiled(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-build-cache-") as directory:
            original = Path(directory) / "original checkout"
            source = original / "src" / "engine"
            source.mkdir(parents=True)
            shutil.copy2(ROOT / "build_native.py", original / "build_native.py")
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\n"
                "project(cache_relocation C)\n"
                "add_executable(cache_probe main.c)\n"
                + PROBE_OUTPUT
            )
            (source / "main.c").write_text(
                '#include <stdio.h>\nint main(void) { puts("original"); return 0; }\n'
            )
            self.assertEqual(self.build(original), "original")
            original_build = native_build_directory(original)
            original_cache = (original_build / "CMakeCache.txt").read_bytes()

            relocated = Path(directory) / "relocated checkout"
            shutil.copytree(original, relocated)
            (relocated / "src" / "engine" / "main.c").write_text(
                '#include <stdio.h>\nint main(void) { puts("relocated"); return 0; }\n'
            )
            self.assertEqual(self.build(relocated), "relocated")
            copied_build = relocated / original_build.relative_to(original)
            self.assertEqual((copied_build / "CMakeCache.txt").read_bytes(), original_cache)
            self.assertEqual((original_build / "CMakeCache.txt").read_bytes(), original_cache)

    def test_future_object_forces_offline_rebuild_without_discarding_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            source = checkout / "src/engine"
            source.mkdir(parents=True)
            shutil.copyfile(ROOT / "build_native.py", checkout / "build_native.py")
            build = native_build_directory(checkout)
            dependency = build / "_deps/probe-src"
            dependency.mkdir(parents=True)
            (dependency / "value.h").write_text('#define VALUE "cached"\n')
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\nproject(probe C)\n"
                "add_executable(cache_probe main.c)\n"
                'target_include_directories(cache_probe PRIVATE "${CMAKE_BINARY_DIR}/_deps/probe-src")\n'
                + PROBE_OUTPUT
            )
            main = source / "main.c"
            main.write_text('#include <stdio.h>\nint main(void) { puts("old"); }\n')
            self.assertEqual(self.build(checkout), "old")
            obj, = build.rglob("main.c.o")
            future = time.time() + 3600
            os.utime(obj, (future, future))
            main.write_text('#include <stdio.h>\n#include "value.h"\nint main(void) { puts(VALUE); }\n')
            self.assertEqual(self.build(checkout), "cached")

    def test_up_to_date_cache_republishes_over_stale_artifact_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            source = checkout / "src/engine"
            source.mkdir(parents=True)
            shutil.copyfile(ROOT / "build_native.py", checkout / "build_native.py")
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\nproject(probe C)\n"
                "add_executable(cache_probe main.c)\n" + PROBE_OUTPUT
            )
            (source / "main.c").write_text('#include <stdio.h>\nint main(void) { puts("local"); }\n')
            self.assertEqual(self.build(checkout), "local")
            linked = Path((native_build_directory(checkout) / "native-Release.txt").read_text())
            linked_at = linked.stat().st_mtime_ns
            published = checkout / "src/vcpi/cache_probe"
            foreign = b"x" * linked.stat().st_size
            published.write_bytes(foreign)
            os.utime(published, ns=(linked_at, linked_at))
            with published.open("rb") as running_daemon:
                self.assertEqual(self.build(checkout), "local")
                self.assertEqual(running_daemon.read(), foreign)
            self.assertEqual(linked.stat().st_mtime_ns, linked_at)

    @unittest.skipUnless(shutil.which("ninja"), "requires Ninja Multi-Config")
    def test_multi_config_build_produces_release_artifact(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-build-config-") as directory:
            checkout = Path(directory)
            source = checkout / "src" / "engine"
            source.mkdir(parents=True)
            (checkout / "src/vcpi").mkdir()
            shutil.copy2(ROOT / "build_native.py", checkout / "build_native.py")
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\n"
                "project(config_probe NONE)\n"
                'add_custom_target(config_probe ALL COMMAND "${CMAKE_COMMAND}" '
                '-E touch "${CMAKE_BINARY_DIR}/built-$<CONFIG>")\n'
                'file(GENERATE OUTPUT "native-$<CONFIG>.txt" CONTENT "${CMAKE_BINARY_DIR}/built-$<CONFIG>")\n'
            )
            result = subprocess.run(
                [sys.executable, str(checkout / "build_native.py")], cwd=checkout,
                env={**os.environ, "CMAKE_GENERATOR": "Ninja Multi-Config"},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((checkout / "src/vcpi/built-Release").is_file())
            self.assertFalse((native_build_directory(checkout) / "built-Debug").exists())


if __name__ == "__main__":
    unittest.main()
