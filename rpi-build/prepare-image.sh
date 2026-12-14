#!/bin/bash

# Cache by the full URL, including its query string, not by a display name.
# Verify the working copy, not a cache path that could change before use.
# Publish a new cache entry only after the download passes verification.
cache_archive() {
  local dir=$1 url=$2 refresh=$3 expected=$4 work=$5 label=$6 suffix=$7 digest cached tmp download=0
  shift 7
  mkdir -p -- "$dir" || return 1
  digest=$(printf '%s' "$url" | sha256sum) || return 1
  cached="$dir/${digest%% *}.$suffix"
  if [[ $refresh == 1 || ! -f $cached ]]; then
    download=1
    echo "Downloading $label: $cached" >&2
    curl --globoff -fL "$@" --output "$work" -- "$url" || return 1
  else
    cp -- "$cached" "$work" || return 1
  fi
  digest=$(sha256sum < "$work") || return 1
  if [[ ${digest%% *} != "${expected,,}" ]]; then
    echo "ERROR: $label archive SHA-256 mismatch; check the digest or use --refresh" >&2
    return 1
  fi
  if ((download)); then
    tmp=$(mktemp -- "$cached.part.XXXXXXXX") || return 1
    if ! cp -- "$work" "$tmp" || ! mv -fT -- "$tmp" "$cached"; then
      rm -f -- "$tmp"
      return 1
    fi
  fi
}

