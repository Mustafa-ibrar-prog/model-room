#!/usr/bin/env bash
# Offline tests of provision.sh and the cloud-init SSH hardening script, against a fake OCI CLI and a fake sshd.
# No network, no Oracle account, nothing real is created or changed. TEST ONLY.
# shellcheck disable=SC2034,SC2016,SC2012  # check strings are eval'd later (single quotes intended); ls on our own temp files
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"; S="$HERE/../provision.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"; printf '#!/bin/sh\nexec python3 %s "$@"\n' "$HERE/fake_oci.py" > "$T/bin/oci"; chmod +x "$T/bin/oci"
ssh-keygen -q -t ed25519 -N "" -f "$T/k" >/dev/null
IP=203.0.113.7
pass=0; fail=0
check() { if eval "$2"; then echo "PASS $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); sed 's/^/      | /' "$T/out" | tail -15; fi; }

# ---- fixtures -------------------------------------------------------------------------------------------------------
R_SSH_PUB='{"protocol":"6","source":"0.0.0.0/0","source-type":"CIDR_BLOCK","is-stateless":false,"description":null,"icmp-options":null,"udp-options":null,"tcp-options":{"destination-port-range":{"min":22,"max":22},"source-port-range":null}}'
R_SSH_HOME="$(jq -c --arg s "$IP/32" '.source=$s' <<<"$R_SSH_PUB")"
R_SSH_OTHER="$(jq -c '.source="198.51.100.0/24"' <<<"$R_SSH_PUB")"
R_SSH_PRIV="$(jq -c '.source="10.0.0.0/16"' <<<"$R_SSH_PUB")"
R_ICMP1='{"protocol":"1","source":"0.0.0.0/0","source-type":"CIDR_BLOCK","is-stateless":false,"description":null,"icmp-options":{"type":3,"code":4},"tcp-options":null,"udp-options":null}'
R_ICMP2='{"protocol":"1","source":"10.0.0.0/16","source-type":"CIDR_BLOCK","is-stateless":false,"description":null,"icmp-options":{"type":3,"code":null},"tcp-options":null,"udp-options":null}'
R_ALL_PUB='{"protocol":"all","source":"0.0.0.0/0","source-type":"CIDR_BLOCK","is-stateless":false,"description":null}'
R_RANGE_PUB="$(jq -c '."tcp-options"."destination-port-range"={"min":1,"max":65535}' <<<"$R_SSH_PUB")"
R_8080="$(jq -c '."tcp-options"."destination-port-range"={"min":8080,"max":8080}' <<<"$R_SSH_PUB")"
# 80/443 exactly as provision.sh adds them
R_80='{"protocol":"6","source":"0.0.0.0/0","source-type":"CIDR_BLOCK","is-stateless":false,"description":"HTTP for certificate and redirect (model-room-test)","tcp-options":{"destination-port-range":{"min":80,"max":80}}}'
R_443='{"protocol":"6","source":"0.0.0.0/0","source-type":"CIDR_BLOCK","is-stateless":false,"description":"HTTPS (model-room-test)","tcp-options":{"destination-port-range":{"min":443,"max":443}}}' 
EGRESS='[{"protocol":"all","destination":"0.0.0.0/0","destination-type":"CIDR_BLOCK","is-stateless":false,"description":null}]'

# state <ingress-json-array> [jq filter applied to the whole state]
state() {
  jq -n --argjson in "$1" --argjson out "$EGRESS" \
    '{instances: [], boots: [], vols: [], backups: [], atts: [],
      sls: {"ocid1.sl.1": {name: "Default Security List", etag: "e1", in: $in, out: $out}}}' | jq "${2:-.}" > "$T/state.json"
  : > "$T/log"; rm -rf "${T:?}/home"; mkdir -p "$T/home"
}
DEFAULT_IN="[$R_SSH_PUB,$R_ICMP1,$R_ICMP2]"
run() { env -i PATH="$T/bin:$PATH" HOME="$T/home" OCI_TENANCY=ocid1.tenancy.oc1..t FAKE_STATE="$T/state.json" FAKE_LOG="$T/log" "$@"; }
writes() { grep -cE ' (launch|update|create|delete|terminate|attach|detach|action) ' "$T/log" || true; }
launches() { grep -c "compute instance launch" "$T/log" || true; }
updates() { grep -c "security-list update" "$T/log" || true; }
sl() { jq -S -c ".sls[\"${2:-ocid1.sl.1}\"].$1" "$T/state.json"; }
OK=(--confirm-verified public-ipv4 --confirm-verified boot-performance)
IN=(--home-ip "$IP" --ssh-public-key "$T/k.pub")

