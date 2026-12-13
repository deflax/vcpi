#!/bin/bash
# Build-time provisioning inside the mounted ARM64 image, never on first boot.
# prepare-image.sh supplies the checkout, DNS and a service-start policy.
set -euo pipefail

# Both are supplied only by prepare-image.sh inside the mounted target root.
# This is an accidental-host-execution guard, not a security boundary.
if [ "${VCPI_IMAGE_BUILD:-}" != 1 ] || [ ! -f /root/.vcpi-image-build ]; then
  echo "ERROR: internal image provisioner; run rpi-build/prepare-image.sh instead" >&2
  exit 1
fi
export DEBIAN_FRONTEND=noninteractive
export CMAKE_BUILD_PARALLEL_LEVEL="${CMAKE_BUILD_PARALLEL_LEVEL:-2}"

PROJECT_DIR=/home/pi/vcpi
CARDINAL_VERSION="${CARDINAL_VERSION:-26.01}"
CARDINAL_ARCHIVE="Cardinal-linux-aarch64-${CARDINAL_VERSION}.tar.gz"
CARDINAL_URL="${CARDINAL_URL:-https://github.com/DISTRHO/Cardinal/releases/download/${CARDINAL_VERSION}/${CARDINAL_ARCHIVE}}"
# The native .pd importer supports the 0.9.3 layout reported by this release.
PLUGDATA_VERSION="0.9.3-2"
PLUGDATA_ARCHIVE="plugdata-Debian-aarch64.tar.xz"
PLUGDATA_URL="${PLUGDATA_URL:-https://github.com/plugdata-team/plugdata/releases/download/v${PLUGDATA_VERSION}/${PLUGDATA_ARCHIVE}}"
PLUGDATA_SHA256="776d1c0c38e0bcc7f03bb222e6afc466432e9847f30e7cce92610f64570b627a"

if [ "$EUID" -ne 0 ] || [ "$(dpkg --print-architecture)" != arm64 ]; then
  echo "ERROR: target provisioning requires root inside an ARM64 Raspberry Pi OS image" >&2
  exit 1
fi
if [ ! -f "$PROJECT_DIR/pyproject.toml" ] || [ ! -f "$PROJECT_DIR/requirements.txt" ] || [ ! -f "$PROJECT_DIR/build_native.py" ]; then
  echo "ERROR: prepare-image.sh must copy the current checkout to $PROJECT_DIR" >&2
  exit 1
fi
if [ -z "${VCPI_USERCONF:-}" ] || [ "${VCPI_USERCONF%%:*}" != pi ] || [ "${VCPI_USERCONF#*:}" = "$VCPI_USERCONF" ] || [ -z "${VCPI_USERCONF#*:}" ]; then
  echo 'ERROR: VCPI_USERCONF must contain pi:<encrypted-password-hash>' >&2
  exit 1
fi

install_cardinal_vst3() {
  local tmp_dir archive_path extract_dir cardinal_dir binary dependencies
  tmp_dir="$(mktemp -d /var/tmp/cardinal.XXXXXX)"
  trap "rm -rf '$tmp_dir'" EXIT
  archive_path="$tmp_dir/$CARDINAL_ARCHIVE"
  extract_dir="$tmp_dir/extract"
  mkdir -p "$extract_dir"

  echo "Downloading Cardinal VST3: $CARDINAL_URL"
  curl -fL --retry 6 --retry-delay 2 --retry-all-errors "$CARDINAL_URL" -o "$archive_path"
  tar -xzf "$archive_path" -C "$extract_dir"
  cardinal_dir="$(find "$extract_dir" -type d -name Cardinal.vst3 -print -quit)"
  if [ -z "$cardinal_dir" ]; then
    echo "ERROR: full Cardinal.vst3 not found in $CARDINAL_ARCHIVE" >&2
    exit 1
  fi

  mkdir -p /usr/local/lib/vst3
  rm -rf /usr/local/lib/vst3/Cardinal.vst3
  # The official release includes the full module resources within the bundle.
  cp -aL "$cardinal_dir" /usr/local/lib/vst3/Cardinal.vst3
  chmod -R a+rX /usr/local/lib/vst3/Cardinal.vst3
  binary="$(find /usr/local/lib/vst3/Cardinal.vst3 -type f -path '*/aarch64-linux/*.so' -print -quit)"
  if [ -z "$binary" ]; then
    echo "ERROR: Cardinal bundle has no ARM64 VST3 binary" >&2
    exit 1
  fi
  dependencies="$(ldd "$binary")"
  if [[ "$dependencies" == *"not found"* ]]; then
    printf 'ERROR: Cardinal runtime libraries are missing:\n%s\n' "$dependencies" >&2
    exit 1
  fi
  rm -rf "$tmp_dir"
  trap - EXIT
}

