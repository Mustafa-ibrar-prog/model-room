#!/usr/bin/env bash
# Scheduler lease heartbeat (TEST, 2026-12-15; supabase/test-only/lease_heartbeat).
#
# The TEST scheduler gives every dispatch a 15-minute lease; a normal refresh takes about 20 minutes, so the lease
# used to lapse and a second run was started (it then found nothing to do). When the scheduler sends a per-dispatch
# lease token (workflow input `lease`, only with private.app_settings lease_heartbeat = 'on'), this keeps THAT
# dispatch's lease alive while the refresh works:
#
#   bash scripts/scheduler-heartbeat.sh start   claim the lease of the dispatch that started this run, then renew it in
#                                               the background: now, then every 5 minutes, at most 9 times. Stops at
#                                               the first refusal (the run reported, a newer dispatch, 45 minutes...);
#                                               a failed database call only skips that renewal.
#   bash scripts/scheduler-heartbeat.sh stop    stop the background renewals, print their log, release the claim.
#
# It never fails the refresh: every path exits 0. No token, no database, no psql, no lease functions (main,
# production) or a refused claim all mean "do nothing", which is exactly the behaviour before the heartbeat.
# Inputs (environment): LEASE_TOKEN, RUN_ID (github.run_id), RUN_ATTEMPT (github.run_attempt); database URL from
# MODELROOM_ODDS_DB_URL (scripts/odds-store-connect.sh) or SUPABASE_DB_URL. The URL is never printed.
set -u
say() { echo "lease heartbeat: $1"; }

MODE="${1:-}"
DIR="${HEARTBEAT_DIR:-${RUNNER_TEMP:-/tmp}}"
PIDF="$DIR/lease-heartbeat.pid"
LOGF="$DIR/lease-heartbeat.log"
INTERVAL="${HEARTBEAT_INTERVAL:-300}"
MAX_TICKS=9
export HB_URL="${MODELROOM_ODDS_DB_URL:-${SUPABASE_DB_URL:-}}"
export HB_TOKEN="${LEASE_TOKEN:-}" HB_RUN="${RUN_ID:-${GITHUB_RUN_ID:-}}" HB_ATTEMPT="${RUN_ATTEMPT:-${GITHUB_RUN_ATTEMPT:-1}}"

# One lease function call. Values travel as psql variables (quoted by psql itself), never inside the SQL text.
call() {
  case "$1" in claim_lease|renew_lease|release_lease) ;; *) echo "unknown function"; return 1;; esac
  PGCONNECT_TIMEOUT=10 PGOPTIONS="-c statement_timeout=5000" psql "$HB_URL" -v ON_ERROR_STOP=1 \
    -v tok="$HB_TOKEN" -v run="$HB_RUN" -v att="$HB_ATTEMPT" -qtAX 2>&1 <<SQL
select scheduler.$1(:'tok'::uuid, :'run'::bigint, :'att'::integer);
SQL
}

ready() {  # ready <quiet>: token, run id, database and the lease functions all present
  [ -n "$HB_TOKEN" ] || { [ "${1:-}" = quiet ] || say "no lease token (not started by the TEST scheduler with the heartbeat on): nothing to do"; return 1; }
  [[ "$HB_TOKEN" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] \
    || { say "the lease token is not a UUID: nothing to do"; return 1; }
  [[ "$HB_RUN" =~ ^[0-9]+$ && "$HB_ATTEMPT" =~ ^[0-9]+$ ]] || { say "no run id: nothing to do"; return 1; }
  [ -n "$HB_URL" ] || { say "no database URL: nothing to do (the scheduler's 15-minute lease applies)"; return 1; }
  command -v psql >/dev/null || { say "psql not available: nothing to do"; return 1; }
  local have
  have=$(PGCONNECT_TIMEOUT=10 psql "$HB_URL" -qtAX -c "select to_regprocedure('scheduler.claim_lease(uuid, bigint, integer)') is not null" 2>/dev/null)
  [ "$have" = t ] || { say "the lease functions are not installed here: nothing to do"; return 1; }
}

case "$MODE" in
  start)
    ready || exit 0
    r=$(call claim_lease) || { say "claim failed (${r}); refreshing without a lease"; exit 0; }
    say "claim: $r"
    case "$r" in claimed*) ;; *) exit 0 ;; esac
    mkdir -p "$DIR"
    # Its own session (setsid), output to a file and stdin from /dev/null: the step ends at once, the loop keeps
    # running in later steps until `stop`, or until the runner's end-of-job cleanup stops it.
    if command -v setsid >/dev/null; then setsid nohup bash "$0" _loop > "$LOGF" 2>&1 < /dev/null &
    else nohup bash "$0" _loop > "$LOGF" 2>&1 < /dev/null &
    fi
    echo $! > "$PIDF"
    say "renewing in the background every ${INTERVAL}s, at most $MAX_TICKS times (pid $(cat "$PIDF"))"
    exit 0 ;;

  _loop)
    trap 'echo "$(date -u +%FT%TZ) stopped"; exit 0' TERM INT
    i=0
    while [ "$i" -lt "$MAX_TICKS" ]; do
      r=$(call renew_lease) || r="database call failed, trying again at the next tick: $r"
      echo "$(date -u +%FT%TZ) renew $((i + 1)): $r"
      # A refusal is final (reported, superseded, lifetime reached...). A failed call is not: a short database
      # outage only skips one renewal; a long one lets the lease lapse, which is the behaviour before the heartbeat.
      case "$r" in renewed*|database\ call\ failed*) ;; *) echo "$(date -u +%FT%TZ) stopping: $r"; exit 0 ;; esac
      i=$((i + 1))
      [ "$i" -lt "$MAX_TICKS" ] || break
      sleep "$INTERVAL" & wait $!
    done
    echo "$(date -u +%FT%TZ) stopping: $MAX_TICKS renewals made"
    exit 0 ;;

  stop)
    if [ -f "$PIDF" ]; then
      pid=$(cat "$PIDF")
      if kill -0 "$pid" 2>/dev/null; then
        kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
        for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
        say "stopped the background renewals (pid $pid)"
      else
        say "the background renewals had already ended"
      fi
      rm -f "$PIDF"
    fi
    if [ -f "$LOGF" ]; then
      say "$(grep -c ': renewed' "$LOGF") renewal(s); log:"
      sed 's/^/  /' "$LOGF"
    fi
    ready quiet || exit 0
    r=$(call release_lease) || r="release failed: $r"
    say "release: $r"
    exit 0 ;;

  *) say "usage: scheduler-heartbeat.sh start|stop"; exit 0 ;;
esac
