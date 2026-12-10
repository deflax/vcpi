"""Exercise the builder's download cache without mounting an image."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BUILDER = Path(__file__).resolve().parents[1] / "rpi-build/prepare-image.sh"


@unittest.skipUnless(all(shutil.which(tool) for tool in ("bash", "curl", "sha256sum")),
                     "requires image download tools")
class PiImageCacheTests(unittest.TestCase):
    def test_exact_url_is_reused_and_refresh_does_not_replace_other_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def cache(url, refresh=False):
                result = subprocess.run(
                    ("bash", "-c", 'source "$1"; cache_image "$2" "$3" "$4"', "bash",
                     BUILDER, root / "cache", url, str(int(refresh))),
                    check=True, capture_output=True, text=True,
                )
                return Path(result.stdout.strip()).read_bytes()

            archive = root / "base.img.xz"
            archive.write_bytes(b"first build")
            first = archive.as_uri() + "?build=one"
            second = archive.as_uri() + "?build=two"
            self.assertEqual(cache(first), b"first build")
            archive.write_bytes(b"second build")
            self.assertEqual(cache(second), b"second build")
            mirror = root / "mirror/base.img.xz"
            mirror.parent.mkdir()
            mirror.write_bytes(b"mirror build")
            self.assertEqual(cache(mirror.as_uri() + "?build=one"), b"mirror build")
            self.assertEqual(cache(first), b"first build")
            archive.write_bytes(b"refreshed")
            self.assertEqual(cache(first, refresh=True), b"refreshed")
            self.assertEqual(cache(second), b"second build")
            archive.unlink()
            with self.assertRaises(subprocess.CalledProcessError):
                cache(first, refresh=True)
            self.assertEqual(cache(first), b"refreshed")


if __name__ == "__main__":
    unittest.main()
