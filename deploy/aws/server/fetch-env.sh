#!/usr/bin/env bash
# Model Room TEST: write the site's settings file from one AWS Systems Manager SecureString parameter.
# The value is never printed or logged. Only the NAMES found are reported. Runs as root on the server.
#   Parameter: /modelroom/test/env (SecureString, standard tier, default aws/ssm key), one NAME=value per line.
set -euo pipefail
PARAM="${MODELROOM_ENV_PARAM:-/modelroom/test/env}"
REGION="${AWS_REGION:-us-east-2}"
OUT="${MODELROOM_ENV_FILE:-/etc/modelroom/env}"
REQUIRED=(NEXT_PUBLIC_SUPABASE_URL)                      # the site starts without the others (features switch off)
FORBIDDEN=(NODE_ENV NODE_OPTIONS PORT MODELROOM_PUBLISHED_DIR)   # set by the service, never in the file

umask 077
install -d -m 0750 "$(dirname "$OUT")"
tmp="$(mktemp "${OUT}.XXXXXX")"; trap 'rm -f "$tmp"' EXIT
# Captured in memory first: on the Ubuntu snap AWS CLI, output redirected straight into a file came out EMPTY (rc 0).
value="$(aws ssm get-parameter --region "$REGION" --name "$PARAM" --with-decryption --query Parameter.Value --output text 2>/dev/null)" \
  || { echo "fetch-env: could not read $PARAM (does it exist, and may this server's role read it?)" >&2; exit 1; }
[ -n "$value" ] || { echo "fetch-env: $PARAM came back empty; nothing written" >&2; exit 1; }
printf '%s\n' "$value" > "$tmp"; unset value

bad="$(grep -vnE '^([A-Z][A-Z0-9_]*=.*|#.*|[[:space:]]*)$' "$tmp" | cut -d: -f1 | tr '\n' ' ' || true)"
[ -z "$bad" ] || { echo "fetch-env: lines $bad are not NAME=value; nothing written" >&2; exit 1; }
for n in "${REQUIRED[@]}"; do grep -q "^$n=." "$tmp" || { echo "fetch-env: $n is missing; nothing written" >&2; exit 1; }; done
for n in "${FORBIDDEN[@]}"; do grep -q "^$n=" "$tmp" && { echo "fetch-env: $n must not be in the settings file; nothing written" >&2; exit 1; }; done
if grep -qE '^NEXT_PUBLIC_[A-Z0-9_]*=(sb_secret_|.*service_role)' "$tmp"; then
  echo "fetch-env: a secret key is in a NEXT_PUBLIC_ (browser-visible) variable; nothing written" >&2; exit 1
fi

if [ -f "$OUT" ] && cmp -s "$tmp" "$OUT"; then echo "fetch-env: unchanged"; exit 0; fi
chmod 0600 "$tmp"; mv "$tmp" "$OUT"; trap - EXIT
echo "fetch-env: wrote $(grep -cE '^[A-Z]' "$OUT") settings: $(grep -oE '^[A-Z][A-Z0-9_]*' "$OUT" | sort | tr '\n' ' ')"