select_cardinal() {
  local pinned_version=26.02
  local version=${CARDINAL_VERSION:-$pinned_version}
  local archive="Cardinal-linux-aarch64-$version.tar.gz"
  # GitHub release asset 364197498, Cardinal-linux-aarch64-26.02.tar.gz.
  local pinned=b36b6d5b04e55bb808bc4b99ac3e08007b1dc48df7e75dbda25664ab974f7a98
  if [[ $version == "$pinned_version" && -z ${CARDINAL_URL:-} ]]; then
    if [[ -n ${CARDINAL_SHA256:-} && ${CARDINAL_SHA256,,} != "$pinned" ]]; then
      echo "ERROR: CARDINAL_SHA256 does not match the pinned Cardinal $pinned_version archive" >&2
      return 1
    fi
    CARDINAL_SHA256=$pinned
  elif ! [[ ${CARDINAL_SHA256:-} =~ ^[0-9a-fA-F]{64}$ ]]; then
    echo "ERROR: supply an independent CARDINAL_SHA256 for a custom Cardinal version or URL" >&2
    return 1
  fi
  CARDINAL_URL=${CARDINAL_URL:-https://github.com/DISTRHO/Cardinal/releases/download/$version/$archive}
}

stage_cardinal() {
  cache_archive "$CACHE_DIR/cardinal/${CARDINAL_SHA256,,}" "$CARDINAL_URL" "$REFRESH_CACHE" \
    "$CARDINAL_SHA256" "$MOUNT_DIR/root/Cardinal.tar.gz" Cardinal tar.gz \
    --retry 6 --retry-delay 2 --retry-all-errors
}

# Keep the verified archive and loop backing file private to this build, on
# the output filesystem so publication is a single rename.
stage_image() {
  WORK_DIR=$(mktemp -d -- "$(dirname -- "$OUTPUT_IMAGE")/.vcpi-image.XXXXXXXX") || return 1
  WORK_IMAGE="$WORK_DIR/src.img"
  # xz carries the archive's permissions over to the image containing credentials.
  (umask 077; cache_archive "$CACHE_DIR" "$IMAGE_URL" "$REFRESH_CACHE" "$IMAGE_SHA256" \
    "$WORK_IMAGE.xz" "Raspberry Pi OS" img.xz) || return 1
  xz -T 0 -d -- "$WORK_IMAGE.xz"
}

discard_image() {
  if [[ -n $WORK_DIR ]]; then
    rm -f -- "$WORK_IMAGE.xz" "$WORK_IMAGE"
    rmdir -- "$WORK_DIR"
  fi
}

publish_image() {
  mv -fT -- "$WORK_IMAGE" "$OUTPUT_IMAGE" || return 1
  echo "Offline-ready image: $OUTPUT_IMAGE"
}

# Quoted WPA strings are literal; GLib keyfiles interpret backslashes
# and trim whitespace after the equals sign.
keyfile_string() {
  local value=$1
  value=${value//\\/\\\\}
  value=${value// /\\s}
  value=${value//$'\t'/\\t}
  value=${value//$'\r'/\\r}
  printf '%s' "$value"
}

wifi_country() {
  local LC_ALL=C line value country="" block=0
  while IFS= read -r line || [[ -n $line ]]; do
    if ((block)); then
      if [[ $line =~ ^[[:space:]]*\} ]]; then block=0; fi
    elif [[ $line =~ ^[[:space:]]*country[[:space:]]*= ]]; then
      value=${line#*=}
      if [[ -n $country || ! ${value%%#*} =~ ^[[:space:]]*([A-Za-z]{2})[[:space:]]*$ ]]; then
        country=""
        break
      fi
      country=${BASH_REMATCH[1]^^}
    elif [[ $line =~ ^[[:space:]]*[[:alnum:]_]+[[:space:]]*=[[:space:]]*\{ ]]; then
      block=1
    fi
  done < "$1"
  if [[ -z $country ]]; then
    echo "ERROR: Wi-Fi config must include exactly one two-letter country directive" >&2
    return 1
  fi
  printf '%s\n' "$country"
}

wifi_profile() {
  local ssid="" psk="" id hidden="" line key
  # Only a # outside the quoted literal starts a comment. A backslash is
  # literal even at the end of the value; it does not escape the delimiter.
  local quoted='^[[:space:]]*"([^"]+)"[[:space:]]*(#.*)?$'
  while IFS= read -r line || [[ -n $line ]]; do
    if [[ $line =~ ^[[:space:]]*(ssid|psk)[[:space:]]*= ]]; then
      key=${BASH_REMATCH[1]}
      if [[ -n ${!key} || ! ${line#*=} =~ $quoted ]]; then
        echo "ERROR: Invalid or duplicate Wi-Fi $key" >&2
        return 1
      fi
      printf -v "$key" '%s' "${BASH_REMATCH[1]}"
    elif [[ $line =~ ^[[:space:]]*scan_ssid[[:space:]]*=[[:space:]]*1[[:space:]]*(#.*)?$ ]]; then
      hidden="hidden=true"
    fi
  done < "$1"
  if [[ -z $ssid || -z $psk ]]; then
    echo "ERROR: Wi-Fi config must include one quoted SSID and PSK" >&2
    return 1
  fi
  id=$(keyfile_string "$ssid")
  psk=$(keyfile_string "$psk")
  # NetworkManager additionally unescapes SSID semicolons after GLib,
  # distinguishing e.g. the name "65;66;" from a legacy list of bytes.
  ssid=${id//;/\\\\;}
  cat <<NMEOF
[connection]
id=$id
type=wifi
autoconnect=true
autoconnect-priority=100

[wifi]
mode=infrastructure
ssid=$ssid
$hidden

[wifi-security]
key-mgmt=wpa-psk
psk=$psk

[ipv4]
method=auto

[ipv6]
method=auto
NMEOF
}

if [[ ${BASH_SOURCE[0]} != "$0" ]]; then return; fi

set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(dirname "$SCRIPT_DIR")
WORK_DIR=""
MOUNT_DIR=""
LOOP_DEV=""
BOOT_MOUNT=""
BINDS=()
RESOLV_SAVED=0
POLICY_SAVED=0
QEMU_COPIED=0

restore_chroot() {
  if [ "$RESOLV_SAVED" -eq 1 ]; then
    rm -f "$MOUNT_DIR/etc/resolv.conf"
    if [ -e "$MOUNT_DIR/root/vcpi-resolv.conf" ] || [ -L "$MOUNT_DIR/root/vcpi-resolv.conf" ]; then
      mv "$MOUNT_DIR/root/vcpi-resolv.conf" "$MOUNT_DIR/etc/resolv.conf"
    fi
    RESOLV_SAVED=0
  fi
  if [ "$POLICY_SAVED" -eq 1 ]; then
    rm -f "$MOUNT_DIR/usr/sbin/policy-rc.d"
    if [ -e "$MOUNT_DIR/root/vcpi-policy-rc.d" ] || [ -L "$MOUNT_DIR/root/vcpi-policy-rc.d" ]; then
      mv "$MOUNT_DIR/root/vcpi-policy-rc.d" "$MOUNT_DIR/usr/sbin/policy-rc.d"
    fi
    POLICY_SAVED=0
  fi
  if [ "$QEMU_COPIED" -eq 1 ]; then
    rm -f "$MOUNT_DIR/usr/bin/qemu-aarch64-static"
    QEMU_COPIED=0
  fi
}

cleanup() {
  local index
  set +e
  restore_chroot
  for ((index=${#BINDS[@]}-1; index>=0; index--)); do
    if mountpoint -q "${BINDS[index]}"; then umount -R "${BINDS[index]}"; fi
  done
  if [ -n "$BOOT_MOUNT" ] && mountpoint -q "$BOOT_MOUNT"; then umount "$BOOT_MOUNT"; fi
  if [ -n "$MOUNT_DIR" ] && mountpoint -q "$MOUNT_DIR"; then umount "$MOUNT_DIR"; fi
  if [ -n "$LOOP_DEV" ]; then losetup -d "$LOOP_DEV"; fi
  if [ -n "$MOUNT_DIR" ]; then rmdir "$MOUNT_DIR"; fi
  discard_image
}
trap cleanup EXIT

USERCONF_PATH="${USERCONF_PATH:-$SCRIPT_DIR/userconf.txt}"
WPA_CONF_PATH="${WPA_CONF_PATH:-$SCRIPT_DIR/wpa_supplicant.conf}"
OUTPUT_IMAGE="${OUTPUT_IMAGE:-$SCRIPT_DIR/vcpi.img}"
# Space for Debian packages, Python wheels and the JUCE build, retained as free
# space in the final filesystem. The Pi can expand further on first boot.
IMAGE_EXTRA_GIB="${IMAGE_EXTRA_GIB:-8}"
REFRESH_CACHE=0
if [ "${1:-}" = "--refresh" ] || [ "${1:-}" = "-r" ]; then
  REFRESH_CACHE=1
  shift
fi
if [ "$#" -ne 2 ] || ! [[ $2 =~ ^[0-9a-fA-F]{64}$ ]]; then
  echo "Usage: $0 [--refresh|-r] <64-bit-raspios-image-url> <archive-sha256>" >&2
  exit 1
fi
select_cardinal
if [ "$EUID" -ne 0 ]; then echo "ERROR: run as root (sudo)"; exit 1; fi
for tool in curl sha256sum xz losetup mount umount mountpoint sfdisk e2fsck resize2fs chroot tar truncate; do
  command -v "$tool" >/dev/null || { echo "ERROR: missing build tool: $tool"; exit 1; }
done
if ! [[ "$IMAGE_EXTRA_GIB" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: IMAGE_EXTRA_GIB must be a positive integer"; exit 1
fi
HOST_ARCH=$(uname -m)
if [ "$HOST_ARCH" != aarch64 ]; then
  command -v qemu-aarch64-static >/dev/null || {
    echo "ERROR: install qemu-user-static and enable aarch64 binfmt support"; exit 1;
  }
fi
if [ ! -f "$USERCONF_PATH" ] || [ ! -f "$WPA_CONF_PATH" ]; then
  echo "ERROR: create $USERCONF_PATH and $WPA_CONF_PATH from the .dist templates"
  exit 1
fi
IFS= read -r USERCONF_LINE < "$USERCONF_PATH" || true
if [[ "$USERCONF_LINE" != pi:\$* ]]; then
  echo "ERROR: userconf must contain pi:<encrypted password hash>"; exit 1
fi
WIFI_PROFILE=$(wifi_profile "$WPA_CONF_PATH")
WIFI_COUNTRY=$(wifi_country "$WPA_CONF_PATH")
IMAGE_URL="$1"
IMAGE_SHA256="$2"
CACHE_DIR="${IMAGE_CACHE_DIR:-$SCRIPT_DIR/.image-cache}"
stage_image
truncate -s "+${IMAGE_EXTRA_GIB}G" "$WORK_IMAGE"
# Raspberry Pi OS has a FAT boot partition followed by the ext4 root partition.
printf ',+\n' | sfdisk --no-reread --no-tell-kernel -N 2 "$WORK_IMAGE"
LOOP_DEV=$(losetup --show -fP "$WORK_IMAGE")
fsck_status=0
e2fsck -f -p "${LOOP_DEV}p2" || fsck_status=$?
if [ "$fsck_status" -gt 1 ]; then echo "ERROR: root filesystem check failed"; exit 1; fi
resize2fs "${LOOP_DEV}p2"
MOUNT_DIR=$(mktemp -d /tmp/rpi-img.XXXXXX)
mount "${LOOP_DEV}p2" "$MOUNT_DIR"
BOOT_MOUNT="$MOUNT_DIR/boot/firmware"
mkdir -p "$BOOT_MOUNT"
mount "${LOOP_DEV}p1" "$BOOT_MOUNT"
if [ ! -e "$MOUNT_DIR/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1" ] && \
   [ ! -e "$MOUNT_DIR/lib/ld-linux-aarch64.so.1" ]; then
  echo "ERROR: expected a 64-bit ARM Raspberry Pi OS image"; exit 1
fi

# SSH and Wi-Fi work on the local network; neither gates audio startup.
touch "$BOOT_MOUNT/ssh"
NM_DIR="$MOUNT_DIR/etc/NetworkManager/system-connections"
mkdir -p "$NM_DIR"
printf '%s\n' "$WIFI_PROFILE" > "$NM_DIR/wifi.nmconnection"
chmod 600 "$NM_DIR/wifi.nmconnection"
if ! grep -q 'cfg80211.ieee80211_regdom=' "$BOOT_MOUNT/cmdline.txt"; then
  sed -i "s/$/ cfg80211.ieee80211_regdom=$WIFI_COUNTRY/" "$BOOT_MOUNT/cmdline.txt"
fi
sed -i 's/^dtparam=audio=on/#&/' "$BOOT_MOUNT/config.txt"
sed -i 's/dtoverlay=vc4-kms-v3d$/dtoverlay=vc4-kms-v3d,noaudio/' "$BOOT_MOUNT/config.txt"

# Build the checked-out source, including local changes, not a fresh remote clone.
mkdir -p "$MOUNT_DIR/home/pi/vcpi"
tar -C "$REPO_DIR" --exclude='__pycache__' --exclude='*.egg-info' \
  --exclude='_vcpi_native*.so' -cf - \
  src patches docs rpi-build/README.md \
  build_native.py pyproject.toml requirements.txt vcpi vcpid vcpiadm README.md \
  LICENSE | tar -C "$MOUNT_DIR/home/pi/vcpi" -xf -
if [ -e "$REPO_DIR/.git" ] && revision=$(git -C "$REPO_DIR" rev-parse --verify HEAD 2>/dev/null); then
  printf '%s\n' "$revision" > "$MOUNT_DIR/home/pi/vcpi/.vcpi-revision"
fi

if [ -e "$MOUNT_DIR/etc/resolv.conf" ] || [ -L "$MOUNT_DIR/etc/resolv.conf" ]; then
  mv "$MOUNT_DIR/etc/resolv.conf" "$MOUNT_DIR/root/vcpi-resolv.conf"
fi
RESOLV_SAVED=1
cp -L /etc/resolv.conf "$MOUNT_DIR/etc/resolv.conf"
if [ -e "$MOUNT_DIR/usr/sbin/policy-rc.d" ] || [ -L "$MOUNT_DIR/usr/sbin/policy-rc.d" ]; then
  mv "$MOUNT_DIR/usr/sbin/policy-rc.d" "$MOUNT_DIR/root/vcpi-policy-rc.d"
fi
POLICY_SAVED=1
printf '#!/bin/sh\nexit 101\n' > "$MOUNT_DIR/usr/sbin/policy-rc.d"
chmod 755 "$MOUNT_DIR/usr/sbin/policy-rc.d"
if [ "$HOST_ARCH" != aarch64 ] && [ ! -e "$MOUNT_DIR/usr/bin/qemu-aarch64-static" ]; then
  cp "$(command -v qemu-aarch64-static)" "$MOUNT_DIR/usr/bin/"
  QEMU_COPIED=1
fi
for directory in dev proc sys; do
  mount --rbind "/$directory" "$MOUNT_DIR/$directory"
  BINDS+=("$MOUNT_DIR/$directory")
  mount --make-rslave "$MOUNT_DIR/$directory"
done
if ! chroot "$MOUNT_DIR" /bin/true; then
  echo "ERROR: cannot execute ARM64 binaries; enable qemu aarch64 binfmt on the host"
  exit 1
fi
stage_cardinal
install -m 0644 "$SCRIPT_DIR/internal/provision-target.sh" "$MOUNT_DIR/root/provision-target.sh"
touch "$MOUNT_DIR/root/.vcpi-image-build"
VCPI_IMAGE_BUILD=1 \
VCPI_USERCONF="$USERCONF_LINE" \
CARDINAL_SHA256="$CARDINAL_SHA256" \
PLUGDATA_URL="${PLUGDATA_URL:-}" \
CMAKE_BUILD_PARALLEL_LEVEL="${CMAKE_BUILD_PARALLEL_LEVEL:-2}" \
  chroot "$MOUNT_DIR" /bin/bash /root/provision-target.sh
rm "$MOUNT_DIR/root/provision-target.sh" "$MOUNT_DIR/root/.vcpi-image-build"
restore_chroot

install -m 0644 "$SCRIPT_DIR/services/payload.service" "$MOUNT_DIR/lib/systemd/system/payload.service"
install -m 0644 "$SCRIPT_DIR/services/wifi-unblock.service" "$MOUNT_DIR/lib/systemd/system/wifi-unblock.service"
mkdir -p "$MOUNT_DIR/etc/systemd/journald.conf.d"
install -m 0644 "$SCRIPT_DIR/services/journald-console.conf" "$MOUNT_DIR/etc/systemd/journald.conf.d/console.conf"
# No provisioning, time synchronization or network-online wait on first boot.
systemctl --root="$MOUNT_DIR" enable payload.service ssh.service wifi-unblock.service
systemctl --root="$MOUNT_DIR" disable NetworkManager-wait-online.service systemd-time-wait-sync.service
sync
# Do not publish an image unless every unmount/detach succeeds.
set -e
for ((index=${#BINDS[@]}-1; index>=0; index--)); do umount -R "${BINDS[index]}"; done
BINDS=()
umount "$BOOT_MOUNT"
umount "$MOUNT_DIR"
losetup -d "$LOOP_DEV"
LOOP_DEV=""
rmdir "$MOUNT_DIR"
MOUNT_DIR=""
BOOT_MOUNT=""
publish_image
