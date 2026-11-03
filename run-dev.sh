#!/usr/bin/env bash
# Local development runner (no Docker).
# Loads .env, installs deps into a venv, and starts uvicorn with autoreload.
#
#   ./run-dev.sh
#
# For production, use Docker (see README). This is just for working on the Mac.

set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "No .env found. Copy .env.example to .env and fill it in:"
  echo "    cp .env.example .env"
  exit 1
fi

# Create venv on first run
if [ ! -d .venv ]; then
  echo ">> Creating virtual environment…"
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

echo ">> Installing dependencies…"
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

# Read .env the way Docker Compose does (KEY=value, spaces allowed, no shell evaluation).
# It must NOT be `source`d: an unquoted value with spaces, e.g. APP_NAME=Plex Unavailable Manager,
# would be executed as a command. uvicorn loads it with python-dotenv via --env-file.
env_get() { python3 -c 'import sys; from dotenv import dotenv_values; print(dotenv_values(".env").get(sys.argv[1]) or "")' "$1"; }

PORT="$(env_get PORT)"
PORT="${PORT:-8080}"

# Dev-only overrides (shell exports win over .env): keep the audit log in ./config, because the
# Docker path /config does not exist on the Mac.
mkdir -p config
export AUDIT_DB="${DEV_AUDIT_DB:-$PWD/config/audit.db}"

echo ">> Starting on http://localhost:${PORT}  (Ctrl+C to stop)"
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" --reload --env-file .env
