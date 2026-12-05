#!/usr/bin/env bash
# Model Room TEST server on Oracle Cloud Always Free (Moose, 2026-12-04). TEST ONLY.
#
# Run in Oracle Cloud Shell (already signed in; no API key). Modes:
#   discover            read-only: what exists (network, instances, A1 headroom, disks, image)
#   plan                read-only: every change apply would make, every cost check, the exact security-list diff
#   apply               launch the VM, then update the security list; asks you to type "yes" before each change
#   costs               read-only: this month's actual charges from the Usage API (must be $0.00)
#   rollback-network    restore the security list from a backup file written by apply (asks "yes")
#
# Options:
#   --home-ip A.B.C.D           your home IPv4; SSH is allowed only from A.B.C.D/32 (required for plan/apply)
#   --ssh-public-key FILE       your PUBLIC key (one line, e.g. modelroom_oracle.pub) (required for plan/apply)
#   --image standard|minimal    Canonical Ubuntu 24.04 (default standard) or 24.04 Minimal, aarch64
#   --security-list-id OCID     only if the subnet has more than one security list
#   --try-fault-domains         if AD-1 has no capacity, try FAULT-DOMAIN-1..3 once each (same shape), then stop
#   --show-ip                   print your home IP in full (default: masked, so the output is safe to share)
#   --backup FILE               rollback-network: the backup to restore
#
# Guarantees:
#   - discover, plan and costs only list/get: an oci() guard refuses any create/update/delete/launch in them.
#   - Nothing is created except ONE VM.Standard.A1.Flex (1 OCPU, 2 GB) with its default boot volume and an ephemeral
#     public IP, and the security-list rule changes. No VCN, subnet, gateway, route table, load balancer, NAT,
#     block volume, reserved IP, Vault or anything else.
#   - The VM is launched FIRST. No capacity -> it reports and stops; networking is never touched.
#   - A final $0 eligibility check runs immediately before each change; any failure stops the run.
#   - It never reads, prints or stores private keys, passwords, API credentials or application secrets.
#   - It never generates artificial CPU, network or memory load.
#   - It never calls a billing/subscription API and cannot upgrade the account (that is a console action).
set -euo pipefail

# ------------------------------------------------------------------------------------------------ settings
REGION_EXPECTED="us-sanjose-1"
VCN_NAME="model-room-vcn"
SUBNET_NAME="model-room-public-subnet"
INSTANCE_NAME="model-room-test-1"
SHAPE="VM.Standard.A1.Flex"
OCPUS=1
MEM_GB=2
BOOT_VPUS=10                       # default "Balanced"; higher VPUs cost money
FREE_A1_OCPU=2                     # Always Free ceiling used here (Oracle free-tier page, checked 2026-12-04)
FREE_A1_MEM_GB=12
FREE_BLOCK_GB=200                  # boot + block volumes, home region
TAGS='{"project":"model-room-test"}'
WORK="${HOME}/model-room-oci"      # backups and logs (Cloud Shell home persists)
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLOUD_INIT="${HERE}/cloud-init.yaml"

MODE="${1:-}"; shift || true
HOME_IP=""; PUBKEY=""; IMAGE_KIND="standard"; SECLIST_ID=""; TRY_FD=0; SHOW_IP=0; BACKUP=""
while [ $# -gt 0 ]; do
  case "$1" in
    --home-ip) HOME_IP="$2"; shift 2;;
    --ssh-public-key) PUBKEY="$2"; shift 2;;
    --image) IMAGE_KIND="$2"; shift 2;;
    --security-list-id) SECLIST_ID="$2"; shift 2;;
    --try-fault-domains) TRY_FD=1; shift;;
    --show-ip) SHOW_IP=1; shift;;
    --backup) BACKUP="$2"; shift 2;;
    *) echo "unknown option: $1" >&2; exit 2;;
  esac
done

say()  { printf '%s\n' "$*"; }
ok()   { printf '  [ok]   %s\n' "$*"; }
bad()  { printf '  [STOP] %s\n' "$*" >&2; exit 1; }
hdr()  { printf '\n== %s\n' "$*"; }
mask() { if [ "$SHOW_IP" = 1 ]; then cat; else sed -E 's/([0-9]{1,3}\.){3}[0-9]{1,3}\/32/<home-ip>\/32/g'; fi; }

