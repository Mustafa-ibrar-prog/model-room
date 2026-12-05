#!/usr/bin/env bash
# Offline tests of provision.sh against a fake OCI CLI (no network, no Oracle account). TEST ONLY.
# shellcheck disable=SC2034  # rc is read inside the eval'd check strings
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"; S="$HERE/../provision.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"; printf '#!/bin/sh\nexec python3 %s "$@"\n' "$HERE/fake_oci.py" > "$T/bin/oci"; chmod +x "$T/bin/oci"
ssh-keygen -q -t ed25519 -N "" -f "$T/k" >/dev/null
pass=0; fail=0
check() { if eval "$2"; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); fi; }
reset() {
  cat > "$T/state.json" <<'J'
{"etag": "e1", "instances": [], "boots": [],
 "sl": {"ingress-security-rules": [
   {"protocol": "6", "source": "0.0.0.0/0", "source-type": "CIDR_BLOCK", "is-stateless": false, "description": null, "icmp-options": null, "udp-options": null,
    "tcp-options": {"destination-port-range": {"min": 22, "max": 22}, "source-port-range": null}},
   {"protocol": "1", "source": "0.0.0.0/0", "source-type": "CIDR_BLOCK", "is-stateless": false, "description": null, "icmp-options": {"type": 3, "code": 4}, "tcp-options": null, "udp-options": null},
   {"protocol": "1", "source": "10.0.0.0/16", "source-type": "CIDR_BLOCK", "is-stateless": false, "description": null, "icmp-options": {"type": 3, "code": null}, "tcp-options": null, "udp-options": null}],
  "egress-security-rules": [{"protocol": "all", "destination": "0.0.0.0/0", "destination-type": "CIDR_BLOCK", "is-stateless": false, "description": null}]}}
J
  : > "$T/log"; rm -rf "${T:?}/home"; mkdir -p "$T/home"
}
run() { env -i PATH="$T/bin:$PATH" HOME="$T/home" OCI_TENANCY=ocid1.tenancy.oc1..t FAKE_STATE="$T/state.json" FAKE_LOG="$T/log" "$@"; }
writes() { grep -cE ' (launch|update|create|delete|terminate) ' "$T/log" || true; }

reset; run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "discover succeeds" '[ $rc = 0 ]'
check "discover makes no write calls" '[ "$(writes)" = 0 ]'

reset; run bash "$S" plan --home-ip 203.0.113.7 --ssh-public-key "$T/k.pub" > "$T/out" 2>&1; rc=$?
check "plan succeeds" '[ $rc = 0 ]'
check "plan makes no write calls" '[ "$(writes)" = 0 ]'
check "plan shows SSH narrowed to the home IP (masked)" 'grep -q "+ *\"source\": \"<home-ip>/32\"" "$T/out"'
check "plan adds 80 and 443" 'grep -q "\"min\": 80" "$T/out" && grep -q "\"min\": 443" "$T/out"'
check "plan keeps the ICMP rules (not in the diff as removed)" '! grep -qE "^-.*\"protocol\": \"1\"" "$T/out"'
check "plan does not print the home IP" '! grep -q 203.0.113.7 "$T/out"'
check "plan runs the final eligibility checks" 'grep -q "Final \$0 eligibility check: instance" "$T/out" && grep -q "A1 total after launch: 1 OCPU / 2 GB" "$T/out"'
check "plan shows the cost table incl. public IPv4 and boot storage" 'grep -q "Public IPv4 (ephemeral)" "$T/out" && grep -q "Boot volume storage" "$T/out"'

reset; run bash "$S" plan --home-ip 203.0.113.7 --ssh-public-key "$T/k" > "$T/out" 2>&1; rc=$?
check "a private key file is refused" '[ $rc != 0 ] && grep -q "PRIVATE key" "$T/out"'

