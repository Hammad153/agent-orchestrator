#!/usr/bin/env bash
set -euo pipefail

if [ ! -f .env ]; then
  echo "Copy .env.example to .env and add your TELEGRAM_BOT_TOKEN, then re-run."
  exit 1
fi

# shellcheck disable=SC1091
set -a
. .env
set +a

.venv/bin/python3 dashboard.py
