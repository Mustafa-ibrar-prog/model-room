#!/usr/bin/env bash
# Commit what is staged and push it to the `preview` branch, safely (Moose 2026-12-11).
#
#   bash scripts/preview-publish.sh "<commit message>" [label]
#
# Run from the repository root of the Preview workflow's checkout, on the local `preview` branch, after `git add`.
#
#   1. Commit the staged changes (nothing staged = nothing to publish, exit 0).
#   2. Check what is about to be pushed BEFORE pushing, and stop with a clear reason if GitHub would refuse it:
#        - any file over 95 MB (GitHub refuses files over 100 MB; warned from 80 MB). 16 of the 19 failed refreshes
#          from Nov 27 to Dec 11 were a 103.8 MB NFL props ledger week.
#        - changes under .github/workflows (they come from merging main; the workflow token may not push them; the
#          other 3 failures). Someone with the "workflows" permission has to bring main into preview once.
#   3. Push, retrying network errors and a moved branch: up to 4 attempts, 10 / 20 / 40 seconds apart. If the branch
#      moved, the newer remote commits are merged in (never overwritten, never force-pushed) and the push is retried.
#      Refusals that a retry can't fix (size, workflow permission, hooks) are not retried.
#   4. On final failure nothing is lost silently: the unpublished commits are written to a git bundle
#      ($RUNNER_TEMP/unpublished-<label>.bundle, uploaded by the workflow as an artifact), and the refresh log is put
#      back to what the branch has, so the scheduler sees the slot as still due and retries it.
#
# Every outcome is written as one JSON line to $PUBLISH_LOG (default $RUNNER_TEMP/publish.jsonl) and to the job summary.
# Never prints file contents or secrets: paths, sizes, counts and commit ids only.
set -uo pipefail

MSG="${1:?commit message}"
LABEL="${2:-publish}"
BRANCH="${PUBLISH_BRANCH:-preview}"
REMOTE="${PUBLISH_REMOTE:-origin}"
MAX_MB="${PUBLISH_MAX_MB:-95}"
WARN_MB="${PUBLISH_WARN_MB:-80}"
TRIES="${PUBLISH_TRIES:-4}"
DELAY="${PUBLISH_DELAY:-10}"
TMP="${RUNNER_TEMP:-/tmp}"
LOGF="${PUBLISH_LOG:-$TMP/publish.jsonl}"
RLOG="modeling/preview-ledger/refresh_log.jsonl"
RSTATUS="modeling/data/published/refresh_status.json"
started=$(date -u +%s)

note() {  # note <outcome> <attempts> <detail>
  local sha
  sha=$(git rev-parse --short HEAD 2>/dev/null || echo none)
  python3 - "$LABEL" "$1" "$2" "$sha" "${FILES:-0}" "$(( $(date -u +%s) - started ))" "$3" <<'EOF' | tee -a "$LOGF"
import json, sys
from datetime import datetime, timezone
l, o, a, sha, files, secs, detail = sys.argv[1:8]
print(json.dumps({"label": l, "outcome": o, "attempts": int(a), "commit": sha, "files_changed": int(files),
                  "seconds": int(secs), "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "detail": detail}))
EOF
  [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "- publish **$LABEL**: $1 after $2 attempt(s), commit $sha${3:+ — $3}" >> "$GITHUB_STEP_SUMMARY"
}

keep_unpublished() {  # bundle the commits the remote doesn't have, and give the scheduler back the branch's refresh log
  local b="$TMP/unpublished-$LABEL.bundle"
  if git bundle create "$b" "$REMOTE/$BRANCH..HEAD" >/dev/null 2>&1; then
    echo "unpublished commits kept in $(basename "$b") ($(du -h "$b" | cut -f1)); restore with: git fetch <bundle> HEAD"
  else
    echo "::warning::could not write the unpublished-commits bundle"
  fi
  # The local log already says "success" for this run's slots. Without this, the scheduler (next step) would think
  # they are done and sleep, while the branch never received them.
  for f in "$RLOG" "$RSTATUS"; do
    git show "$REMOTE/$BRANCH:$f" > "$f" 2>/dev/null || true
  done
}

git fetch -q "$REMOTE" "$BRANCH" 2>/dev/null || true

if git diff --cached --quiet; then
  if [ "$(git rev-list --count "$REMOTE/$BRANCH..HEAD" 2>/dev/null || echo 0)" = 0 ]; then
    note nothing 0 "no changes to publish"; exit 0
  fi
else
  git commit -q -m "$MSG" || { note failed 0 "commit failed"; exit 1; }
fi

FILES=$(git diff --name-only "$REMOTE/$BRANCH" HEAD 2>/dev/null | wc -l | tr -d ' ')

# ---- 2. what GitHub would refuse, checked before pushing
big=""; warn=""
while IFS= read -r f; do
  [ -f "$f" ] || continue
  mb=$(( $(stat -c %s "$f") / 1048576 ))
  if [ "$mb" -ge "$MAX_MB" ]; then big="$big $f(${mb}MB)"
  elif [ "$mb" -ge "$WARN_MB" ]; then warn="$warn $f(${mb}MB)"; fi
done < <(git diff --name-only "$REMOTE/$BRANCH" HEAD)
[ -z "$warn" ] || echo "::warning::file(s) approaching GitHub's 100 MB limit:$warn"
if [ -n "$big" ]; then
  echo "::error::not pushed: file(s) at or over ${MAX_MB} MB, which GitHub refuses (limit 100 MB):$big"
  keep_unpublished; note refused-size 0 "over ${MAX_MB} MB:$big"; exit 1
fi
wf=$(git diff --name-only "$REMOTE/$BRANCH" HEAD -- .github/workflows | paste -sd' ' -)
if [ -n "$wf" ]; then
  echo "::error::not pushed: main changed workflow files ($wf). The workflow token cannot push workflow files; someone with the 'workflows' permission must merge main into preview once, then refreshes publish again."
  keep_unpublished; note refused-workflows 0 "$wf"; exit 1
fi

# ---- 3. push with retries
for i in $(seq 1 "$TRIES"); do
  out=$(git push "$REMOTE" "HEAD:$BRANCH" 2>&1); rc=$?
  if [ $rc = 0 ]; then
    note published "$i" ""; exit 0
  fi
  echo "$out" | grep -E "rejected|error|fatal|remote:" | grep -v "^remote: *$" | head -5
  if echo "$out" | grep -qE "GH001|exceeds GitHub's file size|workflows. permission|pre-receive hook declined|protected branch"; then
    keep_unpublished; note refused "$i" "$(echo "$out" | grep -m1 -oE 'GH001|workflows. permission|pre-receive hook declined|protected branch')"; exit 1
  fi
  [ "$i" -lt "$TRIES" ] || break
  sleep $(( DELAY * (1 << (i - 1)) ))
  if git fetch -q "$REMOTE" "$BRANCH" && ! git merge-base --is-ancestor "$REMOTE/$BRANCH" HEAD; then
    # The branch moved (someone pushed to preview): merge it in, never overwrite it.
    if ! git merge -q --no-edit "$REMOTE/$BRANCH"; then
      git merge --abort 2>/dev/null || true
      echo "::error::not pushed: the preview branch changed and could not be merged automatically"
      keep_unpublished; note conflict "$i" "merge with $REMOTE/$BRANCH failed"; exit 1
    fi
    echo "the preview branch moved: merged $(git rev-parse --short "$REMOTE/$BRANCH") and retrying"
  fi
done
keep_unpublished; note failed "$TRIES" "push failed after $TRIES attempts"
exit 1