# ------------------------------------------------------------------------------------------------ read-only guard
OCI_BIN="$(command -v oci || true)"
[ -n "$OCI_BIN" ] || bad "OCI CLI not found (run this in Oracle Cloud Shell)"
oci() {
  if [ "$MODE" != apply ] && [ "$MODE" != rollback-network ]; then
    local a
    for a in "$@"; do
      case "$a" in
        create|update|delete|launch|terminate|attach|detach|action|change-compartment|remove|add|put|patch)
          echo "read-only guard: refused 'oci $*' in mode '$MODE'" >&2; exit 90;;
      esac
    done
  fi
  "$OCI_BIN" "$@"
}

confirm() {                                    # apply / rollback only
  printf '\n  Type yes to %s: ' "$1"
  local ans; read -r ans
  [ "$ans" = yes ] || { say "  Not confirmed. Stopped; nothing more was changed."; exit 4; }
}

# ------------------------------------------------------------------------------------------------ input checks
need_inputs() {
  [[ "$HOME_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || bad "--home-ip A.B.C.D is required (your home IPv4)"
  case "$HOME_IP" in 0.*|10.*|127.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*) bad "--home-ip must be your PUBLIC address";; esac
  [ -f "$PUBKEY" ] || bad "--ssh-public-key FILE is required (your .pub file)"
  grep -q "PRIVATE KEY" "$PUBKEY" && bad "that file is a PRIVATE key. Use the .pub file; never upload the private key"
  [ "$(grep -c . "$PUBKEY")" = 1 ] || bad "the public key file must be one line"
  grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+) ' "$PUBKEY" || bad "not an OpenSSH public key"
  case "$IMAGE_KIND" in standard|minimal) ;; *) bad "--image must be standard or minimal";; esac
  [ -f "$CLOUD_INIT" ] || bad "cloud-init.yaml must sit next to this script"
  grep -Eiq '(password|secret|api[_-]?key|token|PRIVATE KEY)\s*[:=]' "$CLOUD_INIT" && bad "cloud-init.yaml appears to contain a secret; refusing"
  command -v jq >/dev/null || bad "jq is required"
}

