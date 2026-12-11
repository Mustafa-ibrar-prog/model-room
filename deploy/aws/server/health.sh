#!/usr/bin/env bash
# Model Room TEST health check (modelroom-health.timer, every 5 minutes, as root).
# Checks the running site locally. After 3 failures in a row it restarts the site once and logs it.
# Writes a small status file other tools can read; never prints settings.
set -uo pipefail
R="${MODELROOM_ROOT:-/srv/modelroom}"; S="$R/state"; mkdir -p "$S"
ok=yes
for path in / /picks /nba; do
  code="$(curl -s -o /dev/null -m 20 -w '%{http_code}' "http://127.0.0.1:3000$path" || echo 000)"
  [ "$code" = 200 ] || { ok=no; echo "$(date -Is) $path -> $code" >> "$S/health.log"; }
done
age_h="?"; f="$R/data/current/modeling/data/published/nba.json"
[ -f "$f" ] && age_h=$(( ( $(date +%s) - $(stat -c %Y "$(readlink -f "$f")") ) / 3600 ))
mem="$(awk '/MemAvailable/{printf "%d", $2/1024}' /proc/meminfo) MB free"
if [ "$ok" = yes ]; then echo 0 > "$S/health.fails"
else
  n=$(( $(cat "$S/health.fails" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$S/health.fails"
  if [ "$n" -ge 3 ]; then
    systemctl restart modelroom-web; echo 0 > "$S/health.fails"
    echo "$(date -Is) restarted modelroom-web after 3 failed checks" >> "$S/health.log"
  fi
fi
printf '{"time":"%s","site_ok":"%s","data_age_hours":"%s","memory":"%s","synced":"%s"}\n' \
  "$(date -Is)" "$ok" "$age_h" "$mem" "$(cut -c1-8 "$S/synced" 2>/dev/null)" > "$S/health.json"
tail -n 500 "$S/health.log" > "$S/health.log.tmp" 2>/dev/null && mv "$S/health.log.tmp" "$S/health.log"
exit 0
