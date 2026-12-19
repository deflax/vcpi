# Raspberry Pi Image Build Tools

Builds a fully provisioned **64-bit Raspberry Pi OS (Bookworm or newer)** image
that auto-starts vcpi. Internet is required on the build machine, not on the Pi
at first boot or during normal use. SSH and Ableton Link use the local network.

## Files

- `prepare-image.sh` - image download, mount, provisioning, and packing
- `internal/provision-target.sh` - internal, non-executable target provisioner;
  called only by `prepare-image.sh` inside the mounted image
- [`vcpiadm`](../vcpiadm) (in the repository root) - updates an installed Pi and rolls back releases
- `services/wifi-unblock.service` - unblocks rfkill and enables Wi-Fi at startup
- `services/payload.service` - starts the buhl daemon on boot
- `services/journald-console.conf` - mirrors journal logs to root console (tty1)
- `userconf.txt.dist` - template for Raspberry Pi credentials
- `wpa_supplicant.conf.dist` - template Wi-Fi config

To build an image, run `prepare-image.sh`. The internal provisioner has no
executable bit and rejects explicit `bash` invocation unless the builder
supplies both its build flag and a marker inside the target root. This prevents
accidental host execution; it is not a security sandbox.


## Quick Build

Use a Linux build host with root access, loop devices, mount permission and enough
disk space for the source image, expanded working image and output image.
Containers without privileged mounts cannot build this image.

On a Debian/Ubuntu build host:

```bash
sudo apt-get install curl xz-utils util-linux fdisk e2fsprogs tar
# Additionally on x86_64 hosts:
sudo apt-get install qemu-user-static binfmt-support
sudo update-binfmts --enable qemu-aarch64
```

Native ARM64 hosts do not need QEMU. Cross-architecture builds execute the target
Python and compiler under QEMU; this is slower than building on ARM64. The builder
checks target execution before provisioning. Use an official ARM64 Raspberry Pi
OS `.img.xz` with a FAT first partition and ext4 root second partition.