# ------------------------------------------------------------------------------------------------ discovery
TENANCY="${OCI_TENANCY:-}"; AD=""; VCN_ID=""; SUBNET_ID=""; IMAGE_ID=""; IMAGE_NAME=""; IMAGE_GB=0
discover() {
  hdr "Account and region"
  [ -n "$TENANCY" ] || TENANCY="$(oci iam compartment list --all --compartment-id-in-subtree false --query 'data[0]."compartment-id"' --raw-output 2>/dev/null || true)"
  [[ "$TENANCY" == ocid1.tenancy.* ]] || bad "tenancy OCID not found; export OCI_TENANCY=<your tenancy OCID from Profile > Tenancy>"
  local region; region="$(oci iam region-subscription list --tenancy-id "$TENANCY" --query 'data[?"is-home-region"]|[0]."region-name"' --raw-output)"
  [ "$region" = "$REGION_EXPECTED" ] || bad "home region is '$region', expected $REGION_EXPECTED"
  ok "home region $region; compartment = root (tenancy)"
  AD="$(oci iam availability-domain list --compartment-id "$TENANCY" --query 'data[0].name' --raw-output)"
  local n_ad; n_ad="$(oci iam availability-domain list --compartment-id "$TENANCY" --query 'length(data)' --raw-output)"
  ok "availability domains: $n_ad (using ${AD##*:})"

  hdr "Network (reused, never created)"
  local vcns; vcns="$(oci network vcn list --compartment-id "$TENANCY" --all --display-name "$VCN_NAME" --lifecycle-state AVAILABLE)"
  [ "$(jq '.data|length' <<<"${vcns:-"{\"data\":[]}"}")" = 1 ] || bad "expected exactly one VCN named $VCN_NAME"
  VCN_ID="$(jq -r '.data[0].id' <<<"$vcns")"; ok "VCN $VCN_NAME"
  local subs; subs="$(oci network subnet list --compartment-id "$TENANCY" --vcn-id "$VCN_ID" --all --display-name "$SUBNET_NAME" --lifecycle-state AVAILABLE)"
  [ "$(jq '.data|length' <<<"${subs:-"{\"data\":[]}"}")" = 1 ] || bad "expected exactly one subnet named $SUBNET_NAME"
  SUBNET_ID="$(jq -r '.data[0].id' <<<"$subs")"
  [ "$(jq -r '.data[0]."prohibit-public-ip-on-vnic"' <<<"$subs")" = false ] || bad "subnet does not allow public IPs"
  ok "subnet $SUBNET_NAME (public)"
  local rt; rt="$(oci network route-table get --rt-id "$(jq -r '.data[0]."route-table-id"' <<<"$subs")")"
  local igw_id; igw_id="$(jq -r '.data."route-rules"[]|select(.destination=="0.0.0.0/0")|."network-entity-id"' <<<"$rt" | head -1)"
  [[ "$igw_id" == ocid1.internetgateway.* ]] || bad "route table has no 0.0.0.0/0 route to an internet gateway"
  [ "$(oci network internet-gateway get --ig-id "$igw_id" --query 'data."is-enabled"' --raw-output)" = true ] || bad "internet gateway is disabled"
  ok "route 0.0.0.0/0 -> internet gateway (enabled)"
  local sl_ids; sl_ids="$(jq -r '.data[0]."security-list-ids"[]' <<<"$subs")"
  if [ -z "$SECLIST_ID" ]; then
    [ "$(grep -c . <<<"$sl_ids")" = 1 ] || bad "subnet has several security lists; pass --security-list-id"
    SECLIST_ID="$sl_ids"
  fi
  grep -qx "$SECLIST_ID" <<<"$sl_ids" || bad "--security-list-id is not attached to the subnet"
  ok "security list $(oci network security-list get --security-list-id "$SECLIST_ID" --query 'data."display-name"' --raw-output)"

  hdr "Existing instances (any not terminated)"
  local inst; inst="$(oci compute instance list --compartment-id "$TENANCY" --all)"
  jq -r '.data[]|select(."lifecycle-state"!="TERMINATED")|"  - \(."display-name") | \(.shape) | \(."shape-config".ocpus // "?") OCPU \(."shape-config"."memory-in-gbs" // "?") GB | \(."lifecycle-state")"' <<<"$inst"
  A1_USED_OCPU="$(jq '[.data[]|select(."lifecycle-state"!="TERMINATED" and .shape=="VM.Standard.A1.Flex")|."shape-config".ocpus]|add // 0' <<<"$inst")"
  A1_USED_MEM="$(jq '[.data[]|select(."lifecycle-state"!="TERMINATED" and .shape=="VM.Standard.A1.Flex")|."shape-config"."memory-in-gbs"]|add // 0' <<<"$inst")"
  EXISTING_ID="$(jq -r --arg n "$INSTANCE_NAME" '[.data[]|select(."display-name"==$n and ."lifecycle-state"!="TERMINATED")][0].id // empty' <<<"$inst")"
  ok "A1 already in use: $A1_USED_OCPU OCPU, $A1_USED_MEM GB"
  [ -z "$EXISTING_ID" ] || ok "$INSTANCE_NAME already exists ($(jq -r --arg i "$EXISTING_ID" '.data[]|select(.id==$i)|."lifecycle-state"' <<<"$inst")); it will not be created again"

  hdr "A1 headroom in ${AD##*:} (Oracle limits service)"
  for lim in standard-a1-core-count standard-a1-memory-count; do
    oci limits resource-availability get --service-name compute --limit-name "$lim" --compartment-id "$TENANCY" --availability-domain "$AD" \
      --query 'data.{available:available,used:used}' --output table 2>/dev/null | sed "s/^/  $lim /" || say "  $lim: not reported"
  done
  say "  (This shows quota, not physical capacity. Oracle can still answer 'Out of host capacity'.)"

  hdr "Disk (boot + block volumes vs ${FREE_BLOCK_GB} GB free)"
  BOOT_GB="$(oci bv boot-volume list --compartment-id "$TENANCY" --availability-domain "$AD" --all --query 'data[?"lifecycle-state"!=`TERMINATED`]."size-in-gbs"' 2>/dev/null | jq 'add // 0')"
  BLOCK_GB="$(oci bv volume list --compartment-id "$TENANCY" --all --query 'data[?"lifecycle-state"!=`TERMINATED`]."size-in-gbs"' 2>/dev/null | jq 'add // 0')"
  ok "in use: boot $BOOT_GB GB + block $BLOCK_GB GB"

  hdr "Image (Oracle platform image, Arm)"
  local ver="24.04"; [ "$IMAGE_KIND" = minimal ] && ver="24.04 Minimal"
  local imgs; imgs="$(oci compute image list --compartment-id "$TENANCY" --operating-system "Canonical Ubuntu" --operating-system-version "$ver" \
    --shape "$SHAPE" --sort-by TIMECREATED --sort-order DESC --all)"
  IMAGE_ID="$(jq -r '[.data[]|select(."display-name"|test("aarch64"))][0].id // empty' <<<"$imgs")"
  IMAGE_NAME="$(jq -r '[.data[]|select(."display-name"|test("aarch64"))][0]."display-name" // empty' <<<"$imgs")"
  [ -n "$IMAGE_ID" ] || bad "no Canonical Ubuntu $ver aarch64 platform image found for $SHAPE"
  local mbs; mbs="$(jq -r --arg i "$IMAGE_ID" '.data[]|select(.id==$i)|."size-in-mbs"' <<<"$imgs")"
  IMAGE_GB=$(( (mbs + 1023) / 1024 ))
  ok "$IMAGE_NAME (platform image; default boot volume about ${IMAGE_GB} GB)"
}

