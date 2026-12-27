#!/usr/bin/env bash
set -euo pipefail

# Build a flashable Raspberry Pi 4B SD card image (.img.xz) on a Linux host (e.g. cloud server).
# Requirements: root/sudo, losetup, mount, curl, xz-utils, e2fsprogs, tar, parted
#
# Usage:
#   sudo WIFI_SSID="YourWiFi" WIFI_PASS="YourPass" DEVICE_TOKEN="change-me-device-token" \
#        CARD_SALT="your-salt" ARCADE_ID=1 \
#        bash deploy/build-pi-image.sh [path/to/raspios-lite-arm64.img.xz]

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root (sudo bash deploy/build-pi-image.sh)." >&2
  exit 1
fi

for cmd in losetup mount umount xz curl python3; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Missing required tool: $cmd (install via: apt-get install -y xz-utils curl mount util-linux)" >&2
    exit 1
  fi
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${OUT_DIR:-${PROJECT_DIR}/dist}"
WORK_DIR="$(mktemp -d /tmp/maimai-pi-img.XXXXXX)"
LOOP_DEV=""
BOOT_MNT="${WORK_DIR}/boot"
ROOT_MNT="${WORK_DIR}/root"

cleanup() {
  set +e
  mountpoint -q "$BOOT_MNT" && umount "$BOOT_MNT"
  mountpoint -q "$ROOT_MNT" && umount "$ROOT_MNT"
  if [ -n "$LOOP_DEV" ]; then
    losetup -d "$LOOP_DEV" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

mkdir -p "$OUT_DIR" "$BOOT_MNT" "$ROOT_MNT"

BASE_IMG_XZ="${1:-${BASE_IMG_XZ:-}}"
if [ -z "$BASE_IMG_XZ" ]; then
  BASE_URL="https://downloads.raspberrypi.com/raspios_lite_arm64_latest"
  BASE_IMG_XZ="${WORK_DIR}/raspios_lite_arm64.img.xz"
  echo "[1/5] Downloading latest Raspberry Pi OS Lite (64-bit)..."
  curl -fL "$BASE_URL" -o "$BASE_IMG_XZ"
else
  echo "[1/5] Using provided base image: ${BASE_IMG_XZ}"
fi

WORK_IMG="${WORK_DIR}/maimai-dx-pi4b.img"
echo "[2/5] Decompressing base image..."
xz -dc "$BASE_IMG_XZ" > "$WORK_IMG"

# Optional extra free space (+512M) for venv & TTS cache
truncate -s +512M "$WORK_IMG"

LOOP_DEV="$(losetup --find --show --partscan "$WORK_IMG")"
sleep 1
BOOT_PART="${LOOP_DEV}p1"
ROOT_PART="${LOOP_DEV}p2"

mount "$BOOT_PART" "$BOOT_MNT"
mount "$ROOT_PART" "$ROOT_MNT"

echo "[3/5] Injecting UART5, SSH, audio, WiFi, and terminal code..."
# Enable SSH
touch "${BOOT_MNT}/ssh"

# UART5 + silent boot + audio
CONFIG_TXT="${BOOT_MNT}/config.txt"
[ -f "$CONFIG_TXT" ] && {
  grep -q '^dtoverlay=uart5' "$CONFIG_TXT" || echo 'dtoverlay=uart5' >> "$CONFIG_TXT"
  grep -q '^disable_splash=1' "$CONFIG_TXT" || echo 'disable_splash=1' >> "$CONFIG_TXT"
  grep -q '^dtparam=audio=on' "$CONFIG_TXT" || echo 'dtparam=audio=on' >> "$CONFIG_TXT"
}

CMDLINE_TXT="${BOOT_MNT}/cmdline.txt"
if [ -f "$CMDLINE_TXT" ]; then
  for flag in quiet loglevel=3 logo.nologo vt.global_cursor_default=0; do
    grep -qw "$flag" "$CMDLINE_TXT" || sed -i "s|$| ${flag}|" "$CMDLINE_TXT"
  done
fi

# Copy project files into /home/pi/maimai-queue-system
TARGET_ROOT="${ROOT_MNT}/home/pi/maimai-queue-system"
mkdir -p "${TARGET_ROOT}/terminal" "${TARGET_ROOT}/deploy"
cp -r "${PROJECT_DIR}/terminal/." "${TARGET_ROOT}/terminal/"
cp -r "${PROJECT_DIR}/deploy/." "${TARGET_ROOT}/deploy/"
rm -rf "${TARGET_ROOT}/terminal/.venv" "${TARGET_ROOT}/terminal/__pycache__" "${TARGET_ROOT}/terminal/tests" "${TARGET_ROOT}/terminal/.env"

# Pre-write terminal/.env
cat > "${TARGET_ROOT}/terminal/.env" <<EOF
SERVER_HTTP_URL=${SERVER_HTTP_URL:-https://queue.example.com}
SERVER_WS_URL=${SERVER_WS_URL:-wss://queue.example.com/ws/terminal}
ARCADE_ID=${ARCADE_ID:-1}
DEVICE_TOKEN=${DEVICE_TOKEN:-change-me-device-token}
NFC_DEVICE=${NFC_DEVICE:-tty:AMA5:pn532}
CARD_SALT=${CARD_SALT:-change-me-card-salt}
MOCK_NFC=0
WINDOWED=0
FPS=15
ENABLE_AUDIO=1
AUDIO_VOLUME=${AUDIO_VOLUME:-0.85}
ENABLE_TTS=1
TTS_ENGINE=${TTS_ENGINE:-auto}
TTS_VOICE=${TTS_VOICE:-zh-CN-XiaoxiaoNeural}
TTS_ANNOUNCE_SWIPE=1
EOF

# Optional pre-configured NetworkManager WiFi profile (Bookworm)
if [ -n "${WIFI_SSID:-}" ]; then
  NM_DIR="${ROOT_MNT}/etc/NetworkManager/system-connections"
  mkdir -p "$NM_DIR"
  CONN_UUID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  cat > "${NM_DIR}/maimai-wifi.nmconnection" <<EOF
[connection]
id=maimai-wifi
uuid=${CONN_UUID}
type=wifi
autoconnect=true

[wifi]
mode=infrastructure
ssid=${WIFI_SSID}

[wifi-security]
key-mgmt=wpa-psk
psk=${WIFI_PASS:-}

[ipv4]
method=auto

[ipv6]
method=auto
EOF
  chmod 600 "${NM_DIR}/maimai-wifi.nmconnection"
fi

# First-boot service installs apt deps, Python venv, and enables maimai-terminal.service
cat > "${ROOT_MNT}/etc/systemd/system/maimai-firstboot.service" <<'EOF'
[Unit]
Description=maimaiDX Terminal First Boot Provisioning
After=network-online.target
Wants=network-online.target
ConditionPathExists=!/var/lib/maimai-firstboot-done

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'bash /home/pi/maimai-queue-system/deploy/install-pi.sh && touch /var/lib/maimai-firstboot-done && systemctl disable maimai-firstboot.service'
RemainAfterExit=yes
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

mkdir -p "${ROOT_MNT}/etc/systemd/system/multi-user.target.wants"
ln -sf /etc/systemd/system/maimai-firstboot.service "${ROOT_MNT}/etc/systemd/system/multi-user.target.wants/maimai-firstboot.service"

# Ensure pi user (uid 1000) owns the project folder
chown -R 1000:1000 "${TARGET_ROOT}" || true

echo "[4/5] Syncing and unmounting partitions..."
sync
umount "$BOOT_MNT"
umount "$ROOT_MNT"
losetup -d "$LOOP_DEV"
LOOP_DEV=""

OUT_FILE="${OUT_DIR}/maimai-dx-pi4b.img.xz"
echo "[5/5] Compressing final image to ${OUT_FILE}..."
xz -T0 -6 -c "$WORK_IMG" > "$OUT_FILE"

echo ""
echo "Image ready: ${OUT_FILE}"
echo "Flash it to your TF card with Raspberry Pi Imager or balenaEtcher."
echo "On first boot (with WiFi/Ethernet connected), it will automatically install fonts, audio, TTS, and start the terminal!"
