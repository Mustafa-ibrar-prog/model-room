#!/usr/bin/env bash
# Model Room TEST: follow the public `preview` branch (run by modelroom-sync.timer every 2 minutes, as root).
# - Data-only change (modeling/): new published boards are unpacked to a new folder and switched in one step. No rebuild.
# - Code change (anything outside modeling/): new release is built as the unprivileged `modelroom` user, started on a
#   spare port and health-checked; only a healthy build replaces the running one. A failed build keeps the old release.
# - $R/state/pin present: code deploys are paused (data still updates). Used after a manual rollback.
# GitHub Actions, the models and the schedules are not touched: this only reads the branch they publish to.
# No secrets are printed. Build-time env is limited to public NEXT_PUBLIC_* values and non-secret site flags.
set -euo pipefail
R="${MODELROOM_ROOT:-/srv/modelroom}"
REPO_URL="${MODELROOM_REPO_URL:-https://github.com/Mustafa-ibrar-prog/model-room.git}"
BRANCH="${MODELROOM_BRANCH:-preview}"
ENV_FILE="${MODELROOM_ENV_FILE:-/etc/modelroom/env}"
RUN_AS="${MODELROOM_RUN_AS-modelroom}"                       # "" = current user (offline tests)
RESTART_CMD="${MODELROOM_RESTART_CMD:-systemctl restart modelroom-web}"
PATCH_DIR="${MODELROOM_PATCH_DIR:-$R/bin/next-patch}"
CHECK_PORT="${MODELROOM_CHECK_PORT:-3001}"
HEAP_MB="${MODELROOM_HEAP_MB:-384}"
log() { echo "$(date -Is) $*" >> "$R/state/deploy.log"; echo "$*"; }
as_user() { if [ -n "$RUN_AS" ]; then runuser -u "$RUN_AS" -- "$@"; else "$@"; fi; }

# The candidate server gets the full settings file through systemd (never on a command line, never printed).
# Without systemd (offline tests) it is started directly with only the public build-time values.
start_check() {
  if [ -n "$RUN_AS" ] && command -v systemd-run >/dev/null; then
    # A candidate stopped by the previous sync can stay loaded as "failed", and then systemd refuses to start a new
    # unit with the same name (seen 2026-12-11: every rebuild after the first one stalled here). Clear it first, and
    # --collect makes systemd unload the unit however it ends.
    systemctl stop modelroom-check.service 2>/dev/null || true
    systemctl reset-failed modelroom-check.service 2>/dev/null || true
    systemd-run --quiet --collect --unit=modelroom-check --property=User="$RUN_AS" --property=WorkingDirectory="$rel" \
      --property=EnvironmentFile="$ENV_FILE" --property=MemoryMax=900M \
      --setenv=NODE_ENV=production --setenv=NODE_OPTIONS="--max-old-space-size=$HEAP_MB" \
      --setenv=MODELROOM_PUBLISHED_DIR="$R/data/current/modeling/data/published" \
      /usr/bin/node node_modules/next/dist/bin/next start -H 127.0.0.1 -p "$CHECK_PORT"
    pid=""
  else
    ( cd "$rel" && exec env -i "${benv[@]}" NODE_ENV=production NODE_OPTIONS="--max-old-space-size=$HEAP_MB" \
        MODELROOM_PUBLISHED_DIR="$R/data/current/modeling/data/published" \
        node node_modules/next/dist/bin/next start -H 127.0.0.1 -p "$CHECK_PORT" ) >/dev/null 2>&1 &
    pid=$!
  fi
}
stop_check() {
  if [ -z "$pid" ]; then systemctl stop modelroom-check.service 2>/dev/null || true; systemctl reset-failed modelroom-check.service 2>/dev/null || true
  else kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
}

mkdir -p "$R/state" "$R/releases" "$R/data" "$R/home"; [ -n "$RUN_AS" ] && chown "$RUN_AS:$RUN_AS" "$R/home"
exec 9>"$R/state/sync.lock"; flock -n 9 || exit 0             # never two syncs at once

if [ ! -d "$R/repo/.git" ]; then
  # Blob-less clone + sparse checkout of everything except the ledgers: the ledgers (hundreds of MB) are never
  # downloaded, and checkout fetches the needed files in ONE batch (git archive alone would fetch them one by one).
  git clone -q --filter=blob:none --no-checkout --single-branch --branch "$BRANCH" "$REPO_URL" "$R/repo"
  git -C "$R/repo" sparse-checkout set --no-cone '/*' '!/modeling/preview-ledger/'
fi
cd "$R/repo"
git fetch -q origin "$BRANCH"
new="$(git rev-parse "origin/$BRANCH")"
[ "$new" = "$(cat "$R/state/synced" 2>/dev/null || true)" ] && exit 0
git -c advice.detachedHead=false checkout -q --force --detach "$new"   # batch-downloads only the changed files

# 1. Data
d="$R/data/$new"
if [ ! -d "$d" ]; then
  rm -rf "$d.tmp"; mkdir -p "$d.tmp"
  git archive "$new" modeling/data/published | tar -x -C "$d.tmp"
  [ -s "$d.tmp/modeling/data/published/nba.json" ] || { log "data FAILED $new: no nba.json, old data kept"; rm -rf "$d.tmp"; exit 1; }
  mv "$d.tmp" "$d"
