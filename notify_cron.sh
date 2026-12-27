#!/bin/bash
# Fast per-user job check + WhatsApp alert sender. Scheduled every 30 minutes.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

# Avoid overlapping checks when a lookup/sender run takes longer than 30 min.
exec 9>"${TMPDIR:-/tmp}/wueh_notify_cron.lock"
if ! flock -n 9; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) notify_cron: previous run still active" >> ./data/notify_cron.log
  exit 0
fi

# Lightweight per-user lookup (MyJobMag + BrighterMonday) and feed refresh.
python user_cron.py >> ./data/cron_check.log 2>&1 || true

# Only sends eligible new jobs; safe/no-op when WhatsApp is not paired.
python whatsapp_notify.py >> ./data/whatsapp.log 2>&1 || true
