#!/bin/bash
# Every 30 minutes: advance the per-user search-title rotation batch (full-source)
# and send eligible WhatsApp job alerts.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

# Avoid overlapping checks when a batch takes longer than the 30-minute slot.
exec 9>"${TMPDIR:-/tmp}/wueh_notify_cron.lock"
if ! flock -n 9; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) notify_cron: previous run still active" >> ./data/notify_cron.log
  exit 0
fi

# Full-source rotation batch for every complete profile. Each profile advances
# through its own desired-titles list (Grace: 8 titles per run; small lists use
# all titles every run). Cursor advances only when the user's run succeeds.
BATCH_SIZE="${SEARCH_ROTATION_BATCH_SIZE:-8}"
TIMEOUT="${SEARCH_ROTATION_TIMEOUT:-2400}"
python user_search.py --rotation --batch-size "$BATCH_SIZE" --timeout "$TIMEOUT" \
  >> ./data/rotation_search.log 2>&1 || true

# Only sends eligible new jobs; safe/no-op when WhatsApp is not paired.
python whatsapp_notify.py >> ./data/whatsapp.log 2>&1 || true
