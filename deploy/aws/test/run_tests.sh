#!/usr/bin/env bash
# Offline tests of provision.sh (fake AWS CLI) and the server scripts. No network, no AWS account. TEST ONLY.
# shellcheck disable=SC2034,SC2016  # rc is read inside the eval'd check strings (single quotes intended)
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"; S="$HERE/../provision.sh"; SV="$HERE/../server"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"; printf '#!/bin/sh\nexec python3 %s "$@"\n' "$HERE/fake_aws.py" > "$T/bin/aws"; chmod +x "$T/bin/aws"
pass=0; fail=0
check() { if eval "$2"; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); sed 's/^/      | /' "$T/out" | tail -12; fi; }
state() {
  jq -n '{plan:{accountPlanType:"FREE",accountPlanStatus:"ACTIVE",accountPlanRemainingCredits:{amount:100.0,unit:"USD"},
          accountPlanExpirationDate:"2027-06-11T19:57:47+00:00"}, instances:[], eips:[], sgs:[], role:false, profile:false,
          param:true, eligible:["t3.micro","t3.small","t4g.micro","t4g.small"]}' | jq "${1:-.}" > "$T/state.json"
  : > "$T/log"; rm -rf "${T:?}/home"; mkdir -p "$T/home"
}
run() { env -i PATH="$T/bin:$PATH" HOME="$T/home" AWS_BIN="$T/bin/aws" FAKE_STATE="$T/state.json" FAKE_LOG="$T/log" "$@"; }
writes() { sed -E 's/--(profile|region|output) [^ ]+ //g' "$T/log" | grep -cvE '^(sts|freetier|ec2|iam|ssm|pricing) (describe|get|list|wait)' || true; }
st() { jq -r "$1" "$T/state.json"; }
REF=(--deploy-ref 0123456789abcdef0123456789abcdef01234567)

echo "-- read-only modes"
for m in discover plan costs status; do
  state; run bash "$S" $m "${REF[@]}" > "$T/out" 2>&1; rc=$?
  check "$m succeeds with zero write calls" '[ $rc = 0 ] && [ "$(writes)" = 0 ]'
done
state; run bash "$S" selftest-guard > "$T/out" 2>&1; rc=$?
check "guard refuses run-instances outside apply (exit 90, never reaches the CLI)" '[ $rc = 90 ] && ! grep -q run-instances "$T/log"'
state; run bash "$S" plan "${REF[@]}" > "$T/out" 2>&1
check "plan shows the monthly cost and the credit projection" 'grep -q "Monthly at list price *\$17.51" "$T/out" && grep -q "credits run out about" "$T/out"'
check "plan says no SSH and STANDARD CPU credits" 'grep -q "No SSH (22) at all" "$T/out" && grep -q "CPU credits STANDARD" "$T/out"'
check "the settings value is never read (no --with-decryption anywhere)" '! grep -q -- "--with-decryption" "$T/log" && [ "$(st .decrypted_read)" != true ]'

echo "-- gates (apply creates nothing)"
state; run bash "$S" apply "${REF[@]}" --yes > "$T/out" 2>&1; rc=$?
check "apply without --approve-cost: refused, zero writes" '[ $rc = 1 ] && grep -q "needs --approve-cost" "$T/out" && [ "$(writes)" = 0 ]'
state '.plan.accountPlanType="PAID"'; run bash "$S" apply --approve-cost --yes "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "account on the Paid plan: STOP, zero writes" '[ $rc = 1 ] && grep -q "plan-not-free-active" "$T/out" && [ "$(writes)" = 0 ]'
state '.param=false'; run bash "$S" plan "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "settings parameter missing: plan notes the server will wait for it" '[ $rc = 0 ] && grep -q "waits up to 2 hours" "$T/out" && [ "$(writes)" = 0 ]'
state '.plan.accountPlanRemainingCredits.amount=12.5'; run bash "$S" apply --approve-cost --yes "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "credits below one month: STOP, zero writes" '[ $rc = 1 ] && grep -q "credits-below-one-month" "$T/out" && [ "$(writes)" = 0 ]'
state '.eligible=["t3.micro"]'; run bash "$S" apply --approve-cost --yes "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "t4g.small not Free plan eligible: STOP, zero writes" '[ $rc = 1 ] && grep -q "not Free plan eligible" "$T/out" && [ "$(writes)" = 0 ]'
state; printf 'no\n' | run bash "$S" apply --approve-cost "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "answering no at the prompt: zero writes" '[ $rc = 4 ] && [ "$(writes)" = 0 ]'

