#!/bin/bash
# Frequency-specific WhatsApp alert runner.
# Usage: bash whatsapp_cron.sh <on_post|hourly|every_2h|every_6h|twice_daily|daily>
# Only processes users whose profile alert_frequency matches the scheduled mode;
# whatsapp_notify.py still enforces alert_levels, phone, baseline and exclusions.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p ./data

FREQ="${1:-on_post}"
case "$FREQ" in
  on_post|hourly|every_2h|every_6h|twice_daily|daily) ;;
  *)
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) whatsapp_cron: invalid frequency '$FREQ'" >> ./data/whatsapp.log
    exit 1
    ;;
esac

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

exec 8>"${TMPDIR:-/tmp}/wueh_whatsapp_${FREQ}.lock"
if ! flock -n 8; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) whatsapp_cron[$FREQ]: previous run still active" >> ./data/whatsapp.log
  exit 0
fi

python whatsapp_notify.py --frequency "$FREQ" >> ./data/whatsapp.log 2>&1 || true
