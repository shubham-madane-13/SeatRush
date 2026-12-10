#!/usr/bin/env bash
# Start the server in the given mode, run the load test, stop the server.
#   scripts/run_loadtest.sh naive|atomic|full [extra loadtest args]
# naive  -> you should see duplicate bookings (the bug is real)
# atomic -> zero duplicates (but no queue / rate limit)
# full   -> zero duplicates, plus fair ordering
set -euo pipefail
cd "$(dirname "$0")/.."
MODE="${1:-full}"; shift || true
PY=.venv/bin/python
scripts/services.sh start >/dev/null
SEATRUSH_MODE="$MODE" SEATRUSH_ADMIN=1 HOLD_TTL_SECONDS="${HOLD_TTL_SECONDS:-4}" NAIVE_DELAY_MS="${NAIVE_DELAY_MS:-25}" \
  $PY -m uvicorn app.main:app --port 8000 --log-level warning > .data/server.log 2>&1 &
SRV=$!
trap 'kill $SRV 2>/dev/null || true' EXIT
for _ in $(seq 50); do curl -sf localhost:8000/health >/dev/null && break; sleep 0.2; done
$PY loadtest/loadtest.py "$@"
