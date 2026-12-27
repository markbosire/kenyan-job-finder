#!/usr/bin/env bash
# Called over SSH by the GitHub Deploy workflow after application files sync.
set -euo pipefail

APP_DIR="${APP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$APP_DIR"

if [ ! -f "$APP_DIR/.env" ]; then
  echo "Missing $APP_DIR/.env — create it on the server before deploying (never commit it)." >&2
  exit 1
fi

if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  # Oracle Linux 9 ships python3.9; prefer python3.11/3.12 when available.
  PYTHON_BIN="${PYTHON_BIN:-$(command -v python3.12 || command -v python3.11 || command -v python3)}"
  "$PYTHON_BIN" -m venv "$APP_DIR/.venv"
fi

"$APP_DIR/.venv/bin/python" -m pip install --upgrade pip >/dev/null
"$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt"

mkdir -p "$APP_DIR/data/generated"

# SELinux on Oracle Linux: restore file contexts so systemd can read .env and
# execute the venv (copied files can otherwise retain user_home_t labels).
if command -v restorecon >/dev/null 2>&1; then
  sudo restorecon -Rv "$APP_DIR" >/dev/null 2>&1 || true
fi

# Install/refresh the systemd service. Requires passwordless sudo for opc.
SERVICE_PATH="/etc/systemd/system/wueh.service"
if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  TMP_UNIT="$(mktemp)"
  sed -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__APP_USER__|$(id -un)|g" \
    "$APP_DIR/deploy/wueh.service" > "$TMP_UNIT"
  sudo install -m 644 "$TMP_UNIT" "$SERVICE_PATH"
  rm -f "$TMP_UNIT"
  sudo systemctl daemon-reload
  sudo systemctl enable wueh.service >/dev/null
  sudo systemctl restart wueh.service
else
  echo "Passwordless sudo is required to install/restart $SERVICE_PATH" >&2
  exit 1
fi

# Install/refresh the Baileys WhatsApp sender service (local HTTP API :3010).
if command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 \
     && [ -f "$APP_DIR/whatsapp/server.js" ]; then
  NEED_NPM=0
  if [ ! -d "$APP_DIR/whatsapp/node_modules" ] \
       || [ ! -f "$APP_DIR/whatsapp/node_modules/.package-lock.json" ]; then
    NEED_NPM=1
  elif [ "$APP_DIR/whatsapp/package.json" -nt "$APP_DIR/whatsapp/node_modules/.package-lock.json" ] \
       || { [ -f "$APP_DIR/whatsapp/package-lock.json" ] && [ "$APP_DIR/whatsapp/package-lock.json" -nt "$APP_DIR/whatsapp/node_modules/.package-lock.json" ]; }; then
    NEED_NPM=1
  fi
  if [ "$NEED_NPM" = "1" ]; then
    echo "Installing WhatsApp sender Node packages..."
    (cd "$APP_DIR/whatsapp" && npm install --omit=dev --no-audit --no-fund)
  fi
  if command -v restorecon >/dev/null 2>&1; then
    sudo restorecon -Rv "$APP_DIR/whatsapp" >/dev/null 2>&1 || true
  fi
  WA_TMP_UNIT="$(mktemp)"
  sed -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__APP_USER__|$(id -un)|g" \
    "$APP_DIR/deploy/wueh-whatsapp.service" > "$WA_TMP_UNIT"
  sudo install -m 644 "$WA_TMP_UNIT" /etc/systemd/system/wueh-whatsapp.service
  rm -f "$WA_TMP_UNIT"
  sudo systemctl daemon-reload
  sudo systemctl enable wueh-whatsapp.service >/dev/null
  sudo systemctl restart wueh-whatsapp.service
  echo "Installed/restarted wueh-whatsapp.service"
else
  echo "Warning: node/npm or whatsapp/server.js missing; skipped wueh-whatsapp.service" >&2
fi

# Install the 30-minute job check + full-source scrape + notification cron jobs.
CRON_PATH="/etc/cron.d/wueh"
if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  TMP_CRON="$(mktemp)"
  sed -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__APP_USER__|$(id -un)|g" \
    "$APP_DIR/deploy/wueh.cron" > "$TMP_CRON"
  chmod 644 "$TMP_CRON"
  sudo install -m 644 -o root -g root "$TMP_CRON" "$CRON_PATH"
  rm -f "$TMP_CRON"
  if command -v restorecon >/dev/null 2>&1; then
    sudo restorecon -v "$CRON_PATH" >/dev/null 2>&1 || true
  fi
  if command -v systemctl >/dev/null 2>&1; then
    sudo systemctl enable --now crond >/dev/null 2>&1 || true
  fi
  echo "Installed cron schedule: $CRON_PATH"
else
  echo "Warning: could not install per-user cron without passwordless sudo" >&2
fi

# Wait for the app to come up and verify health locally.
for i in $(seq 1 30); do
  if curl -fsS --max-time 2 http://127.0.0.1/api/health >/dev/null 2>&1; then
    echo "Deploy OK: http://127.0.0.1/api/health"
    exit 0
  fi
  sleep 1
done

echo "Deployment started the service but health check failed." >&2
sudo systemctl --no-pager --lines=30 status wueh.service >&2 || true
exit 1
