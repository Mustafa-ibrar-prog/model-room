#!/usr/bin/env bash
# Gemini grading and decisions inside the refresh's time budget (TEST, 2026-12-18). Run from modeling/ by the
# "Gemini decisions and grading" step of .github/workflows/preview.yml, after the projections are already published.
#
#   hard stop   DEPLOY_STARTED_AT + (JOB_LIMIT_MIN - RESERVE_MIN) minutes: what is left of the job after it is kept for
#               the decision scan, the decisions publish and the always-run steps (heartbeat stop, scheduler report).
#               `grade` and `decide` each run under `timeout` to it; nothing of theirs can run past it.
#   soft stop   MODELROOM_GEMINI_DEADLINE = hard stop - SOFT_MARGIN_S: no Gemini request starts after it and every
#               request ends by it (modelroom/gemini/client.py), so `decide` normally finishes, and writes its results,
#               before the hard stop.
#
# Exit status: 0 when grading and decisions finished or were skipped normally (a Python error is only a warning, as
# before: every ledger append is written whole). 1 when either was stopped by the hard stop: the step then fails, the
# workflow publishes nothing from it (the decisions publish requires this step to succeed), and the ledger changes
# it left behind are discarded here so no partly written file can be picked up.
set -u

JOB_LIMIT_MIN=${JOB_LIMIT_MIN:-45}
RESERVE_MIN=${RESERVE_MIN:-8}
SOFT_MARGIN_S=${SOFT_MARGIN_S:-60}
KILL_AFTER_S=${KILL_AFTER_S:-10}
MIN_DECIDE_S=${MIN_DECIDE_S:-180}
LEDGER=${MODELROOM_LEDGER_DIR:-preview-ledger}
PYTHON=${PYTHON:-python}

LG=$( { [ "${NBA_OK:-}" = 1 ] && echo nba; [ "${NFL_OK:-}" = 1 ] && echo nfl; } | paste -sd, -)
[ -n "$LG" ] || { echo "no league data ready: Gemini step skipped"; exit 0; }

hard=$(( ${DEPLOY_STARTED_AT:-$(date +%s)} + (JOB_LIMIT_MIN - RESERVE_MIN) * 60 ))
export MODELROOM_GEMINI_DEADLINE=$(( hard - SOFT_MARGIN_S ))
echo "Gemini hard stop: $(date -u -d "@$hard" +%H:%M:%SZ) ($(( hard - $(date +%s) ))s from now); requests stop ${SOFT_MARGIN_S}s before it"

stopped() {  # stopped <what>: report, discard what the stopped command may have half-written, fail the step
  echo "::error::Gemini $1 was stopped at the time limit; nothing from this step is published this refresh"
  git checkout -q -- "$LEDGER" 2>/dev/null || true          # tracked ledger files back to the published state
  git clean -fdq -- "$LEDGER" 2>/dev/null || true           # and any new ledger file removed
  exit 1
}

bounded() {  # bounded <what> <command...>: run it under timeout to the hard stop; returns its status (124/137 = stopped)
  local what=$1 left
  shift
  left=$(( hard - $(date +%s) ))
  if [ "$left" -le 0 ]; then
    echo "::warning::Gemini $what not started: the time limit has passed"
    return 125
  fi
  timeout --kill-after="$KILL_AFTER_S" "$left" "$@"
}

bounded grading "$PYTHON" -m modelroom.gemini grade --league "$LG"
rc=$?
case $rc in
  0) ;;
  124|137) stopped grading ;;
  125) exit 0 ;;                                            # past the limit before it began: nothing written
  *) echo "::warning::Gemini grading did not finish (exit $rc)" ;;
esac

if [ $(( MODELROOM_GEMINI_DEADLINE - $(date +%s) )) -lt "$MIN_DECIDE_S" ]; then
  echo "::warning::Gemini decisions skipped this refresh: less than ${MIN_DECIDE_S}s left before the deadline"
  exit 0
fi
bounded decisions "$PYTHON" -m modelroom.gemini decide --league "$LG"
rc=$?
case $rc in
  0) ;;
  124|137) stopped decisions ;;
  125) exit 0 ;;
  *) echo "::warning::Gemini decisions not made this refresh (exit $rc)" ;;
esac
exit 0