# ------------------------------------------------------------------------------------------------ cost
price() {                                      # informational list price (Oracle Cost Estimator), never a gate
  curl -s --max-time 8 "https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?partNumber=$1&currencyCode=USD" 2>/dev/null \
    | jq -r '[.items[0].currencyCodeLocalizations[0].prices[]? | select(.model=="PAY_AS_YOU_GO") | .value][0] // "unavailable"' 2>/dev/null || echo unavailable
}

cost_report() {
  hdr "Cost of every planned resource"
  local h=744                                  # hours in a 31-day month
  printf '  %-34s %-26s %-20s %s\n' "Resource" "Monthly usage" "Always Free allowance" "Expected cost"
  printf '  %-34s %-26s %-20s %s\n' "A1 OCPU (list \$$(price B93113)/OCPU-h)" "$((OCPUS*h)) OCPU-h (+existing $(( ${A1_USED_OCPU%.*}*h )))" "1,500 OCPU-h" "\$0.00"
  printf '  %-34s %-26s %-20s %s\n' "A1 memory (list \$$(price B93114)/GB-h)" "$((MEM_GB*h)) GB-h (+existing $(( ${A1_USED_MEM%.*}*h )))" "9,000 GB-h" "\$0.00"
  printf '  %-34s %-26s %-20s %s\n' "Boot volume storage (list \$$(price B91961)/GB-mo)" "${IMAGE_GB} GB (+existing $((BOOT_GB+BLOCK_GB)))" "200 GB total" "\$0.00"
  printf '  %-34s %-26s %-20s %s\n' "Boot volume performance (10 VPU)" "default Balanced, ${BOOT_VPUS} VPU/GB" "included" "\$0.00"
  printf '  %-34s %-26s %-20s %s\n' "Public IPv4 (ephemeral)" "1, attached to the VM" "no price-list line" "\$0.00 (confirm in costs)"
  printf '  %-34s %-26s %-20s %s\n' "Outbound data" "a few GB" "10 TB" "\$0.00"
  printf '  %-34s %-26s %-20s %s\n' "Security list rule changes" "-" "no charge" "\$0.00"
  say "  List prices are shown only for reference; Always Free usage is billed at \$0. The gate is the eligibility check."
  say "  After launch, run '$0 costs' on day 2 and day 7: it must report \$0.00."
}

