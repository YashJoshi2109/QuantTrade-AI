#!/usr/bin/env bash
# The one command the owner runs on a workstation (or temporary compute) to run or resume the
# research backfill. Never run it on the production host.
#
#   cd backend && scripts/research_backfill.sh [any 'python -m data.backfill run' option]
#
# Examples
#   scripts/research_backfill.sh                          all stages, until done or stopped (Ctrl-C is safe)
#   scripts/research_backfill.sh --max-minutes 120        stop after two hours; run again to resume
#   scripts/research_backfill.sh --stage raw_bars         one stage only (it refuses without its prerequisites)
#
# What it does, in order:
#   1. python -m data.research_db check     settings and refusals, no connection
#   2. python -m data.research_db create    every research table, idempotent (creates nothing the second time)
#   3. python -m data.backfill run "$@"     the plan, resumable; stops cleanly on Ctrl-C, SIGTERM, the
#                                           pause switch (python -m data.backfill pause) or the pause file
#   4. python -m data.backfill status       progress, estimates, parked units
#
# Needs in the environment (or backend/.env for the vendor keys):
#   RESEARCH_DATABASE_URL                 the research database, as quanttrade_research_rw (never the master user)
#   RESEARCH_DB_CREDENTIALS_SECRET_ID     optional: a secret holding that role's {"username","password"}
#   ALPACA_API_KEY, ALPACA_SECRET_KEY     market data (Basic plan: 200 calls/min; the job uses 180)
#   EDGAR_USER_AGENT                      "Name contact@example.com", required by SEC fair access
#   OPENFIGI_API_KEY                      optional: 250 instead of 25 requests/min
#   RESEARCH_BACKFILL_DATA_DIR            recommended: a directory OUTSIDE the checkout for the 13(f) lists,
#                                         OpenFIGI answers and raw SEC files (vendor data never goes in git)
#   RESEARCH_BACKFILL_ONLY_CUSIPS         optional: a pilot on a few CUSIPs (list or @file)
# Settings: backend/data/research_db/config.py (connection) and backend/data/backfill/config.py (job).
#
# After the backfill (zone 06, then zone 07; both offline, both on the research database):
#   python -m ml.pit_dataset build --every 5          pins a snapshot, builds and stores a dataset manifest
#   python -m ml.research_eval run --snapshot-db "$RESEARCH_DATABASE_URL" --manifest-hash <hash> --out <dir>
# Build from a clean checkout of a commit: a dirty tree fails the reproducible_code gate.
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ "${APP_ENV:-}" == "production" ]]; then
  echo "REFUSED: APP_ENV=production. The research backfill runs on a workstation or temporary compute, never on the production host." >&2
  exit 2
fi
if [[ -z "${RESEARCH_DATABASE_URL:-}" ]]; then
  echo "REFUSED: RESEARCH_DATABASE_URL is not set (there is no fallback to DATABASE_URL)." >&2
  exit 2
fi

PY="${PYTHON:-python}"
"$PY" -m data.research_db check
"$PY" -m data.research_db create
status=0
"$PY" -m data.backfill run "$@" || status=$?
"$PY" -m data.backfill status
exit "$status"
