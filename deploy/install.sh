#!/usr/bin/env bash
# One-shot setup for a fresh Ubuntu/Debian VPS (Hostinger or any other).
# Run as root:   bash install.sh
# It installs Docker, gets the code from GitHub, and starts the app + https.
set -euo pipefail

REPO="${REPO:-https://github.com/nomanayubb/TCSBARKAT.git}"
DIR="${DIR:-/opt/tcsbarkat}"

if [ "$(id -u)" -ne 0 ]; then echo "Run as root (sudo bash install.sh)"; exit 1; fi

if ! command -v docker >/dev/null 2>&1; then
  echo ">> installing Docker"
  curl -fsSL https://get.docker.com | sh
fi
command -v git >/dev/null 2>&1 || { apt-get update -y && apt-get install -y git; }

if [ -d "$DIR/.git" ]; then
  echo ">> code already there, updating"
  git -C "$DIR" pull --ff-only
else
  echo ">> getting the code"
  git clone "$REPO" "$DIR"
fi
cd "$DIR"

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo
  echo "============================================================"
  echo " .env created at $DIR/.env"
  echo " Fill it with the same values you have on Render, then run:"
  echo "     cd $DIR && bash deploy/update.sh"
  echo "============================================================"
  exit 0
fi

bash deploy/update.sh