echo "-- apply"
state; run bash "$S" apply --approve-cost --yes "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "apply succeeds" '[ $rc = 0 ]'
check "launches exactly one t4g.small" '[ "$(grep -c "ec2 run-instances" "$T/log")" = 1 ] && [ "$(st .launch.type)" = t4g.small ]'
check "CPU credits standard, IMDSv2 required" '[ "$(st .launch.credit)" = CpuCredits=standard ] && st .launch.meta | grep -q HttpTokens=required'
check "20 GB gp3, encrypted, deleted with the server" 'st .launch.bdm | grep -q "VolumeSize=20,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true"'
check "firewall opens 80 and 443 only (no 22)" 'st ".ingress|join(\" \")" | grep -q "FromPort=80" && st ".ingress|join(\" \")" | grep -q "FromPort=443" && ! st ".ingress|join(\" \")" | grep -q "FromPort=22"'
check "role, firewall and address are created before the server" '[ "$(grep -nE "iam create-role|create-security-group|allocate-address|run-instances" "$T/log" | cut -d: -f1 | tr "\n" " ")" = "$(grep -nE "iam create-role|create-security-group|allocate-address|run-instances" "$T/log" | cut -d: -f1 | sort -n | tr "\n" " ")" ] && [ "$(grep -nE "iam create-role|create-security-group|allocate-address|run-instances" "$T/log" | tail -1 | grep -c run-instances)" = 1 ]'
check "user-data has no secrets and pins the deploy commit" 'st .launch.user_data | grep -q "0123456789abcdef0123456789abcdef01234567" && ! st .launch.user_data | grep -qiE "key|secret|password|token"'
check "site address derived from the Elastic IP" 'st .launch.user_data | grep -q "SITE_HOST=\"3-14-15-92.sslip.io\""'
check "the role may read only the settings parameter" 'grep "put-role-policy" "$T/log" | grep -q "parameter/modelroom/test/env"'
check "Elastic IP attached after launch" 'grep -q "ec2 associate-address --instance-id i-1 --allocation-id eipalloc-1" "$T/log"'
run bash "$S" apply --approve-cost --yes "${REF[@]}" > "$T/out" 2>&1; rc=$?
check "re-run: no second server, no second address" '[ $rc = 0 ] && [ "$(grep -c "ec2 run-instances" "$T/log")" = 1 ] && [ "$(grep -c "allocate-address" "$T/log")" = 1 ] && grep -q "not launched again" "$T/out"'

echo "-- server actions (Systems Manager, fixed commands only)"
run bash "$S" server rollback > "$T/out" 2>&1; rc=$?
check "server rollback sends the fixed rollback command" '[ $rc = 0 ] && [ "$(st .sent)" = "/srv/modelroom/bin/rollback.sh rollback" ]'
run bash "$S" server "rm -rf /" > "$T/out" 2>&1; rc=$?
check "arbitrary server commands are refused" '[ $rc = 1 ] && [ "$(st .sent)" = "/srv/modelroom/bin/rollback.sh rollback" ]'

echo "-- teardown"
printf 'wrong\n' | run bash "$S" teardown > "$T/out" 2>&1; rc=$?
check "teardown with the wrong name deletes nothing" '[ $rc = 4 ] && ! grep -qE "terminate-instances|release-address|delete-" "$T/log"'
printf 'modelroom-test\n' | run bash "$S" teardown > "$T/out" 2>&1; rc=$?
check "teardown removes server, address, firewall and role; keeps the settings parameter" '[ $rc = 0 ] && grep -q terminate-instances "$T/log" &&
  grep -q release-address "$T/log" && grep -q delete-security-group "$T/log" && grep -q "iam delete-role " "$T/log" && ! grep -q delete-parameter "$T/log"'

echo "-- server scripts"
E="$T/env"; mkdir -p "$E/bin"
cat > "$E/bin/aws" <<'F'
#!/bin/sh
cat "$FAKE_PARAM_FILE"
F
chmod +x "$E/bin/aws"
fe() { printf '%b' "$1" > "$E/param"; rm -rf "${E:?}/etc"; env -i PATH="$E/bin:$PATH" FAKE_PARAM_FILE="$E/param" MODELROOM_ENV_FILE="$E/etc/modelroom/env" bash "$SV/fetch-env.sh" > "$T/out" 2>&1; }
fe 'NEXT_PUBLIC_SUPABASE_URL=https://x.supabase.co\nSUPABASE_SERVICE_ROLE_KEY=sb_secret_abc\n'; rc=$?
check "fetch-env writes the file 0600 and prints names only" '[ $rc = 0 ] && [ "$(stat -c %a "$E/etc/modelroom/env")" = 600 ] && grep -q SUPABASE_SERVICE_ROLE_KEY "$T/out" && ! grep -q sb_secret_abc "$T/out"'
fe 'NEXT_PUBLIC_SUPABASE_URL=https://x.supabase.co\nNEXT_PUBLIC_SUPABASE_ANON_KEY=sb_secret_oops\n'; rc=$?
check "fetch-env refuses a secret key in a browser-visible variable" '[ $rc = 1 ] && [ ! -f "$E/etc/modelroom/env" ] && ! grep -q sb_secret_oops "$T/out"'
fe 'NEXT_PUBLIC_SUPABASE_URL=x\nNODE_ENV=development\n'; rc=$?
check "fetch-env refuses service-owned names (NODE_ENV)" '[ $rc = 1 ] && [ ! -f "$E/etc/modelroom/env" ]'
fe 'this is not a setting\n'; rc=$?
check "fetch-env refuses malformed content" '[ $rc = 1 ] && [ ! -f "$E/etc/modelroom/env" ]'
check "web service caps the heap at 384 MB and runs as modelroom" 'grep -q "max-old-space-size=384" "$SV/systemd/modelroom-web.service" && grep -q "^User=modelroom" "$SV/systemd/modelroom-web.service"'
check "bootstrap never opens or changes SSH" '! grep -vE "^[[:space:]]*#" "$SV/bootstrap.sh" | grep -qiE "sshd|authorized_keys|port 22"'

echo "passed $pass, failed $fail"; [ "$fail" = 0 ]
