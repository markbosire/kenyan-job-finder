#!/bin/bash
# Every 30 minutes: advance the per-user search-title rotation batch using all
# sources. This script ONLY updates jobs/feeds; WhatsApp alerts run on their own
# cron (whatsapp_cron.sh) respecting each user's alert settings.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

# Same lock name as the legacy combined cron so an in-flight batch is never
# doubled when the schedule is migrated.
exec 9>"${TMPDIR:-/tmp}/wueh_notify_cron.lock"
if ! flock -n 9; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) job_cron: previous run still active" >> ./data/notify_cron.log
  exit 0
fi

# Full-source rotation batch for every complete profile. Grace advances 8
# titles per run (27 runs to cover all 209); small profiles use all titles each run.
BATCH_SIZE="${SEARCH_ROTATION_BATCH_SIZE:-8}"
TIMEOUT="${SEARCH_ROTATION_TIMEOUT:-2400}"
python user_search.py --rotation --batch-size "$BATCH_SIZE" --timeout "$TIMEOUT" \
  >> ./data/rotation_search.log 2>&1 || true
