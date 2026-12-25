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

# Wait for the app to come up and verify health locally.
for i in $(seq 1 30); do
  if curl -fsS --max-time 2 http://127.0.0.1:8080/api/health >/dev/null 2>&1; then
    echo "Deploy OK: http://127.0.0.1:8080/api/health"
    exit 0
  fi
  sleep 1
done

echo "Deployment started the service but health check failed." >&2
sudo systemctl --no-pager --lines=30 status wueh.service >&2 || true
exit 1
