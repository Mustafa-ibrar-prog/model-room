#!/usr/bin/env bash
# Model Room TEST: roll the SITE back to the previous release (as root on the server, or via `provision.sh server rollback`).
#   rollback.sh          switch to the previous release, restart, and pin (stop automatic code deploys; data keeps updating)
#   rollback.sh unpin    resume automatic code deploys (the next code change on `preview` is built as usual)
#   rollback.sh status   show current/previous release, pin state and the last deploy lines
set -euo pipefail
R="${MODELROOM_ROOT:-/srv/modelroom}"; S="$R/state"
case "${1:-rollback}" in
  status)
    echo "current:  $(basename "$(readlink -f "$R/current" 2>/dev/null || echo none)")"
    echo "previous: $(basename "$(cat "$S/previous" 2>/dev/null || echo none)")"
    echo "pinned:   $([ -e "$S/pin" ] && echo yes || echo no)"
    tail -n 5 "$S/deploy.log" 2>/dev/null || true ;;
  unpin) rm -f "$S/pin"; echo "$(date -Is) unpinned: automatic code deploys resumed" | tee -a "$S/deploy.log" ;;
  rollback)
    prev="$(cat "$S/previous" 2>/dev/null || true)"
    [ -n "$prev" ] && [ -d "$prev" ] || { echo "no previous release on this server; nothing changed" >&2; exit 1; }
    cur="$(readlink -f "$R/current")"
    ln -sfn "$prev" "$R/current.new" && mv -T "$R/current.new" "$R/current"
    echo "$cur" > "$S/previous"; touch "$S/pin"
    systemctl restart modelroom-web
    echo "$(date -Is) ROLLED BACK to $(basename "$prev") (was $(basename "$cur")); pinned" | tee -a "$S/deploy.log" ;;
  *) echo "usage: rollback.sh [rollback|unpin|status]" >&2; exit 2 ;;
esac
