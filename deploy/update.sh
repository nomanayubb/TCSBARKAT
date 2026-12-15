#!/usr/bin/env bash
# Pull the latest code from GitHub and restart. Same job Render did on every push.
# Data in ./data (processed orders, booked CNs) is kept.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || { echo ".env missing: copy .env.example to .env and fill it first"; exit 1; }
git pull --ff-only || true
mkdir -p data
docker compose up -d --build
docker image prune -f >/dev/null 2>&1 || true

echo
docker compose ps
echo
echo "Check:  curl http://127.0.0.1:8000/health   (on this server), then <APP_BASE_URL>/health from outside"
