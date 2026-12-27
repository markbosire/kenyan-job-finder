#!/bin/bash
# Full-source per-user scrape runner (one isolated scrape per user, parallel).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data
exec >> ./data/user_search.log 2>&1

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

RC=0
python user_search.py "$@" || RC=$?
# The WhatsApp sender runs after every cron check (only when criteria match).
python whatsapp_notify.py >> ./data/whatsapp.log 2>&1 || true
exit "$RC"