eligible() {                                   # FINAL $0 eligibility check, run right before a change
  local what="$1"
  hdr "Final \$0 eligibility check: $what"
  local cfg; cfg="$("$OCI_BIN" iam region-subscription list --tenancy-id "$TENANCY" --query 'data[?"is-home-region"]|[0]."region-name"' --raw-output)"
  [ "$cfg" = "$REGION_EXPECTED" ] || bad "not the home region"; ok "home region $cfg"
  if [ "$what" = instance ]; then
    [ "$SHAPE" = "VM.Standard.A1.Flex" ] || bad "shape is not VM.Standard.A1.Flex"; ok "shape $SHAPE"
    awk -v u="$A1_USED_OCPU" -v n="$OCPUS" -v f="$FREE_A1_OCPU" 'BEGIN{exit !(u+n<=f)}' || bad "A1 OCPUs would exceed $FREE_A1_OCPU"
    awk -v u="$A1_USED_MEM" -v n="$MEM_GB" -v f="$FREE_A1_MEM_GB" 'BEGIN{exit !(u+n<=f)}' || bad "A1 memory would exceed $FREE_A1_MEM_GB GB"
    ok "A1 total after launch: $(awk -v u="$A1_USED_OCPU" -v n="$OCPUS" 'BEGIN{print u+n}') OCPU / $(awk -v u="$A1_USED_MEM" -v n="$MEM_GB" 'BEGIN{print u+n}') GB (free ceiling $FREE_A1_OCPU / $FREE_A1_MEM_GB)"
    [ $((BOOT_GB + BLOCK_GB + IMAGE_GB)) -le "$FREE_BLOCK_GB" ] || bad "disks would exceed $FREE_BLOCK_GB GB"
    ok "disk total after launch: $((BOOT_GB + BLOCK_GB + IMAGE_GB)) GB of $FREE_BLOCK_GB"
    [ "$BOOT_VPUS" = 10 ] || bad "boot volume performance must stay at 10 VPU/GB"; ok "boot performance 10 VPU/GB (default)"
    ok "on-demand only: no preemptible, capacity reservation or dedicated host; ephemeral public IP only"
    [[ "$IMAGE_NAME" == Canonical-Ubuntu-24.04*aarch64* ]] || bad "image is not a Canonical Ubuntu 24.04 aarch64 platform image"; ok "platform image $IMAGE_NAME"
  else
    ok "security list changes have no charge"
  fi
  ok "no billing or subscription API is called; account tier is not changed"
}

costs() {
  discover_tenancy_only
  hdr "Charges this month (Usage API, read-only)"
  local start end; start="$(date -u +%Y-%m-01)T00:00:00Z"; end="$(date -u -d tomorrow +%Y-%m-%d)T00:00:00Z"
  local r; r="$(oci usage-api usage-summary request-summarized-usages --tenant-id "$TENANCY" --time-usage-started "$start" \
    --time-usage-ended "$end" --granularity DAILY --query-type COST --group-by '["service"]')"
  jq -r '[.data.items[]|{s:.service,c:(."computed-amount"//0)}]|group_by(.s)|map({s:.[0].s,c:(map(.c)|add)})|.[]|"  \(.s): $\(.c)"' <<<"$r"
  local total; total="$(jq '[.data.items[]."computed-amount"//0]|add // 0' <<<"$r")"
  say "  TOTAL $start .. now: \$$total"
  awk -v t="$total" 'BEGIN{exit !(t+0==0)}' && ok "\$0.00" || bad "charges are not zero: stop and check Cost Analysis"
}
discover_tenancy_only() {
  [ -n "$TENANCY" ] || TENANCY="$(oci iam compartment list --all --compartment-id-in-subtree false --query 'data[0]."compartment-id"' --raw-output 2>/dev/null || true)"
  [[ "$TENANCY" == ocid1.tenancy.* ]] || bad "tenancy OCID not found; export OCI_TENANCY=..."
}