install_plugdata_vst3() {
  local destination="${1:-/usr/local/lib/vst3}"
  local tmp_dir archive_path bundle binary dependencies
  tmp_dir="$(mktemp -d /var/tmp/plugdata.XXXXXX)"
  trap "rm -rf '$tmp_dir'" EXIT
  archive_path="$tmp_dir/$PLUGDATA_ARCHIVE"
  bundle="$tmp_dir/plugdata/VST3/plugdata.vst3"

  echo "Downloading plugdata VST3 $PLUGDATA_VERSION: $PLUGDATA_URL"
  curl -fL --retry 6 --retry-delay 2 --retry-all-errors "$PLUGDATA_URL" -o "$archive_path"
  printf '%s  %s\n' "$PLUGDATA_SHA256" "$archive_path" | sha256sum --check --strict
  # Install only the instrument bundle, not the standalone app or FX variant.
  tar -xJf "$archive_path" -C "$tmp_dir" plugdata/VST3/plugdata.vst3
  binary="$bundle/Contents/aarch64-linux/plugdata.so"
  if [ ! -f "$binary" ]; then
    echo "ERROR: plugdata bundle has no ARM64 VST3 binary" >&2
    exit 1
  fi
  if [[ "$(LC_ALL=C readelf -h "$binary")" != *"AArch64"* ]]; then
    echo "ERROR: plugdata VST3 binary is not AArch64" >&2
    exit 1
  fi
  dependencies="$(ldd "$binary")"
  if [[ "$dependencies" == *"not found"* ]]; then
    printf 'ERROR: plugdata runtime libraries are missing:\n%s\n' "$dependencies" >&2
    exit 1
  fi

  mkdir -p "$destination"
  rm -rf "$destination/plugdata.vst3"
  cp -aL "$bundle" "$destination/plugdata.vst3"
  chmod -R a+rX "$destination/plugdata.vst3"
  rm -rf "$tmp_dir"
  trap - EXIT
}

# Install only what provisioning/runtime need; do not upgrade the entire image.
# policy-rc.d installed by prepare-image.sh prevents package service starts here.
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates curl git openssh-server sudo xz-utils \
  build-essential binutils cmake pkg-config libatomic1 \
  python3-dev python3-pip python3-venv \
  libx11-dev libxext-dev libxinerama-dev libxrandr-dev libxcursor-dev \
  libfreetype6-dev libfontconfig1-dev \
  libjack-jackd2-dev libsndfile1-dev libavahi-client-dev libudev-dev \
  libasound2-dev libreadline-dev libportaudio2 portaudio19-dev jackd2 \
  libgl1 libegl1 libgles2 libglu1-mesa libsdl2-2.0-0 liblo7 libdbus-1-3

for group in audio plugdev dialout sudo; do
  groupadd --force "$group"
done
if ! id pi >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash pi
fi
# Raspberry Pi OS can ship an existing pi account with a disabled login shell.
usermod --shell /bin/bash -aG audio,plugdev,dialout,sudo pi
printf '%s\n' "$VCPI_USERCONF" | chpasswd --encrypted
unset VCPI_USERCONF

# Setting the password alone leaves Raspberry Pi OS's first-boot wizard enabled.
# Finish account setup now, including console/desktop and SSH wizard cleanup.
/usr/bin/cancel-rename pi

install -d -o pi -g pi /home/pi
printf '%s\n' '/usr/bin/jackd -P75 -p16 -dalsa -dhw:0 -p1024 -n3' > /home/pi/.jackdrc
chown pi:pi /home/pi/.jackdrc

# No ufw enable: chroot shares the build host's networking/netfilter namespace.
# Realtime scheduling is granted by the installed service's LimitRTPRIO setting.
install_cardinal_vst3
install_plugdata_vst3

cd "$PROJECT_DIR"
python3 -m venv "$PROJECT_DIR/.venv"
PYTHON="$PROJECT_DIR/.venv/bin/python"
"$PYTHON" -m pip install --no-cache-dir --upgrade pip
"$PYTHON" -m pip install --no-cache-dir -e "$PROJECT_DIR"
cp "$PROJECT_DIR/requirements.txt" "$PROJECT_DIR/.venv/.vcpi-requirements.txt"
cp "$PROJECT_DIR/pyproject.toml" "$PROJECT_DIR/.venv/.vcpi-pyproject.toml"
"$PYTHON" "$PROJECT_DIR/build_native.py"

# Startup consumes the exact sources fetched during image construction.
# vcpiadm explicitly enables fetching when preparing an online update.
"$PYTHON" - <<'PY'
from pathlib import Path
import subprocess
from build_native import native_build_directory

root = Path.cwd()
subprocess.run([
    "cmake", "-S", str(root / "src" / "engine"), "-B", str(native_build_directory(root)),
    "-DFETCHCONTENT_FULLY_DISCONNECTED=ON",
], check=True)
PY

chown -R pi:pi "$PROJECT_DIR"

# Keep both commands on PATH while the updater switches the checkout at /home/pi/vcpi.
install -d -m 0755 /usr/local/bin
install -m 0755 "$PROJECT_DIR/vcpiadm" /usr/local/bin/vcpiadm
install -m 0755 /dev/stdin /usr/local/bin/vcpi <<'EOF'
#!/bin/sh
exec /home/pi/vcpi/vcpi --socket /run/vcpi/vcpi.sock "$@"
EOF

