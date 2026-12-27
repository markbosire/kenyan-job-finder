#!/bin/bash
# Separate WhatsApp alert cron. Runs independently of job updates and only sends
# what each user's profile settings allow: whatsapp_phone, alert_frequency
# (on_post / hourly / every_2h / every_6h / twice_daily / daily), alert_levels,
# alerts_started_at and the applied/ignored/sent exclusions in whatsapp_notify.py.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

exec 8>"${TMPDIR:-/tmp}/wueh_whatsapp_cron.lock"
if ! flock -n 8; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) whatsapp_cron: previous alert run still active" >> ./data/whatsapp.log
  exit 0
fi

python whatsapp_notify.py >> ./data/whatsapp.log 2>&1 || true