echo "-- read-only modes"
state "$DEFAULT_IN"; run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "discover succeeds" '[ $rc = 0 ]'
check "discover makes zero write calls" '[ "$(writes)" = 0 ]'
state "$DEFAULT_IN"; run bash "$S" plan "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "plan succeeds and makes zero write calls" '[ $rc = 0 ] && [ "$(writes)" = 0 ]'
check "plan leaves the security list untouched" '[ "$(sl in)" = "$(jq -S -c . <<<"$DEFAULT_IN")" ] && [ "$(jq -r ".sls[\"ocid1.sl.1\"].etag" "$T/state.json")" = e1 ]'
check "plan diff: only the public SSH source changes, to <home-ip>/32" 'grep -q "^- *\"source\": \"0.0.0.0/0\"" "$T/out" && grep -q "^+ *\"source\": \"<home-ip>/32\"" "$T/out"'
check "plan diff adds 80 and 443, removes no ICMP rule" 'grep -q "\"min\": 80" "$T/out" && grep -q "\"min\": 443" "$T/out" && ! grep -qE "^-.*\"protocol\": \"1\"" "$T/out"'
check "plan says apply would proceed when everything is verified" 'grep -q "apply would proceed" "$T/out"'
check "home IP is masked in plan output" '! grep -q "$IP" "$T/out"'
state "$DEFAULT_IN"; run bash "$S" costs > "$T/out" 2>&1; rc=$?
check "costs is read-only and reports \$0.00" '[ $rc = 0 ] && grep -q "\$0.00 so far" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN"; run bash "$S" selftest-guard > "$T/out" 2>&1; rc=$?
check "guard refuses a launch outside apply (exit 90, never reaches the CLI)" '[ $rc = 90 ] && grep -q "read-only guard: refused" "$T/out" && [ "$(launches)" = 0 ]'
GUARD="$(grep -m1 -E "^ *create\\|update\\|delete" "$S")"
check "the guard covers every write verb" 'for v in create update delete launch terminate attach detach action change-compartment remove add put patch copy restore; do case "|${GUARD// /}" in *"|$v|"*|*"|$v)"*) ;; *) exit 1;; esac; done'

echo "-- input checks"
state "$DEFAULT_IN"; run bash "$S" plan --home-ip "$IP" --ssh-public-key "$T/k" > "$T/out" 2>&1; rc=$?
check "a private key file is refused" '[ $rc != 0 ] && grep -q "PRIVATE key" "$T/out"'
state "$DEFAULT_IN"; run bash "$S" plan --home-ip 192.168.1.20 --ssh-public-key "$T/k.pub" > "$T/out" 2>&1; rc=$?
check "a private home IP is refused" '[ $rc != 0 ] && grep -q "PUBLIC address" "$T/out"'

echo "-- SSH rule analysis (ambiguous or conflicting -> stop, nothing changed)"
state "[$R_SSH_PUB,$R_SSH_OTHER,$R_ICMP1]"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "two public SSH rules in one list: apply stops, zero writes" '[ $rc = 1 ] && grep -q "ambiguous" "$T/out" && [ "$(writes)" = 0 ]'
state "[$R_SSH_PUB,$R_SSH_OTHER]"; run bash "$S" plan "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "two public SSH rules: plan also stops for manual review" '[ $rc = 1 ] && grep -q "Manual review" "$T/out"'
state "[$R_ALL_PUB,$R_ICMP1]"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "all-protocols rule from 0.0.0.0/0 (covers SSH): stops, zero writes" '[ $rc = 1 ] && grep -q "broader rule" "$T/out" && [ "$(writes)" = 0 ]'
state "[$R_SSH_PUB,$R_RANGE_PUB]"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "TCP 1-65535 from 0.0.0.0/0 next to an exact SSH rule: stops, zero writes" '[ $rc = 1 ] && grep -q "broader rule" "$T/out" && [ "$(writes)" = 0 ]'
state "[$R_SSH_PUB]" ".sls[\"ocid1.sl.2\"] = {name: \"second\", etag: \"f1\", in: [$R_SSH_PUB], out: $EGRESS}"
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "public SSH in two attached security lists: stops, zero writes" '[ $rc = 1 ] && grep -q "2 security lists" "$T/out" && [ "$(writes)" = 0 ]'
state "[]" ".sls[\"ocid1.sl.2\"] = {name: \"second\", etag: \"f1\", in: [$R_ICMP1], out: $EGRESS}"
run bash "$S" plan "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "no SSH rule anywhere and two lists: stops (cannot pick a list)" '[ $rc = 1 ] && grep -q "several security lists" "$T/out"'