# Run as the eventual service user, without needing a device, display or network.
# Exercise the installed native extension, MIDI, mmap handoff and engine mixer.
runuser -u pi -- env -u DISPLAY -u WAYLAND_DISPLAY "$PYTHON" - <<'PY'
from pathlib import Path
import grp
import json
import os
import struct
import tempfile
import wave

import aalink
import mido
import numpy as np
import prompt_toolkit
import rich
import rtmidi
from vcpi.audio.backend import require_native
from vcpi.audio.plugin_host import NativePlugin

if grp.getgrnam("dialout").gr_gid not in os.getgroups():
    raise RuntimeError("The pi service account lacks dialout access for the USB dashboard")

native = require_native()
with tempfile.TemporaryDirectory(prefix="vcpi-image-smoke-") as directory:
    root = Path(directory)
    sample_path = root / "sample.wav"
    with wave.open(str(sample_path), "wb") as sample:
        sample.setnchannels(1)
        sample.setsampwidth(2)
        sample.setframerate(44100)
        sample.writeframes(struct.pack("<h", 4096) * 4096)

    transport = native.Transport(str(root / "audio.mmap"), 64, True)
    # This constant WAV has no beat grid; test playback, not sync eligibility.
    catalog = json.dumps({
        "version": 1, "id": "image-smoke", "bank_path": "session:image-smoke",
        "tracks": [{"id": "audio", "path": str(sample_path), "title": "Audio"}],
        "play": True, "sync": False, "sync_filter": False,
    })
    plugin = native.Plugin(catalog, 44100, 64, "deck")
    engine = native.Engine(44100, 64)
    runner = None
    try:
        runner = native.TrackRunner(transport, plugin, 44100, 64)
        # Settle the deck's click-prevention ramp before checking mixer gain.
        for _ in range(15):
            runner.render_once()
        deck_audio = runner.render_once()
        # The sinc resampler need not reproduce the PCM level bit-for-bit.
        np.testing.assert_allclose(deck_audio, 0.125, rtol=0.02, atol=0)
        engine.attach(0, transport, 0.5, False, False)
        transport.send_midi(bytes(mido.Message("note_on", note=60, velocity=127).bytes()))
        # Fixed one-block pipeline: the first call requests, the next consumes.
        np.testing.assert_array_equal(engine.render_block(), np.zeros((64, 2), dtype=np.float32))
        runner.barrier()
        rendered = engine.render_block()
        np.testing.assert_array_equal(rendered, deck_audio * 0.5)
        if engine.stats()["render_errors"] or transport.stats()["failure"]:
            raise RuntimeError("Native image smoke reported a render failure")
        print("Target dependency imports and native offline deck rendering passed")
    finally:
        engine.shutdown()
        if runner is not None:
            runner.shutdown()
    del runner, engine, plugin, transport

# Use the installed bundle and repository patch, never the editor or a device.
with tempfile.TemporaryDirectory(prefix="vcpi-plugdata-image-smoke-") as directory:
    root = Path(directory)
    plugin = NativePlugin("/usr/local/lib/vst3/plugdata.vst3", 44100, 512, "instrument")
    plugin.load_preset(str(Path("patches/sine.pd").resolve()))
    transport = native.Transport(str(root / "audio.mmap"), 512, True)
    runner = native.TrackRunner(transport, plugin.native, 44100, 512)
    try:
        def render(blocks):
            audio = np.concatenate([runner.render_once() for _ in range(blocks)])
            if not np.isfinite(audio).all():
                raise RuntimeError("plugdata image smoke produced nonfinite audio")
            return audio

        if np.max(np.abs(render(8))) > 1e-6:
            raise RuntimeError("plugdata image smoke was not silent before MIDI")
        transport.send_midi(bytes(mido.Message("note_on", note=60, velocity=100).bytes()))
        audio = render(40)[4096:, 0]
        spectrum = np.abs(np.fft.rfft(audio * np.hanning(len(audio))))
        frequency = np.fft.rfftfreq(len(audio), 1 / 44100)[np.argmax(spectrum)]
        if np.max(np.abs(audio)) < 0.01 or abs(frequency - 261.6256) > 3:
            raise RuntimeError(f"plugdata image smoke failed MIDI tone check: {frequency} Hz")
        transport.send_midi(bytes(mido.Message("note_off", note=60).bytes()))
        if np.max(np.abs(render(16)[4096:])) > 1e-6:
            raise RuntimeError("plugdata image smoke did not release its MIDI note")
        print(f"Installed plugdata patch import and offline MIDI rendering passed ({frequency:.2f} Hz)")
    finally:
        runner.shutdown()
    del runner, plugin, transport
PY

apt-get clean
rm -rf /var/lib/apt/lists/* /root/.cache/pip /home/pi/.cache/pip

echo "Build-time target provisioning complete"
