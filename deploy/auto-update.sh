#!/usr/bin/env bash
# Optional: makes the VPS update itself like Render did on every push to GitHub.
# Run once as root:  bash deploy/auto-update.sh
# It checks GitHub every 5 minutes and only rebuilds when there is a new commit.
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cat > /usr/local/bin/tcsbarkat-autoupdate <<EOF
#!/usr/bin/env bash
cd "$DIR"
git fetch -q origin
if [ "\$(git rev-parse HEAD)" != "\$(git rev-parse @{u})" ]; then
  bash deploy/update.sh >> /var/log/tcsbarkat-update.log 2>&1
fi
EOF
chmod +x /usr/local/bin/tcsbarkat-autoupdate
( crontab -l 2>/dev/null | grep -v tcsbarkat-autoupdate; echo "*/5 * * * * /usr/local/bin/tcsbarkat-autoupdate" ) | crontab -
echo "Auto-update on: checks GitHub every 5 minutes (log: /var/log/tcsbarkat-update.log)"
