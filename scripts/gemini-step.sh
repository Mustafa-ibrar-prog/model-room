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
# What can be published (Moose, 2026-12-18):
#   * finished, or skipped normally          -> exit 0; the new ledger lines are scanned and published.
#   * an ordinary Python error in grade or   -> a warning, exit 0: the COMPLETE decisions/grades written before the
#     decide (not a timeout)                    error are published, as before (each ledger line is written whole).
#   * stopped at the hard stop, or killed    -> exit 1: every unpublished ledger change this step made is discarded
#     after ignoring the stop                   (git checkout + clean of the ledger directory); nothing is published.
#   * any new or changed ledger file that is -> treated like a stop: discarded, exit 1. So a partial or malformed
#     not whole JSON lines                      line can never be published, whatever happened.
#   * cancelled by the runner                -> the step does not succeed, so nothing from it is published (the decision
#                                               scan and publish require this step to succeed); the next refresh starts
#                                               from a clean checkout.
set -u

JOB_LIMIT_MIN=${JOB_LIMIT_MIN:-45}
RESERVE_MIN=${RESERVE_MIN:-8}
SOFT_MARGIN_S=${SOFT_MARGIN_S:-60}
KILL_AFTER_S=${KILL_AFTER_S:-10}
MIN_DECIDE_S=${MIN_DECIDE_S:-180}
LEDGER=${MODELROOM_LEDGER_DIR:-preview-ledger}
PYTHON=${PYTHON:-python}
CHECK_PYTHON=${CHECK_PYTHON:-python3}

LG=$( { [ "${NBA_OK:-}" = 1 ] && echo nba; [ "${NFL_OK:-}" = 1 ] && echo nfl; } | paste -sd, -)
[ -n "$LG" ] || { echo "no league data ready: Gemini step skipped"; exit 0; }

hard=$(( ${DEPLOY_STARTED_AT:-$(date +%s)} + (JOB_LIMIT_MIN - RESERVE_MIN) * 60 ))
export MODELROOM_GEMINI_DEADLINE=$(( hard - SOFT_MARGIN_S ))
echo "Gemini hard stop: $(date -u -d "@$hard" +%H:%M:%SZ) ($(( hard - $(date +%s) ))s from now); requests stop ${SOFT_MARGIN_S}s before it"

discard() {  # every unpublished ledger change this step made: tracked files back to the published state, new ones removed
  git checkout -q -- "$LEDGER" 2>/dev/null || true          # tracked ledger files back to the published state
  git clean -fdq -- "$LEDGER" 2>/dev/null || true           # and any new ledger file removed
}

stopped() {  # stopped <what>: report, discard what the stopped command may have half-written, fail the step
  echo "::error::Gemini $1 was stopped at the time limit; nothing from this step is published this refresh"
  discard
  exit 1
}

finish() {  # every new or changed ledger file must be whole JSON lines before anything is published
  local files bad
  files=$(git ls-files -m -o --exclude-standard -- "$LEDGER" 2>/dev/null | grep '\.jsonl$' || true)
  if [ -n "$files" ]; then
    if ! bad=$(printf '%s\n' "$files" | "$CHECK_PYTHON" -c '
import json, sys
bad = []
for p in filter(None, (l.strip() for l in sys.stdin)):
    data = open(p, "rb").read()
    ok = not data or data.endswith(b"\n")
    for line in data.splitlines():
        try:
            ok = ok and isinstance(json.loads(line), dict)
        except ValueError:
            ok = False
    if not ok:
        bad.append(p)
print(" ".join(bad))
sys.exit(1 if bad else 0)'); then
      echo "::error::Gemini left a partial or malformed ledger line (${bad:-check failed}); nothing from this step is published this refresh"
      discard
      exit 1
    fi
  fi
  exit 0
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
  125) finish ;;                                            # past the limit before it began: nothing written
  *) echo "::warning::Gemini grading did not finish (exit $rc)" ;;
esac

if [ $(( MODELROOM_GEMINI_DEADLINE - $(date +%s) )) -lt "$MIN_DECIDE_S" ]; then
  echo "::warning::Gemini decisions skipped this refresh: less than ${MIN_DECIDE_S}s left before the deadline"
  finish
fi
bounded decisions "$PYTHON" -m modelroom.gemini decide --league "$LG"
rc=$?
case $rc in
  0) ;;
  124|137) stopped decisions ;;
  125) finish ;;
  *) echo "::warning::Gemini decisions not made this refresh (exit $rc)" ;;
esac
finish
