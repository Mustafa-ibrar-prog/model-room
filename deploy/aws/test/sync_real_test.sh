#!/usr/bin/env bash
# shellcheck disable=SC2034  # rc, first, good are read inside the eval'd check strings
# Real-build test of server/sync.sh (needs network to github.com and npm; about 5 minutes; no AWS).
# Makes a local mirror of the public preview branch, then adds commits to it and checks how the sync reacts:
#   first deploy (build + health check), no change, data-only change (no rebuild), code change (rebuild),
#   broken build (old release kept), pin (code deploy paused, data still updates).
# Runs as the current user with no settings file; nothing outside a temp folder is changed.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"; SYNC="$HERE/../server/sync.sh"
T="${SYNC_TEST_DIR:-$(mktemp -d)}"; mkdir -p "$T"; echo "test dir: $T"
pass=0; fail=0
check() { if eval "$2"; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); tail -5 "$T/srv/state/deploy.log" 2>/dev/null | sed 's/^/      | /'; fi; }
sync() { local s; s=$(date +%s); MODELROOM_ROOT="$T/srv" MODELROOM_REPO_URL="file://$T/origin.git" MODELROOM_RUN_AS='' MODELROOM_RESTART_CMD=true \
  MODELROOM_ENV_FILE="$T/none" bash "$SYNC" > "$T/out" 2>&1; rc=$?; secs=$(( $(date +%s) - s )); }
commit() {  # $1 = message; working copy changes already made
  ( cd "$T/work" && git add -A -f && git -c user.name=test -c user.email=test@example.invalid commit -qm "$1" && git push -q origin HEAD:preview ); }
cur() { basename "$(readlink -f "$T/srv/current")"; }

if [ ! -d "$T/origin.git" ]; then
  # Small local stand-in for GitHub: the real preview tree minus the ledgers (which the server never downloads).
  git clone -q --filter=blob:none --no-checkout --single-branch --branch preview https://github.com/Mustafa-ibrar-prog/model-room.git "$T/src"
  git -C "$T/src" sparse-checkout set --no-cone '/*' '!/modeling/preview-ledger/' && git -C "$T/src" checkout -q preview
  mkdir -p "$T/work" && git -C "$T/src" archive preview -- . ':(exclude)modeling/preview-ledger' | tar -xf - -C "$T/work"
  git init -q -b preview "$T/work" && ( cd "$T/work" && git add -A -f && git -c user.name=test -c user.email=test@example.invalid commit -qm "preview minus ledgers" )
  git clone -q --bare "$T/work" "$T/origin.git" && git -C "$T/origin.git" config uploadpack.allowFilter true
  git -C "$T/work" remote add origin "$T/origin.git"
fi

sync; check "first deploy: built, health-checked, live (${secs}s)" '[ $rc = 0 ] && grep -q "deployed" "$T/srv/state/deploy.log" && [ -L "$T/srv/current" ]'
check "only the needed files were checked out (no ledgers)" '[ ! -d "$T/srv/repo/modeling/preview-ledger" ] && [ -s "$T/srv/repo/modeling/data/published/nba.json" ]'
first="$(cur)"
sync; check "no change: exits fast, nothing rebuilt (${secs}s)" '[ $rc = 0 ] && [ $secs -le 5 ] && [ "$(cur)" = "$first" ]'

python3 - "$T/work/modeling/data/published/nba.json" <<'P'
import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["sync_test_marker"]="data-only"; json.dump(d,open(p,"w"))
P
commit "test: data-only change"
sync; check "data-only change: swapped without rebuild (${secs}s)" '[ $rc = 0 ] && [ $secs -le 10 ] && [ "$(cur)" = "$first" ] &&
  grep -q sync_test_marker "$T/srv/data/current/modeling/data/published/nba.json"'

echo "<!-- sync test -->" >> "$T/work/README.md"; commit "test: code change"
sync; check "code change: rebuilt and switched (${secs}s)" '[ $rc = 0 ] && [ "$(cur)" != "$first" ] && [ "$(cat "$T/srv/state/previous")" = "$T/srv/releases/$first" ]'
good="$(cur)"

f="$(grep -rl "export default" "$T/work/src/app/page.tsx")"; echo "this is not valid tsx {{{" >> "$f"; commit "test: broken build"
sync; check "broken build: old release kept and still live" '[ $rc = 0 ] && grep -q "build FAILED" "$T/srv/state/deploy.log" && [ "$(cur)" = "$good" ]'
sync; check "broken build is not retried every 2 minutes" '[ $secs -le 5 ]'

( cd "$T/work" && git checkout -q HEAD~1 -- src/app/page.tsx ); echo "<!-- new code while pinned -->" >> "$T/work/README.md"
touch "$T/srv/state/pin"; commit "test: new code while pinned"
python3 - "$T/work/modeling/data/published/nba.json" <<'P'
import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["sync_test_marker"]="pinned-data"; json.dump(d,open(p,"w"))
P
commit "test: data while pinned"
sync; check "pinned: code not deployed, data still updated" '[ $rc = 0 ] && [ "$(cur)" = "$good" ] && grep -q pinned-data "$T/srv/data/current/modeling/data/published/nba.json" && grep -q "pinned" "$T/srv/state/deploy.log"'
check "tidy keeps at most 3 releases" '[ "$(find "$T/srv/releases" -mindepth 1 -maxdepth 1 -type d | wc -l)" -le 3 ]'

echo "passed $pass, failed $fail"; [ "$fail" = 0 ]