The builder runs programs from the image as root. Use a trusted SHA-256 for
the **compressed** `.img.xz` archive.
For a different release, copy the dated image URL and the 64 hexadecimal digits
from its matching `.img.xz.sha256` file in the
[official Raspberry Pi OS Lite ARM64 archive](https://downloads.raspberrypi.com/raspios_lite_arm64/images/).
Do not take the digest from an untrusted mirror or compute it from the download
you want to verify.

From repository root:

```bash
cp rpi-build/wpa_supplicant.conf.dist rpi-build/wpa_supplicant.conf
# Set exactly one top-level two-letter country code (e.g. country=GB)
# and one network's quoted ssid and psk. Spaces, backslashes and # are
# literal inside the quotes. A # after the closing quote starts a comment.
# Keep scan_ssid=1 for a hidden network; remove that line or use scan_ssid=0
# for a broadcast network.
cp rpi-build/userconf.txt.dist rpi-build/userconf.txt

# Recommended: replace the template password before building
HASH=$(openssl passwd -6)
printf 'pi:%s\n' "$HASH" > rpi-build/userconf.txt

IMAGE_URL=https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2026-12-11/2026-12-11-raspios-trixie-arm64-lite.img.xz
IMAGE_SHA256=90ecad90745ae6eaaed5d3ae1641496ad076d77a9117a752ed98afbbd6ad92d4
sudo ./rpi-build/prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"
```

From inside this folder, with the same variables:

```bash
sudo ./prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"
```

Output image path:

```text
rpi-build/vcpi.img
```

Set `OUTPUT_IMAGE` to choose another destination. Each build stages its private
working files in the destination directory and replaces the output only after
the image is unmounted and detached. Use distinct output paths to keep the
results of parallel builds.

The local secrets/config files (`userconf.txt`, `wpa_supplicant.conf`) are kept
inside `rpi-build/` and are gitignored.

## Script Options

```bash
# Force re-download of the OS and Cardinal archives
sudo ./rpi-build/prepare-image.sh --refresh "$IMAGE_URL" "$IMAGE_SHA256"

# Custom cache directory
sudo IMAGE_CACHE_DIR=/var/cache/vcpi ./rpi-build/prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"

# Custom credentials or Wi-Fi file paths
sudo USERCONF_PATH=/secure/userconf.txt WPA_CONF_PATH=/secure/wpa_supplicant.conf \
  ./rpi-build/prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"

# Add filesystem space for provisioning/native compilation (default: 8 GiB)
sudo IMAGE_EXTRA_GIB=12 ./rpi-build/prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"

# A different Cardinal version or URL requires an independently trusted SHA-256
sudo CARDINAL_VERSION="$VERSION" CARDINAL_SHA256="$TRUSTED_CARDINAL_SHA256" \
  ./rpi-build/prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"

# Use a mirror of the exact pinned plugdata archive (checksum remains enforced)
sudo PLUGDATA_URL=https://mirror.example/plugdata-Debian-aarch64.tar.xz \
  ./rpi-build/prepare-image.sh "$IMAGE_URL" "$IMAGE_SHA256"
```

Each complete source URL has its own cached archive, including mirror paths
and query parameters. Every build checks the archive against the supplied
SHA-256 before decompression. If a cached copy fails verification, check the
digest and use `--refresh` to download it again. A failed download or checksum
mismatch leaves the previous cache entry intact.

## What Is Installed During Build

- OS packages and Python dependencies are installed inside the image.
- The current local application checkout, including uncommitted source changes,
  is copied to `/home/pi/vcpi`; no remote clone is used.
  The startup banner reports its base commit if the builder has Git metadata. The
  snapshot can include local changes that aren’t part of that commit.
- Host `.venv`, native extension, build cache, Git metadata and image credential
  files are not copied. Target-native binaries are rebuilt using the image's Python.
- A `pi` account is created using `userconf.txt`, with audio/plugdev/sudo access
  and `dialout` membership for the [USB dashboard](../docs/startup.md#usb-startup-screen).
  On older images, run `sudo usermod -aG dialout pi` and restart `payload.service`
  to grant the daemon serial access.
- Python venv is created at `/home/pi/vcpi/.venv`, including the launcher dependency
  stamp so `./vcpi` does not run pip on first use.
- The `vcpi` client command is installed in `/usr/local/bin` and uses the
  checkout's launcher and virtualenv.
- The standalone `vcpiadm` updater is installed in `/usr/local/bin` alongside
  `vcpi`, outside the application directory so it remains available if an update fails.
- Cardinal 26.02 ARM64 VST3 is installed at `/usr/local/lib/vst3/Cardinal.vst3`.
  The [official ARM64 archive](https://github.com/DISTRHO/Cardinal/releases/tag/26.02)
  is pinned to `b36b6d5b04e55bb808bc4b99ac3e08007b1dc48df7e75dbda25664ab974f7a98`.
  Supply `CARDINAL_SHA256` when changing `CARDINAL_VERSION` or setting `CARDINAL_URL`,
  including for mirrors. Cardinal downloads are cached by digest and URL.
- plugdata v0.9.3-2 Debian ARM64 instrument VST3 is installed at
  `/usr/local/lib/vst3/plugdata.vst3`, alongside Cardinal. Its architecture and
  runtime libraries are checked before installation. The archive's SHA-256 is
  pinned to `776d1c0c38e0bcc7f03bb222e6afc466432e9847f30e7cce92610f64570b627a`.
  `PLUGDATA_URL` may select a mirror, not a different release: the native patch
  importer supports the 0.9.3 state layout reported by v0.9.3-2.
- The native C++ extension is built, then deck/MIDI/mixer and installed-plugdata
  smoke checks run as `pi` without a display or audio device. The deck check
  disables beat-grid filtering for its constant WAV to verify playback and mixer
  gain. The plugdata check imports `patches/sine.pd`, verifies a MIDI-selected
  tone, and checks silence after note-off. Native build dependencies are retained
  in the checkout-specific cache for offline incremental builds. Provisioning and
  `./vcpid` use the same build-directory calculation at `/home/pi/vcpi`.
- Temporary build-host DNS, service-start suppression and the copied QEMU
  interpreter are removed/restored before the output image is published.

The image contains your Wi-Fi credentials, password hash, and application assets.
Treat it as private. Named sessions are not included; copy any you want to use
into `/home/pi/.config/vcpi/sessions/` on the Pi. Install additional Linux ARM64
plugins in `~/.vst3` or `/usr/local/lib/vst3`, or configure `VST3_PATH` /
`VST_PATH` before starting the daemon. Plugins in the application checkout are
not discovered automatically; explicit plugin paths also work.

## On First Boot

No apt, pip, Git downloads, compilation or account-setup wizard runs on the Pi.
The builder sets the `pi` password from `userconf.txt` and completes Raspberry Pi
OS account setup before publishing the image. No keyboard or monitor is required.
There is no wait for Internet connectivity or time synchronization. Wi-Fi and SSH
are enabled for local access. The builder does not configure a firewall.

Connect with `ssh pi@<pi-ip>`. If you copied `userconf.txt.dist` to `userconf.txt`
without changing it, the password is `vcpi`. If you set a custom password at
build time, use that instead. If you used the template password, change it
with `passwd` after your first login.

`payload.service` runs as `pi` with `LOG_LEVEL=INFO`. It uses isolated Python
from `/home/pi/vcpi/.venv` to run `vcpi serve --socket /run/vcpi/vcpi.sock`
from `/home/pi/vcpi/src`, even if another checkout shares that environment.
It does not install dependencies or build native code at boot.

Run `vcpi` as `pi` from any directory. The installed command connects to
`/run/vcpi/vcpi.sock` by default, matching `payload.service` regardless of your
login shell's `XDG_RUNTIME_DIR`. Pass `vcpi --socket <path>` to connect to a
different socket. If no route is saved, use `audio output` to find your device
selector and replace `Your output device` in the examples:

```text
track 1 vcv default
set 1 .midi_in 1
set master .out "Your output device" 1 2
```

Or use the included plugdata patch; no plugin-path environment setting is needed:

```text
track 1 pd sine
set 1 .midi_in 1
set master .out "Your output device" 1 2
note 1 60 --velocity 100 --duration-ms 500
```

Check the VCV command's `result` output: loading Cardinal does not alone prove
the patch was applied. Physical audio and Cardinal loading must be checked on
the Pi; neither is verified by the build's offline smoke checks.

Offline-image implementation verification: source staging, builder preflight and
temporary DNS/service-policy restoration were exercised in the development
workspace. The plugdata installer was additionally exercised against the real
pinned ARM64 archive in an isolated installation directory: checksum rejection
preserved an existing installation, and the actual image smoke code rendered
the installed plugin headlessly as a non-root user. A complete privileged image
build, first boot without Internet, and physical Pi audio were not exercised
there. Run the builder on a capable Linux host, then boot the flashed Pi with
WAN access disconnected to validate deployment end to end. This is separate
from the historical realtime checks below.

## Selective Realtime Scheduling

On Linux, vcpi attempts `SCHED_FIFO` priority **20** on the native output
callback thread and priority **10** on each native track DSP thread. Python and
process-control threads keep normal `SCHED_OTHER` scheduling. The Pi unit runs
as `pi` and sets only `LimitRTPRIO=20`: this finite permission allowance is
inherited by its child processes; it does not promote the whole daemon or its
children. It does not set `CPUSchedulingPolicy`, run vcpi as root, or add
`CAP_SYS_NICE`.

Use `status` or `show audio` to inspect output and track realtime state,
actual policy/priority, requested priority, native thread ID, and any errno.
`active` means the live thread actually has the requested FIFO priority.
`denied`, for example `SCHED_OTHER priority 0`, `errno=1 (Operation not permitted)`,
means promotion failed; audio remains usable without realtime scheduling.
See [selective realtime scheduling](../docs/audio.md#selective-realtime-scheduling) for all diagnostic states.

The systemd allowance applies to the service, not to an SSH/login shell:
starting `./vcpid` manually may still report `denied`. `ulimit -r` shows the
shell's realtime-priority limit. Any manual-launch permission setup must allow
the native child threads to request priority 20 without globally promoting
Python/control threads. Do not use whole-process `chrt` as a substitute.
These FIFO priorities and systemd permissions are Linux-specific. On macOS,
native track threads instead request Mach `THREAD_TIME_CONSTRAINT_POLICY` at
startup; `configured` records acceptance of that request, not continued live
policy (the kernel can later demote the thread). Output callback scheduling is
left to CoreAudio and reported as `backend-managed`; vcpi does not change it.

Scheduling does not change the buffer size, existing one-block track handoff
latency, or track polling/wakeup mechanism, and does not guarantee dropout-free
audio under overload. Desktop CPU contention can make track blocks arrive late
even when the output callback meets its deadline: missing blocks silence that
track and can increase without callback underruns. Measure callback deadlines,
underruns, and missing track blocks separately before further tuning; global
realtime promotion, wakeup changes, memory locking, affinity, governor changes,
and kernel tuning are not part of this setup.

Verification scope: the native extension and a daemon/CLI smoke run were
exercised on Linux aarch64 with CPython 3.13, an ALSA null sink, and a spawned
track using the former sampler at 44100 Hz / 512 samples. With `RTPRIO=(0,0)`, output/track diagnostics
matched actual kernel `SCHED_OTHER`/priority 0 and reported permission denial
without stopping the owner. Python/control threads remained `SCHED_OTHER`;
output stop/restart reported inactive state and a new callback thread ID.
Successful FIFO promotion and physical Pi audio hardware were **not** exercised;
the unpaced null sink is not evidence of latency or audio quality.

## Updating

To update the application without reflashing, SSH in as `pi` and run `vcpiadm`
without `sudo`. If your image has an older updater or no updater, install the
current script from your local checkout:

```bash
# On your workstation, from the repository root:
scp vcpiadm pi@<pi-ip>:vcpiadm
# On the Pi, as pi:
sudo install -m 0755 ~/vcpiadm /usr/local/bin/vcpiadm
```

```bash
# On the Pi (replace <tag-or-commit> with a tag name or full commit SHA):
vcpiadm <tag-or-commit>
# To use a different Git remote:
vcpiadm --repo https://github.com/<owner>/vcpi.git <tag-or-commit>
# Return to the previously running revision:
vcpiadm --rollback
```

On older images, the installed updater adds systemd drop-ins as needed before
switching or recovering. Both earlier stock `-m vcpi` commands are upgraded
to select the installed checkout. Custom launch commands are left intact.
Startup is guarded by the update journal, and a stop gives the daemon 30 seconds
to save its session and shut down its workers before systemd kills remaining
processes. Forced shutdown can lose unsaved changes.
Keep `/usr/local/bin/vcpiadm` installed: `payload.service` uses it to check the
journal without loading the application or its virtual environment.

The first visit to a revision fetches it if needed, stops `payload.service`,
and checks it out in place with a detached HEAD. The updater reuses the
existing virtual environment and CMake build directory, so an update only
rebuilds what CMake finds out of date. If the Pi's clock trails the image
builder's, future-dated build outputs are discarded before switching, so
the update may take longer. Fetched sources are retained. Before compiling,
`vcpiadm` enables network access for CMake to resolve the requested native
dependency pins, even on an offline-ready image. When the CMake definitions
change, it keeps a separate dependency tree so the old one still works on
rollback. Regular startup and incremental builds use the prepared sources
without fetching.
Budget disk space for those cached dependencies. The updater also refreshes
Python dependencies when `pyproject.toml` or `requirements.txt` changes, or
if the virtual environment no longer points to this checkout. It verifies
the package location before starting the service. Plan for downtime while
the build runs. The default HTTPS remote needs no SSH key; a private
repository requires credentials.

Before leaving a revision, `vcpiadm` saves the native binary, automatic session
(`~/.config/vcpi/session.json`), and local assets under
`~/.vcpi-updates/backups/<commit-sha>/latest`. To return to any saved revision,
run `vcpiadm` with its tag or full SHA. Known tags are pinned locally, and
already fetched revisions can be selected without contacting the Git remote.
A saved native binary is restored without a CMake build; Python dependency
changes may still need package access. `--rollback` is a shortcut for the
revision that was running before the last successful switch.

The updater waits up to 15 minutes after each restart for a `status` response,
so restoring tracks and loading plugins need not finish within one socket
probe. Override the deadline for both deployment and recovery with, for example,
`vcpiadm --startup-timeout 1800 <tag-or-commit>` (1–3600 seconds).
A failed build or restart attempts to restore the previous revision and its
files automatically. After a power loss, the service stays stopped while an
update is pending, even if power failed during the startup check. The `vcpi`
and `vcpid` launchers wait for active updates and refuse to start if recovery
is pending. Stop a manually launched `vcpid` before updating. An already
connected client need not be closed. SSH in and rerun the same update:
`vcpiadm` first restores the last running installation before trying the
target again.
Use `--rollback` instead to recover without retrying. An interrupted or failed
switch does not replace the previous rollback pointer. The `status` check
confirms the daemon is serving
requests, not that it restored your set or opened audio. After updating, check
`status` and `journalctl -u payload` before relying on the new version live.
Connect with `./vcpi` and check `Revision:` in the startup banner for the full
commit SHA the daemon loaded, even if you deployed by tag.

On a first visit, local files in `patches/`, `samples/`, and any legacy checkout
`sessions/` directory carry forward unless they conflict with new bundled files.
On a return visit, the saved asset and automatic session state for that revision
is restored. Named sessions in `~/.config/vcpi/sessions/` are shared across
revisions and are not backed up or rolled back by the updater. Revision backups
are kept until you remove them, so budget disk space for local samples and
one native binary backup per revision.
Avoid editing the checkout during a switch. Newly added unrelated files are
left in place. If recovery reports a file conflict, move your edited copy to
a safe location outside the checkout, then run `vcpiadm --rollback` again.
If another Git command holds a lock, let it finish before retrying. Do not
delete the pending journal or backups to force a restart.

The first update from a Git-less image records the actual installed source
as a local commit, since it may differ from the image's reported source SHA.
Use `--rollback` to return to that snapshot after the first update. With no
original Git index, existing image assets are treated as local files; a
conflict is reported rather than silently overwriting one. Installations
already managed by an older updater keep their current checkout path and
build cache; the new rollback history starts with that checkout.

The updater replaces vcpi application code, not Raspberry Pi OS, system
services, or system-installed plugins. Rebuild and flash a new image if you
need changes to those parts of the deployment.

## Debugging

```bash
# Inspect service status and logs for the current boot, even if the screen is blank.
systemctl status payload.service --no-pager
sudo journalctl -b -u payload.service --no-pager

# follow vcpi service logs live
journalctl -u payload -f
```

On a connected display, service logs are also mirrored to the root console
on `tty1` during startup.

If SSH accepts the password but immediately prints `This account is currently
not available`, check the login shell for `pi`. Older vcpi images could leave an
existing `pi` account with a disabled shell. Rebuild with the current builder,
or run `sudo usermod --shell /bin/bash pi` from another admin login. If no login
works, power the Pi off, mount the card's Linux root partition on another Linux
machine, and run (replace `/mnt/pi-root` with the mount point):

```bash
sudo usermod --prefix /mnt/pi-root --shell /bin/bash pi
```

Unmount the card before booting the Pi again. If HDMI still goes black, try
`Ctrl+Alt+F2` for a second text console. Once SSH works, check the first console
and display driver separately with `systemctl status getty@tty1.service` and
`sudo journalctl -b -k -g 'drm|vc4|HDMI'`.