reset; FAKE_CAPACITY=none; export FAKE_CAPACITY
printf 'yes\nyes\n' | run FAKE_CAPACITY=none bash "$S" apply --home-ip 203.0.113.7 --ssh-public-key "$T/k.pub" > "$T/out" 2>&1; rc=$?
unset FAKE_CAPACITY
check "no capacity: exits 3" '[ $rc = 3 ]'
check "no capacity: reports and stops" 'grep -q "STOPPED: no A1 capacity" "$T/out"'
check "no capacity: security list NOT updated" '! grep -q "security-list update" "$T/log"'
check "no capacity: only the one launch was attempted (no other shape)" '[ "$(grep -c "instance launch" "$T/log")" = 1 ] && grep -q "VM.Standard.A1.Flex" "$T/log"'

reset; printf 'yes\nyes\nyes\nyes\n' | run FAKE_CAPACITY=none bash "$S" apply --home-ip 203.0.113.7 --ssh-public-key "$T/k.pub" --try-fault-domains > "$T/out" 2>&1; rc=$?
check "fault domains: three tries, same shape, then stop" '[ $rc = 3 ] && [ "$(grep -c "instance launch" "$T/log")" = 3 ] && ! grep -q "security-list update" "$T/log"'

reset; printf 'yes\nyes\n' | run bash "$S" apply --home-ip 203.0.113.7 --ssh-public-key "$T/k.pub" > "$T/out" 2>&1; rc=$?
check "apply succeeds" '[ $rc = 0 ]'
check "apply launches before it touches the network" '[ "$(grep -nE "instance launch|security-list update" "$T/log" | head -1 | grep -c launch)" = 1 ]'
check "apply sends camelCase rules to the API" '[ "$(jq .camel_seen "$T/state.json")" = true ]'
check "apply: SSH only from home, 80/443 open, ICMP kept, egress unchanged" '
  jq -e ".sl[\"ingress-security-rules\"] | (map(select(.[\"tcp-options\"][\"destination-port-range\"].min==22) | .source) == [\"203.0.113.7/32\"])
     and (map(select(.protocol==\"1\")) | length == 2)
     and (map(.[\"tcp-options\"][\"destination-port-range\"].min? // empty) | sort == [22,80,443])" "$T/state.json" >/dev/null &&
  jq -e ".sl[\"egress-security-rules\"] == [{\"protocol\":\"all\",\"destination\":\"0.0.0.0/0\",\"destination-type\":\"CIDR_BLOCK\",\"is-stateless\":false,\"description\":null}]" "$T/state.json" >/dev/null'
check "apply wrote a full backup" 'ls "$T/home/model-room-oci/backups/"security-list-*.json >/dev/null 2>&1'
check "apply verified the instance (ephemeral IP, 10 VPU)" 'grep -q "EPHEMERAL" "$T/out" && grep -q "10 VPU/GB" "$T/out"'

printf 'yes\nyes\n' | run bash "$S" apply --home-ip 203.0.113.7 --ssh-public-key "$T/k.pub" > "$T/out2" 2>&1; rc=$?
check "re-run: nothing launched again, rules already match" '[ $rc = 0 ] && [ "$(grep -c "instance launch" "$T/log")" = 1 ] && grep -q "already exists" "$T/out2" && grep -q "rules already match" "$T/out2"'

B="$(ls "$T/home/model-room-oci/backups/"security-list-*.json | head -1)"
printf 'yes\n' | run bash "$S" rollback-network --backup "$B" > "$T/out" 2>&1; rc=$?
check "rollback restores the original rules exactly" '[ $rc = 0 ] && grep -q "restored and verified identical" "$T/out" &&
  [ "$(jq -S -c ".sl[\"ingress-security-rules\"]" "$T/state.json")" = "$(jq -S -c ".[\"ingress-security-rules\"]" "$B")" ]'

reset; printf 'no\n' | run bash "$S" apply --home-ip 203.0.113.7 --ssh-public-key "$T/k.pub" > "$T/out" 2>&1; rc=$?
check "answering anything but yes stops before launching" '[ $rc = 4 ] && [ "$(writes)" = 0 ]'

reset; run bash "$S" costs > "$T/out" 2>&1; rc=$?
check "costs is read-only and reports \$0.00" '[ $rc = 0 ] && grep -q "\[ok\]   \$0.00" "$T/out" && [ "$(writes)" = 0 ]'

echo "passed $pass, failed $fail"; [ "$fail" = 0 ]
