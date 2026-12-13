"""A copied checkout must build without reusing absolute-path CMake state."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from build_native import native_build_directory


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("cmake") and shutil.which("cc"),
                     "requires CMake and a C compiler")
class RelocatedBuildTests(unittest.TestCase):
    def build(self, checkout):
        result = subprocess.run(
            [sys.executable, str(checkout / "build_native.py")], cwd=checkout,
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        executable = native_build_directory(checkout) / "cache_probe"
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
            )
            main = source / "main.c"
            main.write_text('#include <stdio.h>\nint main(void) { puts("old"); }\n')
            self.assertEqual(self.build(checkout), "old")
            obj, = build.rglob("main.c.o")
            future = time.time() + 3600
            os.utime(obj, (future, future))
            main.write_text('#include <stdio.h>\n#include "value.h"\nint main(void) { puts(VALUE); }\n')
            self.assertEqual(self.build(checkout), "cached")


    @unittest.skipUnless(shutil.which("ninja"), "requires Ninja Multi-Config")
    def test_multi_config_build_produces_release_artifact(self):
        with tempfile.TemporaryDirectory(prefix="vcpi-build-config-") as directory:
            checkout = Path(directory)
            source = checkout / "src" / "engine"
            source.mkdir(parents=True)
            shutil.copy2(ROOT / "build_native.py", checkout / "build_native.py")
            (source / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\n"
                "project(config_probe NONE)\n"
                'add_custom_target(config_probe ALL COMMAND "${CMAKE_COMMAND}" '
                '-E touch "${CMAKE_BINARY_DIR}/built-$<CONFIG>")\n'
            )
            result = subprocess.run(
                [sys.executable, str(checkout / "build_native.py")], cwd=checkout,
                env={**os.environ, "CMAKE_GENERATOR": "Ninja Multi-Config"},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((native_build_directory(checkout) / "built-Release").is_file())
            self.assertFalse((native_build_directory(checkout) / "built-Debug").exists())


if __name__ == "__main__":
    unittest.main()
