#!/bin/bash
set -e
cd "$(dirname "$0")"
source .venv/bin/activate

# Load API keys / SECRET_KEY for the pipeline and web server
set -a
[ -f .env ] && source .env
set +a

python run.py --days 30 >> ./data/cron.log 2>&1

# Lightweight non-LLM pool cleanup (query relevance + duplicates/reposts)
python maintenance.py --prune-irrelevant >> ./data/cron.log 2>&1 || true
python maintenance.py --dedupe >> ./data/cron.log 2>&1 || true
python maintenance.py --resolve-links >> ./data/cron.log 2>&1 || true
python maintenance.py --detect-methods >> ./data/cron.log 2>&1 || true
# WhatsApp alerts are sent separately via whatsapp_cron.sh using each user's settings.

pgrep -f "api.py.*9090" > /dev/null || \
  nohup python api.py --port 9090 >> ./data/api.log 2>&1 &