echo "-- unrelated rules preserved"
state "[$R_SSH_PRIV,$R_SSH_PUB,$R_8080,$R_ICMP1,$R_ICMP2]" ".sls[\"ocid1.sl.2\"] = {name: \"second\", etag: \"f1\", in: [$R_ICMP1,$R_8080], out: $EGRESS}"
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "apply succeeds with a private SSH rule, 8080 and a second list present" '[ $rc = 0 ]'
check "only the one public SSH rule changed; private SSH, 8080, ICMP kept in place" '
  [ "$(sl in)" = "$(jq -S -c --arg h "$IP/32" ".[1].source=\$h" <<<"[$R_SSH_PRIV,$R_SSH_PUB,$R_8080,$R_ICMP1,$R_ICMP2]" | jq -S -c ". + [$R_80,$R_443]")" ]'
check "the second security list was not touched" '[ "$(sl in ocid1.sl.2)" = "$(jq -S -c . <<<"[$R_ICMP1,$R_8080]")" ] && ! grep -q "update --security-list-id ocid1.sl.2" "$T/log"'
check "egress rules unchanged" '[ "$(sl out)" = "$(jq -S -c . <<<"$EGRESS")" ]'
check "the update was sent as camelCase with the etag" '[ "$(jq .camel_seen "$T/state.json")" = true ] && grep -q "if-match e1" "$T/log"'

echo "-- existing SSH restriction"
state "[$R_SSH_HOME,$R_ICMP1]"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "home-only SSH rule kept as is; only 80/443 added" '[ $rc = 0 ] && grep -q "SSH action: keep" "$T/out" &&
  [ "$(sl in)" = "$(jq -S -c . <<<"[$R_SSH_HOME,$R_ICMP1,$R_80,$R_443]")" ]'
