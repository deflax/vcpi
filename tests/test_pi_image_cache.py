"""Exercise Pi image preparation without mounting or executing an image."""

import configparser
import hashlib
import lzma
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
            ("bash", "-c", 'source "$1"; cache_archive "$2" "$3" "$4" "$5" "$6" "Raspberry Pi OS" img.xz', "bash",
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

    def test_cardinal_overrides_require_an_independent_digest(self):
        for version, url, digest in (
            ("other", "", ""), ("26.02", self.archive.as_uri(), ""),
            ("other", self.archive.as_uri(), "x" * 64), ("26.02", "", "0" * 64),
        ):
            with self.subTest(version=version, url=url, digest=digest):
                result = subprocess.run(
                    ("bash", "-c", 'source "$1"; CARDINAL_VERSION=$2; CARDINAL_URL=$3; '
                     'CARDINAL_SHA256=$4; select_cardinal', "bash", BUILDER, version, url, digest),
                    capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CARDINAL_SHA256", result.stderr)

    def test_cardinal_cache_verifies_download_and_cached_copy_before_provisioning(self):
        script = '''\
set -euo pipefail
source "$1"
CACHE_DIR="$2/cache"
MOUNT_DIR=$2
REFRESH_CACHE=$3
CARDINAL_URL=$4
CARDINAL_SHA256=$5
select_cardinal
stage_cardinal
'''
        (self.root / "root").mkdir()
        work = self.root / "root/Cardinal.tar.gz"

        def stage(expected, refresh=False):
            subprocess.run(
                ("bash", "-c", script, "bash", BUILDER, self.root, str(int(refresh)),
                 self.archive.as_uri(), hashlib.sha256(expected).hexdigest()),
                check=True, capture_output=True, text=True,
            )
            return work.read_bytes()

        self.archive.write_bytes(b"first")
        self.assertEqual(stage(b"first"), b"first")
        self.archive.write_bytes(b"second")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            stage(b"first", refresh=True)
        self.assertIn("Cardinal archive SHA-256 mismatch", error.exception.stderr)
        self.assertEqual(stage(b"first"), b"first")
        self.assertEqual(stage(b"second"), b"second")
        for cached in (self.root / "cache").rglob("*.tar.gz"):
            cached.write_bytes(b"tampered")
        with self.assertRaises(subprocess.CalledProcessError) as error:
            stage(b"second")
        self.assertIn("Cardinal archive SHA-256 mismatch", error.exception.stderr)

    @unittest.skipUnless(shutil.which("xz"), "requires xz")
    def test_overlapping_builds_publish_only_their_own_images_and_clean_up(self):
        output = self.root / "output dir"
        output.mkdir()
        other = self.root / "other.img.xz"
        self.archive.write_bytes(lzma.compress(b"first"))
        other.write_bytes(lzma.compress(b"second"))
        first = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        second = hashlib.sha256(other.read_bytes()).hexdigest()
        # Nest a second build and a failed refresh while the first backing
        # file is live. No mounts, root permissions or scheduling assumptions.
        script = '''\
set -euo pipefail
source "$1"
CACHE_DIR="$2/cache"
REFRESH_CACHE=1
OUTPUT_IMAGE="$3/first.img"
IMAGE_URL=$4
IMAGE_SHA256=$5
trap discard_image EXIT
stage_image
(
  trap discard_image EXIT
  OUTPUT_IMAGE="$3/second.img"
  IMAGE_URL=$6
  IMAGE_SHA256=$7
  stage_image
  publish_image
)
if (
  trap discard_image EXIT
  OUTPUT_IMAGE="$3/second.img"
  IMAGE_URL=$6
  stage_image
); then exit 1; fi
publish_image
'''
        subprocess.run(
            ("bash", "-c", script, "bash", BUILDER, self.root, output,
             self.archive.as_uri(), first, other.as_uri(), second),
            check=True, capture_output=True, text=True,
        )
        self.assertEqual((output / "first.img").read_bytes(), b"first")
        self.assertEqual((output / "second.img").read_bytes(), b"second")
        self.assertEqual({path.name for path in output.iterdir()}, {"first.img", "second.img"})


@unittest.skipUnless(shutil.which("bash"), "requires bash")
class PiWifiTests(unittest.TestCase):
    def test_country_ignores_comments_network_fields_and_credentials(self):
        network = (
            '# country=US\nnetwork={\n  ssid="country=FR"\n'
            '  psk="country=secret"\n  country=IT\n}\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "wpa_supplicant.conf"
            for directive, expected in (
                ("country=GB\n", "GB"), ("  country = bg  # country=DE", "BG"),
                ("", None), ("country=G", None), ("country=ABC", None),
                ("country=1A", None), ("country=UK tail", None),
                ("country=GB\ncountry=GB", None), ("country=GB\ncountry=", None),
            ):
                with self.subTest(directive=directive):
                    config.write_text(network + directive)
                    result = subprocess.run(
                        ("bash", "-c", 'set -eu; source "$1"; wifi_country "$2"', "bash", BUILDER, config),
                        capture_output=True, text=True,
                    )
                    if expected:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, expected + "\n")
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                    self.assertNotIn("secret", result.stderr)

    def test_keyfile_preserves_literal_wifi_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "wpa_supplicant.conf"
            config.write_text(
                'country=BG\nnetwork={\n  ssid = "  Mix\\new\\;β "\n'
                '  psk=" \tvoice\\tone #&%\\\\ "\n}\n'
            )
            result = subprocess.run(
                ("bash", "-c", 'source "$1"; wifi_profile "$2"', "bash", BUILDER, config),
                check=True, capture_output=True, text=True,
            )
            profile = configparser.ConfigParser(interpolation=None)
            profile.read_string(result.stdout)
            self.assertEqual(profile["connection"]["id"], r"\s\sMix\\new\\;β\s")
            self.assertEqual(profile["wifi"]["ssid"], r"\s\sMix\\new\\\\;β\s")
            self.assertEqual(profile["wifi-security"]["psk"], r"\s\tvoice\\tone\s#&%\\\\\s")

    def test_quoted_comments_are_not_part_of_wifi_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "wpa_supplicant.conf"
            config.write_text(
                'network={\n  ssid="Studio #1" # formerly "Office"\n'
                '  psk = "voice=#bass\\"# old "password" and "notes"\n}\n'
            )
            result = subprocess.run(
                ("bash", "-c", 'set -eu; source "$1"; wifi_profile "$2"', "bash", BUILDER, config),
                check=True, capture_output=True, text=True,
            )
            profile = configparser.ConfigParser(interpolation=None)
            profile.read_string(result.stdout)
            self.assertEqual(profile["connection"]["id"], r"Studio\s#1")
            self.assertEqual(profile["wifi"]["ssid"], r"Studio\s#1")
            self.assertEqual(profile["wifi-security"]["psk"], r"voice=#bass\\")

    def test_invalid_or_duplicate_credentials_never_publish_a_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "wpa_supplicant.conf"
            for entry in ('ssid="" # "empty"', 'ssid="Studio" extra', 'ssid=Studio',
                          'ssid="Studio"\nssid="Other"', 'ssid="Studio"\npsk=""', ''):
                with self.subTest(entry=entry):
                    config.write_text(f'network={{\n  psk="secret password"\n  {entry}\n}}\n')
                    result = subprocess.run(
                        ("bash", "-c", 'set -eu; source "$1"; wifi_profile "$2"', "bash", BUILDER, config),
                        capture_output=True, text=True,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("secret", result.stderr)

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
