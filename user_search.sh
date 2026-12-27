#!/bin/bash
# Manual full-source rotation batch runner (also used by notify_cron.sh via Python directly).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data
exec >> ./data/user_search.log 2>&1

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

BATCH_SIZE="${SEARCH_ROTATION_BATCH_SIZE:-8}"
TIMEOUT="${SEARCH_ROTATION_TIMEOUT:-2400}"
RC=0
python user_search.py --rotation --batch-size "$BATCH_SIZE" --timeout "$TIMEOUT" "$@" || RC=$?
# Send any eligible notifications after the batch.
python whatsapp_notify.py >> ./data/whatsapp.log 2>&1 || true
exit "$RC"
