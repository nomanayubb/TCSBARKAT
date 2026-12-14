#!/usr/bin/env bash
# Copies the small state files (./data) and .env into a dated archive. Keeps the last 14.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p backups
tar czf "backups/tcsbarkat-$(date +%F).tgz" data .env
ls -1t backups/*.tgz | tail -n +15 | xargs -r rm -f
echo "backup done: backups/tcsbarkat-$(date +%F).tgz"