fi
ln -sfn "$d" "$R/data/current.new" && mv -T "$R/data/current.new" "$R/data/current"

# 2. Code (rebuild only when something outside modeling/ changed)
code="$(git ls-tree "$new" | grep -v $'\tmodeling$' | sha256sum | cut -c1-16)"
if [ -e "$R/state/pin" ]; then
  [ "$code" != "$(cat "$R/state/code" 2>/dev/null || true)" ] && log "code change $new not deployed: pinned (rm $R/state/pin to resume)"
elif [ "$code" != "$(cat "$R/state/code" 2>/dev/null || true)" ] && [ "$code" != "$(cat "$R/state/failed" 2>/dev/null || true)" ]; then
  rel="$R/releases/$new"; rm -rf "$rel"; mkdir -p "$rel"
  # shellcheck disable=SC2046
  git archive "$new" $(git ls-tree --name-only "$new" | grep -vx modeling) | tar -x -C "$rel"
  # Next.js security patch (TEST server only; see next-patch/README.md). Refuse to build below 16.4.5.
  patch_ok=yes
  if [ -d "$PATCH_DIR" ]; then
    have="$(cat "$rel/package.json" "$rel/package-lock.json" | sha256sum | cut -d' ' -f1)"
    if [ "$have" = "$(cat "$PATCH_DIR/BASE")" ]; then
      cp "$PATCH_DIR/package.json" "$PATCH_DIR/package-lock.json" "$rel/"; log "applied Next.js 16.4.5 patch to $new"
    else
      pinned="$(sed -nE 's/^ *"next": *"[~^]?([0-9.]+)".*/\1/p' "$rel/package.json" | head -1)"
      if [ "$(printf '%s\n' "16.4.5" "$pinned" | sort -V | head -1)" != "16.4.5" ]; then patch_ok=no; fi
    fi
  fi
  [ -n "$RUN_AS" ] && chown -R "$RUN_AS:$RUN_AS" "$rel"
  # Build-time env: public values only (NEXT_PUBLIC_* are inlined into the browser bundle anyway) + non-secret flags.
  benv=(PATH="$PATH" HOME="${MODELROOM_RUN_HOME:-$R/home}" NEXT_TELEMETRY_DISABLED=1)
  if [ -r "$ENV_FILE" ]; then
    while IFS= read -r line; do
      case "$line" in NEXT_PUBLIC_*=*|VERCEL_ENV=*|VERCEL=*|MODELROOM_ENV=*|APP_URL=*) benv+=("$line");; esac
    done < <(grep -E '^[A-Z][A-Z0-9_]*=' "$ENV_FILE" || true)
  fi
  if [ "$patch_ok" != yes ]; then
    echo "$code" > "$R/state/failed"; log "build REFUSED $new: dependencies changed and Next.js is below 16.4.5; old release kept"
  elif ( cd "$rel" && as_user env -i "${benv[@]}" npm ci --no-audit --no-fund --loglevel=error \
         && as_user env -i "${benv[@]}" node node_modules/next/dist/bin/next build ) > "$R/state/build.log" 2>&1; then
    start_check   # candidate server on $CHECK_PORT, same settings as the live service
    ok=no
    for _ in $(seq 1 45); do sleep 2
      if curl -fsS -o /dev/null "http://127.0.0.1:$CHECK_PORT/" && curl -fsS -o /dev/null "http://127.0.0.1:$CHECK_PORT/picks"; then ok=yes; break; fi
    done
    stop_check
    if [ "$ok" = yes ]; then
      prev="$(readlink -f "$R/current" 2>/dev/null || true)"
      ln -sfn "$rel" "$R/current.new" && mv -T "$R/current.new" "$R/current"
      [ -n "$prev" ] && echo "$prev" > "$R/state/previous"
      $RESTART_CMD
      echo "$code" > "$R/state/code"; rm -f "$R/state/failed"; log "deployed $new"
    else echo "$code" > "$R/state/failed"; log "health check FAILED $new, old release kept"; fi
  else echo "$code" > "$R/state/failed"; log "build FAILED $new, old release kept (see $R/state/build.log)"; fi
fi
echo "$new" > "$R/state/synced"

# 3. Tidy: keep 3 releases and 5 data folders, never the ones in use (server copies only; GitHub keeps the originals)
for spec in releases:3 data:5; do
  p="$R/${spec%%:*}"; keep="${spec##*:}"
  find "$p" -mindepth 1 -maxdepth 1 -type d ! -name '*.tmp' -printf '%T@ %p\n' | sort -rn | tail -n +$((keep + 1)) | cut -d' ' -f2- \
    | grep -vx -e "$(readlink -f "$R/current" 2>/dev/null || echo none)" -e "$(readlink -f "$R/data/current" 2>/dev/null || echo none)" \
           -e "$(cat "$R/state/previous" 2>/dev/null || echo none)" | xargs -r rm -rf || true   # nothing to tidy is fine
done
exit 0
