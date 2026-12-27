#!/usr/bin/env bash
set -euo pipefail

# One-click installer for Raspberry Pi 4B (Raspberry Pi OS Lite Bookworm 64-bit)
# Optional environment variables:
#   SERVER_HTTP_URL=https://queue.example.com
#   SERVER_WS_URL=wss://queue.example.com/ws/terminal
#   ARCADE_ID=1
#   DEVICE_TOKEN=your-device-token
#   CARD_SALT=your-card-salt
#   NFC_DEVICE=tty:AMA5:pn532
#   WIFI_SSID="MyWiFi" WIFI_PASS="MyPassword"
#   AUDIO_VOLUME=0.85 TTS_ENGINE=auto

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TERMINAL_DIR="${PROJECT_DIR}/terminal"
TARGET_USER="${TARGET_USER:-pi}"

SERVER_HTTP_URL="${SERVER_HTTP_URL:-https://queue.example.com}"
SERVER_WS_URL="${SERVER_WS_URL:-wss://queue.example.com/ws/terminal}"
ARCADE_ID="${ARCADE_ID:-1}"
DEVICE_TOKEN="${DEVICE_TOKEN:-change-me-device-token}"
CARD_SALT="${CARD_SALT:-change-me-card-salt}"
NFC_DEVICE="${NFC_DEVICE:-tty:AMA5:pn532}"
AUDIO_VOLUME="${AUDIO_VOLUME:-0.85}"
TTS_ENGINE="${TTS_ENGINE:-auto}"

echo "[1/6] Installing system packages (fonts, audio, TTS, USB, venv)..."
sudo apt-get update
sudo apt-get install -y \
  fonts-wqy-zenhei \
  espeak-ng \
  alsa-utils \
  python3-pygame \
  python3-venv \
  python3-pip \
  libusb-1.0-0 \
  libsdl2-2.0-0 \
  libsdl2-ttf-2.0-0 \
  libsdl2-image-2.0-0 \
  libsdl2-mixer-2.0-0 \
  network-manager

echo "[2/6] Configuring UART5, silent boot, and user groups..."
CONFIG_TXT="/boot/firmware/config.txt"
CMDLINE_TXT="/boot/firmware/cmdline.txt"
[ -f "$CONFIG_TXT" ] || CONFIG_TXT="/boot/config.txt"
[ -f "$CMDLINE_TXT" ] || CMDLINE_TXT="/boot/cmdline.txt"

if [ -f "$CONFIG_TXT" ]; then
  grep -q '^dtoverlay=uart5' "$CONFIG_TXT" || echo 'dtoverlay=uart5' | sudo tee -a "$CONFIG_TXT" >/dev/null
  grep -q '^disable_splash=1' "$CONFIG_TXT" || echo 'disable_splash=1' | sudo tee -a "$CONFIG_TXT" >/dev/null
  grep -q '^dtparam=audio=on' "$CONFIG_TXT" || echo 'dtparam=audio=on' | sudo tee -a "$CONFIG_TXT" >/dev/null
fi

if [ -f "$CMDLINE_TXT" ]; then
  for flag in quiet loglevel=3 logo.nologo vt.global_cursor_default=0; do
    if ! grep -qw "$flag" "$CMDLINE_TXT"; then
      sudo sed -i "s|$| ${flag}|" "$CMDLINE_TXT"
    fi
  done
fi

sudo usermod -aG video,render,input,dialout,audio,gpio "$TARGET_USER" || true

echo "[3/6] Configuring audio output volume..."
amixer sset PCM 90% >/dev/null 2>&1 || true
amixer sset Headphone 90% >/dev/null 2>&1 || true

if [ -n "${WIFI_SSID:-}" ]; then
  echo "[4/6] Configuring WiFi (${WIFI_SSID})..."
  sudo raspi-config nonint do_wifi_country CN || true
  if [ -n "${WIFI_PASS:-}" ]; then
    sudo nmcli dev wifi connect "$WIFI_SSID" password "$WIFI_PASS" || true
  else
    sudo nmcli dev wifi connect "$WIFI_SSID" || true
  fi
else
  echo "[4/6] Skipping WiFi setup (set WIFI_SSID & WIFI_PASS to configure automatically)."
fi

echo "[5/6] Setting up Python venv and terminal/.env..."
cd "$TERMINAL_DIR"
python3 -m venv --system-site-packages .venv
.venv/bin/pip install --upgrade pip
grep -v '^pygame' requirements.txt > /tmp/maimai-req.txt
.venv/bin/pip install -r /tmp/maimai-req.txt
rm -f /tmp/maimai-req.txt

if [ ! -f .env ]; then
  cat > .env <<EOF
SERVER_HTTP_URL=${SERVER_HTTP_URL}
SERVER_WS_URL=${SERVER_WS_URL}
ARCADE_ID=${ARCADE_ID}
DEVICE_TOKEN=${DEVICE_TOKEN}
NFC_DEVICE=${NFC_DEVICE}
CARD_SALT=${CARD_SALT}
MOCK_NFC=0
WINDOWED=0
FPS=15
ENABLE_AUDIO=1
AUDIO_VOLUME=${AUDIO_VOLUME}
ENABLE_TTS=1
TTS_ENGINE=${TTS_ENGINE}
TTS_VOICE=zh-CN-XiaoxiaoNeural
TTS_ANNOUNCE_SWIPE=1
ENABLE_GPIO_BUTTONS=1
BTN_NEXT_PIN=5
BTN_QR_PIN=26
BTN_DEBOUNCE_MS=220
ENABLE_TOUCH=0
EOF
fi
chown -R "${TARGET_USER}:${TARGET_USER}" "$PROJECT_DIR" || true

echo "[6/6] Installing and starting systemd service..."
SERVICE_SRC="${PROJECT_DIR}/deploy/maimai-terminal.service"
SERVICE_DST="/etc/systemd/system/maimai-terminal.service"
sed "s|/home/pi/maimai-queue-system|${PROJECT_DIR}|g; s|User=pi|User=${TARGET_USER}|g" "$SERVICE_SRC" | sudo tee "$SERVICE_DST" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now maimai-terminal.service

echo ""
echo "Done! Reboot once to activate UART5 & user groups:"
echo "  sudo reboot"
echo "Logs: journalctl -u maimai-terminal.service -f"
