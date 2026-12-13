"""Exercise Pi image preparation without mounting or executing an image."""

import configparser
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


BUILDER = Path(__file__).resolve().parents[1] / "rpi-build/prepare-image.sh"


@unittest.skipUnless(all(shutil.which(tool) for tool in ("bash", "curl", "sha256sum")),
                     "requires image download tools")
class PiImageCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "base.img.xz"

    def cache(self, url, expected, refresh=False):
        work = self.root / "work.img.xz"
        subprocess.run(
            ("bash", "-c", 'source "$1"; cache_image "$2" "$3" "$4" "$5" "$6"', "bash",
             BUILDER, self.root / "cache", url, str(int(refresh)),
             hashlib.sha256(expected).hexdigest(), work),
            check=True, capture_output=True, text=True,
        )
        return work.read_bytes()

    def test_exact_url_is_reused_and_refresh_does_not_replace_other_archives(self):
        archive = self.archive
        archive.write_bytes(b"first build")
        first = archive.as_uri() + "?build=one"
        second = archive.as_uri() + "?build=two"
        self.assertEqual(self.cache(first, b"first build"), b"first build")
        archive.write_bytes(b"second build")
        self.assertEqual(self.cache(second, b"second build"), b"second build")
        mirror = self.root / "mirror/base.img.xz"
        mirror.parent.mkdir()
        mirror.write_bytes(b"mirror build")
        self.assertEqual(self.cache(mirror.as_uri() + "?build=one", b"mirror build"), b"mirror build")
        self.assertEqual(self.cache(first, b"first build"), b"first build")
        archive.write_bytes(b"refreshed")
        self.assertEqual(self.cache(first, b"refreshed", refresh=True), b"refreshed")
        self.assertEqual(self.cache(second, b"second build"), b"second build")
        archive.unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            self.cache(first, b"refreshed", refresh=True)
        self.assertEqual(self.cache(first, b"refreshed"), b"refreshed")

    def test_missing_or_malformed_digest_is_rejected_before_build(self):
        for args in ((), ("",), ("0" * 63,), ("x" * 64,)):
            with self.subTest(args=args):
                result = subprocess.run(
                    ("bash", BUILDER, self.archive.as_uri(), *args),
                    capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("sha256", result.stderr.lower())

    def test_mismatching_download_is_not_cached_or_published_on_refresh(self):
        url = self.archive.as_uri()
        self.archive.write_bytes(b"wrong")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.cache(url, b"trusted")
        self.assertIn("SHA-256 mismatch", error.exception.stderr)
        self.archive.write_bytes(b"trusted")
        self.assertEqual(self.cache(url, b"trusted"), b"trusted")
        self.archive.write_bytes(b"wrong")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.cache(url, b"trusted", refresh=True)
        self.assertIn("SHA-256 mismatch", error.exception.stderr)
        self.archive.unlink()
        self.assertEqual(self.cache(url, b"trusted"), b"trusted")

    def test_tampered_cache_is_rejected_until_refreshed(self):
        url = self.archive.as_uri()
        self.archive.write_bytes(b"trusted")
        self.cache(url, b"trusted")
        cached, = (self.root / "cache").glob("*.img.xz")
        cached.write_bytes(b"tampered")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.cache(url, b"trusted")
        self.assertIn("SHA-256 mismatch", error.exception.stderr)
        self.assertEqual(self.cache(url, b"trusted", refresh=True), b"trusted")


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class PiWifiTests(unittest.TestCase):
    def test_hidden_network_requires_enabled_scan_ssid(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "wpa_supplicant.conf"
            for setting, hidden in (("scan_ssid=1", True), ("scan_ssid=0", False),
                                    ("# scan_ssid=1", False), ("", False)):
                with self.subTest(setting=setting):
                    config.write_text(
                        f'country=BG\nnetwork={{\n  {setting}\n  ssid="Studio"\n  psk="voice&bass"\n}}\n'
                    )
                    result = subprocess.run(
                        ("bash", "-c", 'source "$1"; wifi_profile "$2"', "bash", BUILDER, config),
                        check=True, capture_output=True, text=True,
                    )
                    profile = configparser.ConfigParser(interpolation=None)
                    profile.read_string(result.stdout)
                    self.assertEqual(profile["wifi"]["ssid"], "Studio")
                    self.assertEqual(profile["wifi"].getboolean("hidden", fallback=False), hidden)


if __name__ == "__main__":
    unittest.main()
