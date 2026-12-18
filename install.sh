#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="${APP_DIR:-/opt/7cast}"
DATA_DIR="${DATA_DIR:-/var/lib/7cast}"
SERVICE_NAME="7cast"
PORT="${PORT:-8080}"

if [[ "${EUID}" -ne 0 ]]; then
  echo "شغّل السكربت بصلاحيات root: sudo bash install.sh" >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "هذا المثبّت مخصص لـ Ubuntu/Debian." >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  python3 python3-venv python3-pip ffmpeg ca-certificates curl

mkdir -p "$APP_DIR" "$DATA_DIR"/{logs,hls,logos}
cp -a "$SCRIPT_DIR/app" "$APP_DIR/"
cp "$SCRIPT_DIR/requirements.txt" "$APP_DIR/requirements.txt"
mkdir -p "$APP_DIR/app/assets/fonts"
curl -fL --retry 3 https://raw.githubusercontent.com/googlefonts/zain/main/Fonts/TTF/Zain-Regular.ttf -o "$APP_DIR/app/assets/fonts/Zain-Regular.ttf"
curl -fL --retry 3 https://raw.githubusercontent.com/googlefonts/zain/main/Fonts/TTF/Zain-Bold.ttf -o "$APP_DIR/app/assets/fonts/Zain-Bold.ttf"
curl -fL --retry 3 https://raw.githubusercontent.com/googlefonts/zain/main/OFL.txt -o "$APP_DIR/app/assets/fonts/OFL.txt"
mkdir -p "$APP_DIR/app/static/fonts"
cp "$APP_DIR/app/assets/fonts/"*.ttf "$APP_DIR/app/static/fonts/"

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<UNIT
[Unit]
Description=7CAST Multi-Quality HLS Restreamer
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment=DATA_DIR=${DATA_DIR}
Environment=PORT=${PORT}
ExecStart=${APP_DIR}/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips=*
Restart=always
RestartSec=5
KillMode=mixed
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now "${SERVICE_NAME}"

SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "=============================================="
echo "7CAST installed successfully"
echo "Panel:    http://${SERVER_IP:-SERVER_IP}:${PORT}"
echo "Data:     ${DATA_DIR}"
echo "Service:  systemctl status ${SERVICE_NAME}"
echo "Logs:     journalctl -u ${SERVICE_NAME} -f"
echo "=============================================="
echo "مهم: افتح المنفذ ${PORT}/TCP في جدار الحماية."
