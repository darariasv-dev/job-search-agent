#!/bin/bash
# Jobs — double-click to open the local job board at http://127.0.0.1:8000/feed
#
# Make a Desktop alias instead of copying this file (a copy would lose the repo path):
#   ln -s "$PWD/Jobs.command" ~/Desktop/Jobs.command
#
# The server binds 127.0.0.1 ONLY — nothing outside this Mac can reach it. Never widen the
# bind address to all interfaces without adding auth first.
set -u
cd "$(dirname "$0")" || exit 1
mkdir -p data/pipeline

if [ -f .venv/bin/activate ]; then
  # shellcheck disable=SC1091
  source .venv/bin/activate
fi

URL="http://127.0.0.1:8000/feed"

if ! curl -s -o /dev/null "$URL"; then
  echo "Starting Jobs server on 127.0.0.1:8000 ..."
  nohup .venv/bin/uvicorn app.web.main:app --host 127.0.0.1 --port 8000 >> data/pipeline/uvicorn.log 2>&1 &
  for _ in $(seq 1 30); do
    if curl -s -o /dev/null "$URL"; then break; fi
    sleep 0.5
  done
fi

if curl -s -o /dev/null "$URL"; then
  open "$URL"
else
  echo "Server did not come up within 15s — see data/pipeline/uvicorn.log"
  exit 1
fi
