#!/bin/bash
# Per-user job lookup + distribution cron wrapper.
set -e
cd "$(dirname "$0")"
mkdir -p ./data
exec >> ./data/user_cron.log 2>&1

source .venv/bin/activate

# Load API keys / SECRET_KEY for enrichment helpers
set -a
[ -f .env ] && source .env
set +a

python user_cron.py "$@"