# ------------------------------------------------------------------------------------------------ security list
new_rules() {                                  # stdin: current ingress rules JSON -> desired ingress rules JSON
  jq --arg src "$HOME_IP/32" '
    def port($p): (.protocol=="6") and ((."tcp-options"."destination-port-range".min // -1) == $p) and ((."tcp-options"."destination-port-range".max // -1) == $p);
    def rule($p; $s; $d): {protocol:"6", source:$s, "source-type":"CIDR_BLOCK", "is-stateless":false, description:$d,
                           "tcp-options":{"destination-port-range":{min:$p, max:$p}}};
    (map(if port(22) then .source = $src | ."source-type" = "CIDR_BLOCK" else . end)
     | reduce .[] as $x ([]; if any(.[]; . == $x) then . else . + [$x] end)) as $r     # dedupe, order kept
    | $r
    + (if any($r[]; port(22)) then [] else [rule(22; $src; "SSH from home only (model-room-test)")] end)
    + (if any($r[]; port(80) and .source=="0.0.0.0/0") then [] else [rule(80; "0.0.0.0/0"; "HTTP for certificate and redirect (model-room-test)")] end)
    + (if any($r[]; port(443) and .source=="0.0.0.0/0") then [] else [rule(443; "0.0.0.0/0"; "HTTPS (model-room-test)")] end)'
}

camel() {                                      # CLI output keys (kebab-case) -> API input keys (camelCase)
  jq 'walk(if type == "object" then with_entries(.key |= (split("-") | .[0] + (.[1:] | map((.[:1] | ascii_upcase) + .[1:]) | join("")))) else . end)'
}

seclist_plan() {
  hdr "Security list: exact before/after (ingress; egress is never changed)"
  mkdir -p "$WORK/plan"
  local cur; cur="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  jq -S '.data."ingress-security-rules"' <<<"$cur" > "$WORK/plan/ingress.before.json"
  jq -S '.data."ingress-security-rules"' <<<"$cur" | new_rules | jq -S . > "$WORK/plan/ingress.after.json"
  if diff -q "$WORK/plan/ingress.before.json" "$WORK/plan/ingress.after.json" >/dev/null; then
    ok "rules already match; nothing to change"
  else
    diff -u --label before --label after "$WORK/plan/ingress.before.json" "$WORK/plan/ingress.after.json" | mask || true
  fi
}

seclist_apply() {
  local stamp; stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$WORK/backups" "$WORK/plan"
  local raw; raw="$("$OCI_BIN" network security-list get --security-list-id "$SECLIST_ID")"
  local etag; etag="$(jq -r '.etag' <<<"$raw")"
  local backup="$WORK/backups/security-list-${stamp}.json"
  jq '{"security-list-id": .data.id, "display-name": .data."display-name", etag: .etag,
       "ingress-security-rules": .data."ingress-security-rules", "egress-security-rules": .data."egress-security-rules"}' <<<"$raw" > "$backup"
  chmod 600 "$backup"
  ok "full backup of the current rules (ingress + egress): $backup"
  jq -S '."ingress-security-rules"' "$backup" > "$WORK/plan/ingress.before.json"
  jq -S '."ingress-security-rules"' "$backup" | new_rules | jq -S . > "$WORK/plan/ingress.after.json"
  if diff -q "$WORK/plan/ingress.before.json" "$WORK/plan/ingress.after.json" >/dev/null; then ok "rules already match; nothing to change"; return; fi
  diff -u --label before --label after "$WORK/plan/ingress.before.json" "$WORK/plan/ingress.after.json" | mask || true
  say "  Rollback for this exact change: $0 rollback-network --backup $backup"
  eligible "security list"
  confirm "apply this security-list change"
  camel < "$WORK/plan/ingress.after.json" > "$WORK/plan/ingress.after.api.json"
  jq '."egress-security-rules"' "$backup" | camel > "$WORK/plan/egress.unchanged.api.json"
  "$OCI_BIN" network security-list update --security-list-id "$SECLIST_ID" --if-match "$etag" --force \
    --ingress-security-rules "file://$WORK/plan/ingress.after.api.json" \
    --egress-security-rules "file://$WORK/plan/egress.unchanged.api.json" >/dev/null
  local now; now="$("$OCI_BIN" network security-list get --security-list-id "$SECLIST_ID" --query 'data."ingress-security-rules"' | jq -S .)"
  diff -q <(echo "$now") "$WORK/plan/ingress.after.json" >/dev/null || bad "security list does not read back as planned; roll back with the command above"
  [ "$("$OCI_BIN" network security-list get --security-list-id "$SECLIST_ID" --query 'data."egress-security-rules"' | jq -S -c .)" = "$(jq -S -c '."egress-security-rules"' "$backup")" ] \
    || bad "egress rules changed unexpectedly; roll back with the command above"
  ok "security list updated and verified (egress unchanged)"
}

rollback_network() {
  [ -f "$BACKUP" ] || bad "--backup FILE is required"
  SECLIST_ID="$(jq -r '."security-list-id"' "$BACKUP")"
  hdr "Roll back security list $(jq -r '."display-name"' "$BACKUP") to $BACKUP"
  local raw; raw="$("$OCI_BIN" network security-list get --security-list-id "$SECLIST_ID")"
  diff -u --label current --label backup <(jq -S '.data."ingress-security-rules"' <<<"$raw") <(jq -S '."ingress-security-rules"' "$BACKUP") | mask || true
  diff -u --label current-egress --label backup-egress <(jq -S '.data."egress-security-rules"' <<<"$raw") <(jq -S '."egress-security-rules"' "$BACKUP") || true
  confirm "restore these rules exactly as backed up"
  mkdir -p "$WORK/plan"
  jq '."ingress-security-rules"' "$BACKUP" | camel > "$WORK/plan/rollback.ingress.api.json"
  jq '."egress-security-rules"' "$BACKUP" | camel > "$WORK/plan/rollback.egress.api.json"
  "$OCI_BIN" network security-list update --security-list-id "$SECLIST_ID" --if-match "$(jq -r .etag <<<"$raw")" --force \
    --ingress-security-rules "file://$WORK/plan/rollback.ingress.api.json" \
    --egress-security-rules "file://$WORK/plan/rollback.egress.api.json" >/dev/null
  local back; back="$("$OCI_BIN" network security-list get --security-list-id "$SECLIST_ID")"
  [ "$(jq -S -c '.data."ingress-security-rules"' <<<"$back")" = "$(jq -S -c '."ingress-security-rules"' "$BACKUP")" ] \
    && [ "$(jq -S -c '.data."egress-security-rules"' <<<"$back")" = "$(jq -S -c '."egress-security-rules"' "$BACKUP")" ] \
    || bad "rules do not read back identical to the backup"
  ok "restored and verified identical to the backup"
}

# ------------------------------------------------------------------------------------------------ instance
instance_plan() {
  hdr "Instance"
  if [ -n "${EXISTING_ID:-}" ]; then ok "$INSTANCE_NAME exists; skipped"; return; fi
  say "  would launch: $INSTANCE_NAME | $SHAPE $OCPUS OCPU / $MEM_GB GB | $IMAGE_NAME | ${AD##*:} | subnet $SUBNET_NAME"
  say "                default boot volume (~${IMAGE_GB} GB, ${BOOT_VPUS} VPU/GB) | ephemeral public IPv4 | on-demand"
  say "                Oracle Cloud Agent: Compute Instance Monitoring ENABLED | first-boot setup: cloud-init.yaml (no secrets)"
  say "                SSH key: your public key ($(awk '{print $1}' "$PUBKEY"), fingerprint $(ssh-keygen -lf "$PUBKEY" 2>/dev/null | awk '{print $2}'))"
  say "                tags $TAGS"
}

launch_once() {                                # $1 = optional fault domain; returns 0 ok, 3 no capacity, 1 other error
  local fd_args=(); [ -n "${1:-}" ] && fd_args=(--fault-domain "$1")
  local err="$WORK/launch.err"; mkdir -p "$WORK"
  if "$OCI_BIN" compute instance launch --compartment-id "$TENANCY" --availability-domain "$AD" "${fd_args[@]}" \
      --display-name "$INSTANCE_NAME" --shape "$SHAPE" --shape-config "{\"ocpus\":$OCPUS,\"memoryInGBs\":$MEM_GB}" \
      --source-details "{\"sourceType\":\"image\",\"imageId\":\"$IMAGE_ID\",\"bootVolumeVpusPerGB\":$BOOT_VPUS}" \
      --subnet-id "$SUBNET_ID" --assign-public-ip true --ssh-authorized-keys-file "$PUBKEY" --user-data-file "$CLOUD_INIT" \
      --agent-config '{"isMonitoringDisabled":false,"isManagementDisabled":false,"pluginsConfig":[{"name":"Compute Instance Monitoring","desiredState":"ENABLED"}]}' \
      --freeform-tags "$TAGS" --wait-for-state RUNNING --max-wait-seconds 1200 > "$WORK/launch.json" 2> "$err"; then
    return 0
  fi
  if grep -qiE "out of (host )?capacity|OutOfCapacity|insufficient capacity" "$err"; then return 3; fi
  sed -E 's/"opc-request-id": "[^"]*"/"opc-request-id": "..."/' "$err" >&2
  return 1
}

instance_apply() {
  hdr "Instance"
  if [ -n "${EXISTING_ID:-}" ]; then ok "$INSTANCE_NAME exists; skipped"; return 0; fi
  instance_plan
  eligible instance
  confirm "launch $INSTANCE_NAME"
  local tries=(""); [ "$TRY_FD" = 1 ] && tries=(FAULT-DOMAIN-1 FAULT-DOMAIN-2 FAULT-DOMAIN-3)
  local fd rc
  for fd in "${tries[@]}"; do
    rc=0; launch_once "$fd" || rc=$?
    if [ "$rc" = 0 ]; then break; fi
    if [ "$rc" = 3 ]; then say "  Oracle: out of host capacity for $SHAPE in ${AD##*:}${fd:+ $fd}."; continue; fi
    bad "launch failed (see the error above). Networking was not changed."
  done
  if [ "$rc" = 3 ]; then
    hdr "STOPPED: no A1 capacity"
    say "  Oracle has no free A1 capacity in ${AD##*:} right now$([ "$TRY_FD" = 1 ] && echo ' (all three fault domains tried)')."
    say "  Nothing was created and networking was NOT changed. No other shape was tried."
    say "  Options (each needs Moose's OK): run apply again later; --try-fault-domains; a scheduled retry."
    exit 3
  fi
  EXISTING_ID="$(jq -r '.data.id' "$WORK/launch.json")"
  verify_instance
}

verify_instance() {
  hdr "Verify what was created (actual, not planned)"
  local i; i="$("$OCI_BIN" compute instance get --instance-id "$EXISTING_ID")"
  [ "$(jq -r '.data.shape' <<<"$i")" = "$SHAPE" ] || bad "shape differs"
  [ "$(jq -r '.data."shape-config".ocpus' <<<"$i")" = "$OCPUS.0" ] || [ "$(jq -r '.data."shape-config".ocpus' <<<"$i")" = "$OCPUS" ] || bad "OCPUs differ"
  ok "shape $(jq -r '.data.shape' <<<"$i"), $(jq -r '.data."shape-config".ocpus' <<<"$i") OCPU, $(jq -r '.data."shape-config"."memory-in-gbs"' <<<"$i") GB, $(jq -r '.data."lifecycle-state"' <<<"$i")"
  [ "$(jq -r '.data."preemptible-instance-config" // "none"' <<<"$i")" = none ] || bad "instance is preemptible"
  local bva; bva="$("$OCI_BIN" compute boot-volume-attachment list --availability-domain "$AD" --compartment-id "$TENANCY" --instance-id "$EXISTING_ID")"
  local bv; bv="$("$OCI_BIN" bv boot-volume get --boot-volume-id "$(jq -r '.data[0]."boot-volume-id"' <<<"$bva")")"
  ok "boot volume $(jq -r '.data."size-in-gbs"' <<<"$bv") GB, $(jq -r '.data."vpus-per-gb"' <<<"$bv") VPU/GB"
  [ "$(jq -r '.data."vpus-per-gb"' <<<"$bv")" = 10 ] || bad "boot volume performance is not 10 VPU/GB"
  local va; va="$("$OCI_BIN" compute vnic-attachment list --compartment-id "$TENANCY" --instance-id "$EXISTING_ID")"
  local vnic; vnic="$("$OCI_BIN" network vnic get --vnic-id "$(jq -r '.data[0]."vnic-id"' <<<"$va")")"
  local pip; pip="$(jq -r '.data."public-ip"' <<<"$vnic")"
  local life; life="$("$OCI_BIN" network public-ip get --public-ip-address "$pip" --query 'data.lifetime' --raw-output)"
  [ "$life" = EPHEMERAL ] || bad "public IP is not ephemeral"
  ok "public IPv4 $pip (EPHEMERAL)"
  say "  Next: point DuckDNS at $pip; then SSH in: ssh -i ~/.ssh/modelroom_oracle ubuntu@$pip"
}

# ------------------------------------------------------------------------------------------------ main
mkdir -p "$WORK"
case "$MODE" in
  discover) discover ;;
  plan)     need_inputs; discover; instance_plan; seclist_plan; cost_report; eligible instance; eligible "security list"
            say ""; say "Plan only: nothing was changed." ;;
  apply)    need_inputs; discover; cost_report
            instance_apply            # FIRST: no capacity -> stops here, networking untouched
            seclist_apply
            say ""; say "Done. Run '$0 costs' on day 2 and day 7." ;;
  costs)    costs ;;
  rollback-network) rollback_network ;;
  *) sed -n '2,30p' "$0"; exit 2 ;;
esac
