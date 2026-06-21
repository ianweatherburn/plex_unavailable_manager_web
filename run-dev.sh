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

# Export .env into the environment (handles spaces and quotes via set -a)
set -a
# shellcheck disable=SC1091
source .env
set +a

PORT="${PORT:-8080}"
echo ">> Starting on http://localhost:${PORT}  (Ctrl+C to stop)"
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" --reload
