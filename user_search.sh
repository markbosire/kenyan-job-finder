#!/bin/bash
# Full-source per-user scrape runner (one isolated scrape per user, parallel).
set -e
cd "$(dirname "$0")"
mkdir -p ./data
exec >> ./data/user_search.log 2>&1

source .venv/bin/activate

set -a
[ -f .env ] && source .env
set +a

python user_search.py "$@"