state "[$R_SSH_HOME,$R_ICMP1,$R_80,$R_443]"; printf 'yes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "network already as intended (earlier partial run): no update, VM launched once" '[ $rc = 0 ] && [ "$(updates)" = 0 ] && [ "$(launches)" = 1 ] && grep -q "nothing to change" "$T/out"'
state "[$R_ICMP1]"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "no SSH rule at all (single list): adds SSH from home only" '[ $rc = 0 ] && grep -q "SSH action: add" "$T/out" &&
  [ "$(jq -c "[.sls[\"ocid1.sl.1\"].in[]|select(.\"tcp-options\".\"destination-port-range\".min==22)|.source]" "$T/state.json")" = "[\"$IP/32\"]" ]'

echo "-- order: SSH restricted before the VM exists"
state "$DEFAULT_IN"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "apply succeeds" '[ $rc = 0 ]'
check "security-list update happens before the launch" '[ "$(grep -nE "instance launch|security-list update" "$T/log" | head -1 | grep -c "security-list update")" = 1 ]'
check "full backup written (mode 600) before the change" 'f=$(ls "$T/home/model-room-oci/backups/"security-list-*.json) && [ "$(stat -c %a "$f")" = 600 ] && [ "$(jq -S -c ".\"ingress-security-rules\"" "$f")" = "$(jq -S -c . <<<"$DEFAULT_IN")" ]'
check "the diff and the exact rollback command are shown before asking" 'grep -q "Rollback for this exact change: .*rollback-network --backup .*security-list-" "$T/out"'
check "verified: 50 GB boot at 10 VPU/GB, ephemeral IP" 'grep -q "boot volume 50 GB, 10 VPU/GB" "$T/out" && grep -q "EPHEMERAL" "$T/out"'
check "SSH from home only after apply" '[ "$(jq -c "[.sls[\"ocid1.sl.1\"].in[]|select(.\"tcp-options\".\"destination-port-range\".min==22)|.source]" "$T/state.json")" = "[\"$IP/32\"]" ]'
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "re-run: no second VM, no second network change" '[ $rc = 0 ] && [ "$(launches)" = 1 ] && [ "$(updates)" = 1 ] && grep -q "not launched again" "$T/out"'
state "$DEFAULT_IN"; printf 'no\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "declining the network change stops with zero writes" '[ $rc = 4 ] && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN"; printf 'yes\nno\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "declining the launch: network changed, nothing launched" '[ $rc = 4 ] && [ "$(updates)" = 1 ] && [ "$(launches)" = 0 ]'

echo "-- rollback after a failed launch"
state "$DEFAULT_IN"; printf 'yes\nyes\nrollback\n' | run FAKE_CAPACITY=none bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "no capacity: exits 3, one launch attempt, same shape, no substitute" '[ $rc = 3 ] && [ "$(launches)" = 1 ] && grep -q "STOPPED: no A1 capacity" "$T/out" && ! grep -q "launch.*--shape VM.Standard.E" "$T/log"'
check "no capacity: confirms no instance exists" 'grep -q "Checked: no model-room-test-1 instance exists" "$T/out"'
check "typing rollback restores the original ingress and egress exactly" 'grep -q "original rules restored and verified" "$T/out" &&
  [ "$(sl in)" = "$(jq -S -c . <<<"$DEFAULT_IN")" ] && [ "$(sl out)" = "$(jq -S -c . <<<"$EGRESS")" ]'
state "$DEFAULT_IN"; printf 'yes\nyes\n\n' | run FAKE_CAPACITY=none bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "pressing Enter keeps the restriction and prints the rollback command" '[ $rc = 3 ] && [ "$(updates)" = 1 ] && grep -q "rollback-network --backup" "$T/out" &&
  [ "$(jq -c "[.sls[\"ocid1.sl.1\"].in[]|select(.\"tcp-options\".\"destination-port-range\".min==22)|.source]" "$T/state.json")" = "[\"$IP/32\"]" ]'
B="$(ls "$T/home/model-room-oci/backups/"security-list-*.json | head -1)"
printf 'yes\n' | run bash "$S" rollback-network --backup "$B" > "$T/out" 2>&1; rc=$?
check "later rollback-network restores exactly" '[ $rc = 0 ] && grep -q "restored and verified identical" "$T/out" && [ "$(sl in)" = "$(jq -S -c . <<<"$DEFAULT_IN")" ]'
printf 'yes\nyes\n' | run FAKE_CAPACITY=none bash "$S" apply "${IN[@]}" "${OK[@]}" --try-fault-domains > "$T/out2" 2>&1; rc=$?
check "fault domains: three tries, same shape, then stop" '[ $rc = 3 ] && [ "$(launches)" = 4 ]'

echo "-- partial runs / idempotency"
state "$DEFAULT_IN" '.instances=[{"id":"ocid1.instance.p","display-name":"model-room-test-1","shape":"VM.Standard.A1.Flex","lifecycle-state":"PROVISIONING","shape-config":{"ocpus":1,"memory-in-gbs":2},"freeform-tags":{"project":"model-room-test"}}]'
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "instance PROVISIONING from an earlier run: stops, no launch, no network change" '[ $rc = 1 ] && grep -q "PROVISIONING" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" '.boots=[{"id":"ocid1.bv.old","display-name":"model-room-test-1 (Boot Volume)","size-in-gbs":50,"lifecycle-state":"AVAILABLE","freeform-tags":{}}]'
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "leftover unattached boot volume from an earlier run: stops, zero writes" '[ $rc = 1 ] && grep -q "unattached boot volume" "$T/out" && [ "$(writes)" = 0 ]'
state "[$R_SSH_HOME,$R_ICMP1,$R_80,$R_443]" '.instances=[{"id":"ocid1.instance.r","display-name":"model-room-test-1","shape":"VM.Standard.A1.Flex","lifecycle-state":"RUNNING","shape-config":{"ocpus":1,"memory-in-gbs":2},"freeform-tags":{"project":"model-room-test"}}]
  | .boots=[{"id":"ocid1.bv.r","display-name":"model-room-test-1 (Boot Volume)","size-in-gbs":50,"vpus-per-gb":10,"lifecycle-state":"AVAILABLE","freeform-tags":{}}]
  | .atts=[{"instance-id":"ocid1.instance.r","boot-volume-id":"ocid1.bv.r","lifecycle-state":"ATTACHED"}]'
run bash "$S" apply "${IN[@]}" < /dev/null > "$T/out" 2>&1; rc=$?
check "VM RUNNING + network done: re-run changes nothing (no confirm needed, no UNKNOWN stop)" '[ $rc = 0 ] && [ "$(writes)" = 0 ] && grep -q "not launched again" "$T/out"'
state "$DEFAULT_IN" '.instances=[{"id":"ocid1.instance.x","display-name":"model-room-test-1","shape":"VM.Standard.A1.Flex","lifecycle-state":"RUNNING","shape-config":{"ocpus":1,"memory-in-gbs":2}},{"id":"ocid1.instance.y","display-name":"model-room-test-1","shape":"VM.Standard.A1.Flex","lifecycle-state":"STOPPED","shape-config":{"ocpus":1,"memory-in-gbs":2}}]'
run bash "$S" plan "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "duplicate instance names: stops for review" '[ $rc = 1 ] && grep -q "2 instances named model-room-test-1 exist" "$T/out"'

echo "-- instance discovery: empty, one, many, malformed (regression: empty list read as 'more than one')"
A1VM='{"id":"ocid1.instance.a","display-name":"model-room-test-1","shape":"VM.Standard.A1.Flex","lifecycle-state":"RUNNING","shape-config":{"ocpus":1,"memory-in-gbs":2},"freeform-tags":{"project":"model-room-test"}}'
state "$DEFAULT_IN"; run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "empty instance list (CLI prints nothing): zero instances, no integer error" '[ $rc = 0 ] && grep -q "not terminated): 0" "$T/out" && grep -q "A1 already in use: 0 OCPU, 0 GB" "$T/out" && ! grep -qiE "integer expression|more than one|instances named" "$T/out"'
check "empty lists: 0 GB volumes and 0 backups, no arithmetic error" 'grep -q "= 0 GB allocated; volume backups 0" "$T/out" && ! grep -qi "syntax error" "$T/out"'
check "instance list is paginated (--all) and scoped to the root compartment" 'grep -q "compute instance list --compartment-id ocid1.tenancy.oc1..t --all" "$T/log"'
state "$DEFAULT_IN"; run FAKE_EMPTY=json bash "$S" discover > "$T/out" 2>&1; rc=$?
check "empty list as {\"data\":[]}: also zero instances" '[ $rc = 0 ] && grep -q "not terminated): 0" "$T/out"'
state "$DEFAULT_IN"; run bash "$S" plan "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "empty account: plan completes and would launch exactly one VM" '[ $rc = 0 ] && grep -q "launch: model-room-test-1" "$T/out" && grep -q "apply would proceed" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" ".instances=[$A1VM]"; run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "one instance: counted once, reported as existing, not a duplicate" '[ $rc = 0 ] && grep -q "not terminated): 1" "$T/out" && grep -q "already exists (RUNNING)" "$T/out" && grep -q "A1 already in use: 1 OCPU, 2 GB" "$T/out"'
state "$DEFAULT_IN" ".instances=[$A1VM, ($A1VM|.id=\"ocid1.instance.t\"|.\"lifecycle-state\"=\"TERMINATED\")]"
run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "one live + one TERMINATED with the same name: not a duplicate" '[ $rc = 0 ] && grep -q "not terminated): 1" "$T/out"'
state "$DEFAULT_IN" ".instances=[$A1VM, ($A1VM|.id=\"ocid1.instance.b\"), ($A1VM|.id=\"ocid1.instance.c\"|.\"lifecycle-state\"=\"STOPPED\")]"
run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "three instances with the name: stops and reports the real count" '[ $rc = 1 ] && grep -q "3 instances named model-room-test-1 exist" "$T/out" && ! grep -qi "integer expression" "$T/out"'
for m in error garbage nodata truncated; do
  state "$DEFAULT_IN" ".instance_list=\"$m\""; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
  check "instance list $m: STOP (never treated as zero), zero writes" '[ $rc = 1 ] && grep -qE "could not list instances|unexpected response listing instances" "$T/out" && [ "$(writes)" = 0 ] && ! grep -qi "integer expression" "$T/out"'
done
state "$DEFAULT_IN" ".instances=[$A1VM] | .instance_list=\"badsize\""; run bash "$S" discover > "$T/out" 2>&1; rc=$?
check "non-numeric OCPU in the response: STOP, no comparison on bad data" '[ $rc = 1 ] && grep -q "could not count A1 OCPUs" "$T/out"'
state "$DEFAULT_IN" '.limits_used={"cores":2,"mem":12}'; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "A1 in another compartment (limits used 2/12, root shows 0): STOP, zero writes" '[ $rc = 1 ] && grep -q "across the tenancy is 2 OCPU / 12 GB" "$T/out" && grep -q "A1 compute.*STOP" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" '.vbackups=[{},{},{}] | .backups=[{},{},{}]'; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "3 boot + 3 block volume backups = 6 (> 5): STOP, zero writes" '[ $rc = 1 ] && grep -q "existing 6 *STOP" "$T/out" && [ "$(writes)" = 0 ]'

echo "-- exact boot/block volume accounting"
state "$DEFAULT_IN" '.boots=[{"id":"ocid1.bv.a","display-name":"other-vm (Boot Volume)","size-in-gbs":100,"lifecycle-state":"AVAILABLE","freeform-tags":{}},{"id":"ocid1.bv.t","display-name":"gone","size-in-gbs":500,"lifecycle-state":"TERMINATED","freeform-tags":{}}] | .vols=[{"size-in-gbs":50,"lifecycle-state":"AVAILABLE"}]
  | .atts=[{"instance-id":"ocid1.instance.o","boot-volume-id":"ocid1.bv.a","lifecycle-state":"ATTACHED"}]'
run bash "$S" plan "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "100 boot + 50 block existing + 50 requested = 200 GB: VERIFIED (terminated ignored)" '[ $rc = 0 ] && grep -q "50 GB requested + 150 GB existing = 200 GB *VERIFIED" "$T/out"'
check "accounting uses allocations, not the image size" '! grep -qE "47694|46\.6|image size" "$T/out"'
state "$DEFAULT_IN" '.boots=[{"id":"ocid1.bv.a","display-name":"other-vm (Boot Volume)","size-in-gbs":110,"lifecycle-state":"AVAILABLE","freeform-tags":{}}] | .vols=[{"size-in-gbs":50,"lifecycle-state":"AVAILABLE"}]
  | .atts=[{"instance-id":"ocid1.instance.o","boot-volume-id":"ocid1.bv.a","lifecycle-state":"ATTACHED"}]'
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "160 existing + 50 requested = 210 GB: STOP, zero writes" '[ $rc = 1 ] && grep -q "50 + 160 = 210 GB *STOP" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" '.backups=[{},{},{},{},{},{}]'
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "6 existing volume backups (> 5 free): STOP, zero writes" '[ $rc = 1 ] && grep -q "existing 6 *STOP" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1
check "the launch requests exactly 50 GB at 10 VPU/GB" '[ "$(jq .launched_boot_gb "$T/state.json")" = 50 ] && grep -q "\"bootVolumeVpusPerGB\":10" "$T/log"'

echo "-- unknown cost eligibility"
state "$DEFAULT_IN"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" > "$T/out" 2>&1; rc=$?
check "default (IPv4 and VPU unverified): apply stops before ANY change" '[ $rc = 1 ] && grep -q "not every cost item is verified" "$T/out" && [ "$(writes)" = 0 ]'
check "both items reported UNKNOWN and the table says it is not a \$0 guarantee" 'grep -q "Public IPv4 (ephemeral).*UNKNOWN" "$T/out" && grep -q "performance 10 VPU/GB.*UNKNOWN" "$T/out" && grep -q "NOT a guarantee" "$T/out"'
state "$DEFAULT_IN"; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" --confirm-verified public-ipv4 > "$T/out" 2>&1; rc=$?
check "only one item confirmed: still stops, zero writes" '[ $rc = 1 ] && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN"; run bash "$S" plan "${IN[@]}" > "$T/out" 2>&1; rc=$?
check "plan reports apply would STOP when items are UNKNOWN" '[ $rc = 0 ] && grep -q "apply would STOP" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" '.limits="error"'; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "limits service unreadable: A1 quota UNKNOWN, stops even with confirmations" '[ $rc = 1 ] && grep -q "A1 quota.*UNKNOWN" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" '.limits={"cores":0,"mem":0}'; printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "no A1 quota left: STOP, zero writes" '[ $rc = 1 ] && grep -q "A1 quota.*STOP" "$T/out" && [ "$(writes)" = 0 ]'
state "$DEFAULT_IN" '.instances=[{"id":"ocid1.instance.o","display-name":"other","shape":"VM.Standard.A1.Flex","lifecycle-state":"RUNNING","shape-config":{"ocpus":2,"memory-in-gbs":12}}]'
printf 'yes\nyes\n' | run bash "$S" apply "${IN[@]}" "${OK[@]}" > "$T/out" 2>&1; rc=$?
check "A1 already at 2 OCPU / 12 GB: STOP, zero writes" '[ $rc = 1 ] && grep -q "A1 compute.*STOP" "$T/out" && [ "$(writes)" = 0 ]'

echo "-- SSH hardening script (from cloud-init.yaml) with a fake sshd"
H="$T/harden"; mkdir -p "$H"
python3 -c 'import sys,yaml; d=yaml.safe_load(open(sys.argv[1])); print([f["content"] for f in d["write_files"] if f["path"]=="/usr/local/sbin/modelroom-ssh-harden"][0], end="")' "$HERE/../cloud-init.yaml" > "$H/harden.sh"
cat > "$H/sshd" <<'F'
#!/bin/sh
# fake sshd -t: MODE=ok passes; MODE=base-bad always fails; MODE=hardened-bad fails once the drop-in exists
case "$FAKE_SSHD_MODE" in
  ok) exit 0;; base-bad) echo "bad base config" >&2; exit 1;;
  hardened-bad) [ -f "$SSHD_CONF_DIR/60-modelroom.conf" ] && { echo "bad option" >&2; exit 1; }; exit 0;;
esac
F
chmod +x "$H/sshd"
harden() {  # $1 = fake mode, $2 = authorized_keys content
  rm -rf "${H:?}/etc" "$H/status" "$H/status.err" "$H/reloaded"; mkdir -p "$H/etc"; printf '%s' "$2" > "$H/keys"
  env SSHD="$H/sshd" SSHD_CONF_DIR="$H/etc" AUTH_KEYS="$H/keys" STATUS_FILE="$H/status" RELOAD_CMD="touch $H/reloaded" FAKE_SSHD_MODE="$1" sh "$H/harden.sh" > "$T/out" 2>&1
}
harden ok "ssh-ed25519 AAAA test"; rc=$?
check "valid config: drop-in written, validated, reloaded" '[ $rc = 0 ] && [ -f "$H/etc/60-modelroom.conf" ] && [ -f "$H/reloaded" ] && grep -q "applied and reloaded" "$H/status" && grep -q "PasswordAuthentication no" "$H/etc/60-modelroom.conf"'
harden hardened-bad "ssh-ed25519 AAAA test"; rc=$?
check "hardened config fails sshd -t: drop-in removed, ssh NOT reloaded" '[ $rc = 0 ] && [ ! -f "$H/etc/60-modelroom.conf" ] && [ ! -f "$H/reloaded" ] && grep -q "failed validation" "$H/status"'
harden base-bad "ssh-ed25519 AAAA test"; rc=$?
check "existing config already invalid: nothing written, ssh NOT reloaded" '[ $rc = 0 ] && [ -z "$(ls -A "$H/etc")" ] && [ ! -f "$H/reloaded" ] && grep -q "does not validate" "$H/status"'
harden ok ""; rc=$?
check "no authorized key yet: nothing changed, ssh NOT reloaded (no lockout)" '[ $rc = 0 ] && [ -z "$(ls -A "$H/etc")" ] && [ ! -f "$H/reloaded" ] && grep -q "no authorized key" "$H/status"'
check "cloud-init never restarts ssh directly" '! grep -qE "systemctl,? +restart,? +ssh|service ssh restart" "$HERE/../cloud-init.yaml" && grep -q "^  - \\[/usr/local/sbin/modelroom-ssh-harden\\]" "$HERE/../cloud-init.yaml"'

echo "passed $pass, failed $fail"; [ "$fail" = 0 ]
