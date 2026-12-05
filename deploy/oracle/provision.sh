#!/usr/bin/env bash
# Model Room TEST server on Oracle Cloud Always Free (Moose, 2026-12-04; revised after review). TEST ONLY.
#
# Run in Oracle Cloud Shell (already signed in; no API key). Modes:
#   discover            read-only: network, every security list on the subnet, instances, leftovers, A1 headroom, disks
#   plan                read-only: preflight checks, exact security-list diff, cost/eligibility table, launch details
#   apply               1) preflight (stops on any STOP or UNKNOWN), 2) back up + restrict the security list (diff, "yes"),
#                       3) final eligibility check + launch (diff of what is created, "yes"), 4) verify what exists
#   costs               read-only: this month's actual charges from the Usage API
#   rollback-network    restore a security list exactly from a backup written by apply ("yes")
#
# Options:
#   --home-ip A.B.C.D           your home IPv4 (SSH allowed only from A.B.C.D/32)          (plan, apply)
#   --ssh-public-key FILE       your PUBLIC key, one line (e.g. modelroom_oracle.pub)        (plan, apply)
#   --image standard|minimal    Canonical Ubuntu 24.04 (default) or 24.04 Minimal, aarch64
#   --try-fault-domains         on "out of capacity", try FAULT-DOMAIN-1..3 once each (same shape), then stop
#   --confirm-verified ITEM     you verified an UNKNOWN cost item yourself (repeatable): public-ipv4, boot-performance
#   --show-ip                   print your home IP in full (default: masked, so output is safe to share)
#   --backup FILE               rollback-network: the backup to restore
#
# Guarantees:
#   - discover, plan and costs only list/get: every oci call goes through a guard that refuses any write verb there.
#   - Nothing is created except ONE VM.Standard.A1.Flex (1 OCPU, 2 GB) with a 50 GB boot volume and an ephemeral
#     public IP. The VCN, subnet, gateway and route table are never changed. No load balancer, NAT, block volume,
#     reserved IP, Vault, backups or anything else.
#   - SSH is restricted to your home IP BEFORE the VM exists. Ambiguous or conflicting SSH rules stop the run for review.
#   - "Always Free eligible" is a check against Oracle's published limits, not a guarantee of $0. Anything that cannot
#     be verified is reported UNKNOWN and stops the run before any change, unless you pass --confirm-verified for it.
#   - A prior partial run (VM in any state, leftover boot volume, network already changed) is detected; never a
#     duplicate VM.
#   - It never reads, prints or stores private keys, passwords, API credentials or application secrets.
#   - It never generates artificial CPU, network or memory load.
#   - It never calls a billing or subscription API and cannot upgrade the account (that is a console action).
set -euo pipefail

# ------------------------------------------------------------------------------------------------ settings
REGION_EXPECTED="us-sanjose-1"
VCN_NAME="model-room-vcn"
SUBNET_NAME="model-room-public-subnet"
INSTANCE_NAME="model-room-test-1"
TAG_KEY="project"; TAG_VAL="model-room-test"; TAGS="{\"$TAG_KEY\":\"$TAG_VAL\"}"
SHAPE="VM.Standard.A1.Flex"
OCPUS=1
MEM_GB=2
BOOT_GB_REQUEST=50                 # requested explicitly, so the accounting is exact (Oracle's default is about 47-50 GB)
BOOT_VPUS=10                       # Oracle's default "Balanced" performance
FREE_A1_OCPU=2                     # Always Free: 1,500 OCPU-h + 9,000 GB-h a month = 2 OCPU / 12 GB
FREE_A1_MEM_GB=12                  #   (Oracle "Always Free Resources" page, checked 2026-12-04)
FREE_BLOCK_GB=200                  # boot + block volumes, home region (same page)
FREE_BACKUPS=5
WORK="${HOME}/model-room-oci"      # backups, plans, journal (Cloud Shell home persists)
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLOUD_INIT="${HERE}/cloud-init.yaml"

MODE="${1:-}"; shift || true
HOME_IP=""; PUBKEY=""; IMAGE_KIND="standard"; TRY_FD=0; SHOW_IP=0; BACKUP=""; CONFIRMED=" "
while [ $# -gt 0 ]; do
  case "$1" in
    --home-ip) HOME_IP="$2"; shift 2;;
    --ssh-public-key) PUBKEY="$2"; shift 2;;
    --image) IMAGE_KIND="$2"; shift 2;;
    --try-fault-domains) TRY_FD=1; shift;;
    --confirm-verified) CONFIRMED="$CONFIRMED$2 "; shift 2;;
    --show-ip) SHOW_IP=1; shift;;
    --backup) BACKUP="$2"; shift 2;;
    *) echo "unknown option: $1" >&2; exit 2;;
  esac
done

say()  { printf '%s\n' "$*"; }
ok()   { printf '  [ok]   %s\n' "$*"; }
note() { printf '  [note] %s\n' "$*"; }
bad()  { printf '  [STOP] %s\n' "$*" >&2; exit 1; }
hdr()  { printf '\n== %s\n' "$*"; }
mask() { if [ "$SHOW_IP" = 1 ]; then cat; else sed -E 's#([0-9]{1,3}\.){3}[0-9]{1,3}/32#<home-ip>/32#g'; fi; }   # every /32 host masked
EMPTY='{"data":[]}'
isnum() { [[ "${1:-}" =~ ^[0-9]+([.][0-9]+)?$ ]]; }   # validate before any numeric comparison

# ------------------------------------------------------------------------------------------------ read-only guard
OCI_BIN="$(command -v oci || true)"
[ -n "$OCI_BIN" ] || bad "OCI CLI not found (run this in Oracle Cloud Shell)"
oci() {                                        # EVERY Oracle call goes through here
  if [ "$MODE" != apply ] && [ "$MODE" != rollback-network ]; then
    local a
    for a in "$@"; do
      case "$a" in
        create|update|delete|launch|terminate|attach|detach|action|change-compartment|remove|add|put|patch|copy|restore)
          echo "read-only guard: refused 'oci $*' in mode '$MODE'" >&2; exit 90;;
      esac
    done
  fi
  "$OCI_BIN" "$@"
}

# List calls: the OCI CLI prints NOTHING (not {"data":[]}) when a list has zero items. Empty output is zero items.
# A failed call or anything that is not JSON with a "data" array STOPS the run: never assume "none" on an error.
oci_list() {                                   # $1 = what is listed (for messages); rest = oci args (a "list" command)
  local what="$1"; shift
  local out rc=0 errf; errf="$(mktemp)"
  out="$(oci "$@" 2>"$errf")" || rc=$?
  if [ "$rc" != 0 ]; then
    sed -E 's/"opc-request-id": "[^"]*"/"opc-request-id": "..."/' "$errf" | head -5 >&2; rm -f "$errf"
    [ "$rc" = 90 ] && exit 90
    bad "could not list $what (oci exit $rc); not assuming there are none"
  fi
  rm -f "$errf"
  if [ -z "${out//[[:space:]]/}" ]; then printf '%s\n' "$EMPTY"; return 0; fi
  jq -e 'type == "object" and (.data | type == "array")' <<<"$out" >/dev/null 2>&1 \
    || bad "unexpected response listing $what (not JSON with a data list); not assuming there are none"
  printf '%s\n' "$out"
}

count_of() {                                   # $1 = json, $2 = jq filter producing a number; validated
  local n; n="$(jq -r "$2" <<<"$1" 2>/dev/null || true)"
  isnum "$n" || bad "could not count ${3:-items} from the OCI response (got '${n}')"
  printf '%s' "$n"
}

confirm() {                                    # apply / rollback only
  printf '\n  Type yes to %s: ' "$1"
  local ans=""; read -r ans || true
  [ "$ans" = yes ] || { say "  Not confirmed. Stopped here."; exit 4; }
}

journal() {                                    # local record of what apply did, for re-runs and rollback
  mkdir -p "$WORK"; printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$WORK/journal.log"
}

lock() {
  mkdir -p "$WORK"; exec 8>"$WORK/.lock"
  if command -v flock >/dev/null; then flock -n 8 || bad "another provision.sh run is in progress"; fi
}

# ------------------------------------------------------------------------------------------------ input checks
need_inputs() {
  [[ "$HOME_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || bad "--home-ip A.B.C.D is required (your home IPv4)"
  case "$HOME_IP" in 0.*|10.*|127.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*|100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*)
    bad "--home-ip must be your PUBLIC address";; esac
  [ -f "$PUBKEY" ] || bad "--ssh-public-key FILE is required (your .pub file)"
  grep -q "PRIVATE KEY" "$PUBKEY" && bad "that file is a PRIVATE key. Use the .pub file; never upload the private key"
  [ "$(grep -c . "$PUBKEY")" = 1 ] || bad "the public key file must be one line"
  grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp[0-9]+) ' "$PUBKEY" || bad "not an OpenSSH public key"
  case "$IMAGE_KIND" in standard|minimal) ;; *) bad "--image must be standard or minimal";; esac
  [ -f "$CLOUD_INIT" ] || bad "cloud-init.yaml must sit next to this script"
  grep -Eiq '(password|secret|api[_-]?key|token|PRIVATE KEY)[[:space:]]*[:=]' "$CLOUD_INIT" && bad "cloud-init.yaml appears to contain a secret; refusing"
  command -v jq >/dev/null || bad "jq is required"
}

# ------------------------------------------------------------------------------------------------ discovery
TENANCY="${OCI_TENANCY:-}"; AD=""; VCN_ID=""; SUBNET_ID=""; SECLIST_ID=""; SL_IDS=""; IMAGE_ID=""; IMAGE_NAME=""
EXISTING_ID=""; EXISTING_STATE=""; A1_USED_OCPU=0; A1_USED_MEM=0; VOL_GB=0; BACKUPS=0; LEFTOVERS=""; OTHER_TAGGED=""

find_tenancy() {
  [ -n "$TENANCY" ] || TENANCY="$(oci iam compartment list --all --compartment-id-in-subtree false --query 'data[0]."compartment-id"' --raw-output 2>/dev/null || true)"
  [[ "$TENANCY" == ocid1.tenancy.* ]] || bad "tenancy OCID not found; run: export OCI_TENANCY=<OCID from Profile > Tenancy>"
}

discover() {
  hdr "Account and region"
  find_tenancy
  local region; region="$(oci iam region-subscription list --tenancy-id "$TENANCY" --query 'data[?"is-home-region"]|[0]."region-name"' --raw-output)"
  [ "$region" = "$REGION_EXPECTED" ] || bad "home region is '$region', expected $REGION_EXPECTED"
  ok "home region $region; compartment = root (tenancy)"
  AD="$(oci iam availability-domain list --compartment-id "$TENANCY" --query 'data[0].name' --raw-output)"
  ok "availability domain ${AD##*:}"

  hdr "Network (reused; never created or changed except the security-list rules)"
  local vcns; vcns="$(oci_list VCNs network vcn list --compartment-id "$TENANCY" --all --display-name "$VCN_NAME" --lifecycle-state AVAILABLE)"
  local nvcn; nvcn="$(count_of "$vcns" '.data|length' VCNs)"; [ "$nvcn" = 1 ] || bad "expected exactly one VCN named $VCN_NAME"
  VCN_ID="$(jq -r '.data[0].id' <<<"$vcns")"; ok "VCN $VCN_NAME"
  local subs; subs="$(oci_list subnets network subnet list --compartment-id "$TENANCY" --vcn-id "$VCN_ID" --all --display-name "$SUBNET_NAME" --lifecycle-state AVAILABLE)"
  local nsub; nsub="$(count_of "$subs" '.data|length' subnets)"; [ "$nsub" = 1 ] || bad "expected exactly one subnet named $SUBNET_NAME"
  SUBNET_ID="$(jq -r '.data[0].id' <<<"$subs")"
  [ "$(jq -r '.data[0]."prohibit-public-ip-on-vnic"' <<<"$subs")" = false ] || bad "subnet does not allow public IPs"
  ok "subnet $SUBNET_NAME (public)"
  local rt; rt="$(oci network route-table get --rt-id "$(jq -r '.data[0]."route-table-id"' <<<"$subs")")"
  local igw; igw="$(jq -r '.data."route-rules"[]|select(.destination=="0.0.0.0/0")|."network-entity-id"' <<<"$rt" | head -1)"
  [[ "$igw" == ocid1.internetgateway.* ]] || bad "route table has no 0.0.0.0/0 route to an internet gateway"
  [ "$(oci network internet-gateway get --ig-id "$igw" --query 'data."is-enabled"' --raw-output)" = true ] || bad "internet gateway is disabled"
  ok "route 0.0.0.0/0 -> internet gateway (enabled)"
  SL_IDS="$(jq -r '.data[0]."security-list-ids"[]?' <<<"$subs")"
  [ -n "$SL_IDS" ] || bad "the subnet has no security list; review in the console"
  ok "security lists on the subnet: $(grep -c . <<<"$SL_IDS")"

  hdr "Instances and leftovers from any earlier run"
  local inst; inst="$(oci_list instances compute instance list --compartment-id "$TENANCY" --all)"
  local live_n; live_n="$(count_of "$inst" '[.data[]|select(."lifecycle-state"!="TERMINATED")]|length' instances)"
  ok "instances in the root compartment (not terminated): $live_n"
  jq -r '.data[]|select(."lifecycle-state"!="TERMINATED")|"  - \(."display-name") | \(.shape) | \(."shape-config".ocpus // "?") OCPU \(."shape-config"."memory-in-gbs" // "?") GB | \(."lifecycle-state")"' <<<"$inst"
  A1_USED_OCPU="$(count_of "$inst" '[.data[]|select(."lifecycle-state"!="TERMINATED" and .shape=="VM.Standard.A1.Flex")|."shape-config".ocpus]|add // 0' "A1 OCPUs")"
  A1_USED_MEM="$(count_of "$inst" '[.data[]|select(."lifecycle-state"!="TERMINATED" and .shape=="VM.Standard.A1.Flex")|."shape-config"."memory-in-gbs"]|add // 0' "A1 memory")"
  EXISTING_ID="$(jq -r --arg n "$INSTANCE_NAME" '[.data[]|select(."display-name"==$n and ."lifecycle-state"!="TERMINATED")][0].id // empty' <<<"$inst")"
  EXISTING_STATE="$(jq -r --arg n "$INSTANCE_NAME" '[.data[]|select(."display-name"==$n and ."lifecycle-state"!="TERMINATED")][0]."lifecycle-state" // empty' <<<"$inst")"
  local same; same="$(count_of "$inst" "[.data[]|select(.\"display-name\"==\"$INSTANCE_NAME\" and .\"lifecycle-state\"!=\"TERMINATED\")]|length" "instances named $INSTANCE_NAME")"
  [ "$same" -le 1 ] || bad "$same instances named $INSTANCE_NAME exist (not terminated); review in the console"
  OTHER_TAGGED="$(jq -r --arg n "$INSTANCE_NAME" --arg k "$TAG_KEY" --arg v "$TAG_VAL" \
    '[.data[]|select(."lifecycle-state"!="TERMINATED" and (."freeform-tags"[$k]? == $v) and ."display-name"!=$n)|."display-name"]|join(", ")' <<<"$inst")"
  ok "A1 already in use: $A1_USED_OCPU OCPU, $A1_USED_MEM GB"
  [ -z "$EXISTING_ID" ] || note "$INSTANCE_NAME already exists ($EXISTING_STATE): it will not be launched again"
  [ -z "$OTHER_TAGGED" ] || note "other instances tagged $TAG_KEY=$TAG_VAL: $OTHER_TAGGED"

  hdr "Disk: actual existing allocations (boot + block volumes, any state but terminated)"
  local bvs vols bks vbks
  bvs="$(oci_list "boot volumes" bv boot-volume list --compartment-id "$TENANCY" --availability-domain "$AD" --all)"
  vols="$(oci_list "block volumes" bv volume list --compartment-id "$TENANCY" --all)"
  bks="$(oci_list "boot volume backups" bv boot-volume-backup list --compartment-id "$TENANCY" --all)"
  vbks="$(oci_list "block volume backups" bv backup list --compartment-id "$TENANCY" --all)"
  local live='select(."lifecycle-state"!="TERMINATED" and ."lifecycle-state"!="TERMINATING")'
  local bgb vgb; bgb="$(count_of "$bvs" "[.data[]|$live|.\"size-in-gbs\"]|add // 0" "boot volume GB")"
  vgb="$(count_of "$vols" "[.data[]|$live|.\"size-in-gbs\"]|add // 0" "block volume GB")"
  VOL_GB="$(awk -v a="$bgb" -v b="$vgb" 'BEGIN{t=a+b; print (t==int(t)) ? t : int(t)+1}')"   # rounded up
  local nb nv; nb="$(count_of "$bks" "[.data[]|$live]|length" "boot volume backups")"; nv="$(count_of "$vbks" "[.data[]|$live]|length" "block volume backups")"
  BACKUPS=$(( nb + nv ))
  ok "boot volumes $bgb GB + block volumes $vgb GB = $VOL_GB GB allocated; volume backups $BACKUPS"
  local att; att="$(oci_list "boot volume attachments" compute boot-volume-attachment list --availability-domain "$AD" --compartment-id "$TENANCY" --all)"
  LEFTOVERS="$(jq -r --argjson att "$att" --arg k "$TAG_KEY" --arg v "$TAG_VAL" --arg n "$INSTANCE_NAME" \
    '[.data[]|select(."lifecycle-state"=="AVAILABLE")
      |select(.id as $id | ([$att.data[]|select(."lifecycle-state"=="ATTACHED" or ."lifecycle-state"=="ATTACHING")|."boot-volume-id"]|index($id))|not)
      |select((."freeform-tags"[$k]? == $v) or ((."display-name" // "")|contains($n)))|."display-name"]|join(", ")' <<<"$bvs")"
  [ -z "$LEFTOVERS" ] || note "unattached boot volume(s) from an earlier run: $LEFTOVERS"

  hdr "A1 headroom in ${AD##*:} (Oracle limits service: quota, not physical capacity)"
  local lc lm
  lc="$(oci limits resource-availability get --service-name compute --limit-name standard-a1-core-count --compartment-id "$TENANCY" --availability-domain "$AD" 2>/dev/null || true)"
  lm="$(oci limits resource-availability get --service-name compute --limit-name standard-a1-memory-count --compartment-id "$TENANCY" --availability-domain "$AD" 2>/dev/null || true)"
  A1_AVAIL_CORES="$(jq -r '.data.available // empty' <<<"$lc" 2>/dev/null || true)"; isnum "$A1_AVAIL_CORES" || A1_AVAIL_CORES=unknown
  A1_AVAIL_MEM="$(jq -r '.data.available // empty' <<<"$lm" 2>/dev/null || true)";   isnum "$A1_AVAIL_MEM"   || A1_AVAIL_MEM=unknown
  ok "available quota: $A1_AVAIL_CORES OCPU, $A1_AVAIL_MEM GB"
  # The instance list only covers the root compartment; the limits service counts A1 use across the whole tenancy.
  # Use whichever is larger, so A1 in another compartment can never be missed.
  local uc um; uc="$(jq -r '.data.used // empty' <<<"$lc" 2>/dev/null || true)"; um="$(jq -r '.data.used // empty' <<<"$lm" 2>/dev/null || true)"
  if isnum "$uc" && isnum "$um"; then
    if awk -v a="$uc" -v b="$A1_USED_OCPU" -v c="$um" -v d="$A1_USED_MEM" 'BEGIN{exit !(a>b || c>d)}'; then
      note "limits service: A1 in use across the tenancy is $uc OCPU / $um GB (more than the root compartment shows); using that"
      A1_USED_OCPU="$(awk -v a="$uc" -v b="$A1_USED_OCPU" 'BEGIN{print (a>b)?a:b}')"; A1_USED_MEM="$(awk -v a="$um" -v b="$A1_USED_MEM" 'BEGIN{print (a>b)?a:b}')"
    fi
  else
    A1_AVAIL_CORES=unknown; A1_AVAIL_MEM=unknown       # tenancy-wide use not readable -> quota UNKNOWN (stops apply)
  fi

  hdr "Image (Oracle platform image, Arm)"
  local ver="24.04"; [ "$IMAGE_KIND" = minimal ] && ver="24.04 Minimal"
  local imgs; imgs="$(oci_list images compute image list --compartment-id "$TENANCY" --operating-system "Canonical Ubuntu" --operating-system-version "$ver" \
    --shape "$SHAPE" --sort-by TIMECREATED --sort-order DESC --all)"
  IMAGE_ID="$(jq -r '[.data[]|select(."display-name"|test("aarch64"))][0].id // empty' <<<"$imgs")"
  IMAGE_NAME="$(jq -r '[.data[]|select(."display-name"|test("aarch64"))][0]."display-name" // empty' <<<"$imgs")"
  [ -n "$IMAGE_ID" ] || bad "no Canonical Ubuntu $ver aarch64 platform image found for $SHAPE"
  ok "$IMAGE_NAME"
}

# ------------------------------------------------------------------------------------------------ security lists
# A rule "exposes SSH publicly" when it lets TCP port 22 in from a source that is not private and not your /32:
#   exact SSH rule  = protocol 6 with destination port range exactly 22-22
#   covering rule   = protocol "all", or protocol 6 with no destination range or a range that includes 22 (but not 22-22)
private_src='(.source|test("^(10[.]|192[.]168[.]|172[.](1[6-9]|2[0-9]|3[01])[.])"))'
jq_defs() {
  cat <<JQ
def rng: (."tcp-options"."destination-port-range"? // null);
def exact22: .protocol=="6" and (rng != null) and rng.min==22 and rng.max==22;
def covers22: (.protocol=="all") or (.protocol=="6" and ((rng == null) or (rng.min<=22 and rng.max>=22)) and (exact22|not));
def private: $private_src;
def home: .source == \$home;
def portopen(\$p): .source=="0.0.0.0/0" and ((.protocol=="all") or (.protocol=="6" and ((rng == null) or (rng.min<=\$p and rng.max>=\$p))));
JQ
}

SSH_ACTION=""                                  # restrict | keep | add
analyze_ssh() {                                # sets SECLIST_ID, SSH_ACTION; stops on anything ambiguous
  local id rules exact_pub exact_home cover_pub
  local target_ids=() exposing_other=()
  for id in $SL_IDS; do
    rules="$(oci network security-list get --security-list-id "$id" --query 'data."ingress-security-rules"')"
    jq -e 'type == "array"' <<<"$rules" >/dev/null 2>&1 || bad "unexpected response reading security list $id; nothing was changed"
    exact_pub="$(jq --arg home "$HOME_IP/32" "$(jq_defs) [.[]|select(exact22 and (private|not) and (home|not))]|length" <<<"$rules")"
    exact_home="$(jq --arg home "$HOME_IP/32" "$(jq_defs) [.[]|select(exact22 and home)]|length" <<<"$rules")"
    cover_pub="$(jq --arg home "$HOME_IP/32" "$(jq_defs) [.[]|select(covers22 and (private|not) and (home|not))]|length" <<<"$rules")"
    if [ "$cover_pub" != 0 ]; then
      bad "security list $id has $cover_pub broader rule(s) (all protocols or a TCP port range) that also open SSH to the internet. Manual review needed; nothing was changed."
    fi
    if [ "$exact_pub" -gt 1 ]; then
      bad "security list $id has $exact_pub public SSH rules; the intended rule is ambiguous. Manual review needed; nothing was changed."
    fi
    if [ "$exact_pub" = 1 ]; then target_ids+=("$id"); fi
    if [ "$exact_home" -ge 1 ] && [ "$exact_pub" = 0 ]; then exposing_other+=("home:$id"); fi
  done
  if [ "${#target_ids[@]}" -gt 1 ]; then
    bad "public SSH rules exist in ${#target_ids[@]} security lists on the subnet; ambiguous. Manual review needed; nothing was changed."
  fi
  if [ "${#target_ids[@]}" = 1 ]; then SECLIST_ID="${target_ids[0]}"; SSH_ACTION=restrict
  elif [ "${#exposing_other[@]}" -ge 1 ]; then SECLIST_ID="${exposing_other[0]#home:}"; SSH_ACTION=keep
  else
    [ "$(grep -c . <<<"$SL_IDS")" = 1 ] || bad "no SSH rule found and the subnet has several security lists; manual review needed"
    SECLIST_ID="$SL_IDS"; SSH_ACTION=add
  fi
}

desired_rules() {                              # stdin: current ingress rules of SECLIST_ID -> desired rules (all else kept)
  jq --arg home "$HOME_IP/32" --arg act "$SSH_ACTION" "$(jq_defs)"'
    def rule($p; $s; $d): {protocol:"6", source:$s, "source-type":"CIDR_BLOCK", "is-stateless":false, description:$d,
                           "tcp-options":{"destination-port-range":{min:$p, max:$p}}};
    (if $act == "restrict" then map(if exact22 and (private|not) and (home|not) then .source = $home | ."source-type" = "CIDR_BLOCK" else . end) else . end) as $r
    | $r
    + (if $act == "add" then [rule(22; $home; "SSH from home only (model-room-test)")] else [] end)
    + (if any($r[]; portopen(80)) then [] else [rule(80; "0.0.0.0/0"; "HTTP for certificate and redirect (model-room-test)")] end)
    + (if any($r[]; portopen(443)) then [] else [rule(443; "0.0.0.0/0"; "HTTPS (model-room-test)")] end)'
}

camel() {                                      # CLI output keys (kebab-case) -> API input keys (camelCase)
  jq 'walk(if type == "object" then with_entries(.key |= (split("-") | .[0] + (.[1:] | map((.[:1] | ascii_upcase) + .[1:]) | join("")))) else . end)'
}

seclist_diff() {                               # writes plan files, prints the exact diff; returns 1 if no change needed
  mkdir -p "$WORK/plan"
  local raw; raw="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  jq -S '.data."ingress-security-rules"' <<<"$raw" > "$WORK/plan/ingress.before.json"
  jq '.data."ingress-security-rules"' <<<"$raw" | desired_rules | jq -S . > "$WORK/plan/ingress.after.json"
  say "  security list: $(jq -r '.data."display-name"' <<<"$raw") | SSH action: $SSH_ACTION"
  if diff -q "$WORK/plan/ingress.before.json" "$WORK/plan/ingress.after.json" >/dev/null; then
    ok "rules already as intended (SSH from your home IP only; 80 and 443 open): nothing to change"; return 1
  fi
  diff -u --label before --label after "$WORK/plan/ingress.before.json" "$WORK/plan/ingress.after.json" | mask || true
  say "  Egress rules: unchanged. Rules not shown in the diff: unchanged."
  return 0
}

seclist_apply() {
  hdr "Step 2: restrict SSH to your home IP BEFORE the VM exists"
  local stamp; stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$WORK/backups" "$WORK/plan"
  local raw; raw="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  local backup="$WORK/backups/security-list-${stamp}.json"
  jq '{"security-list-id": .data.id, "display-name": .data."display-name", etag: .etag,
       "ingress-security-rules": .data."ingress-security-rules", "egress-security-rules": .data."egress-security-rules"}' <<<"$raw" > "$backup"
  chmod 600 "$backup"
  ok "full backup (all ingress and egress rules): $backup"
  if ! seclist_diff; then journal "network: already as intended ($SECLIST_ID)"; NET_BACKUP=""; return; fi
  say "  Rollback for this exact change: $0 rollback-network --backup $backup"
  confirm "apply this security-list change"
  camel < "$WORK/plan/ingress.after.json" > "$WORK/plan/ingress.after.api.json"
  jq '."egress-security-rules"' "$backup" | camel > "$WORK/plan/egress.unchanged.api.json"
  oci network security-list update --security-list-id "$SECLIST_ID" --if-match "$(jq -r .etag "$backup")" --force \
    --ingress-security-rules "file://$WORK/plan/ingress.after.api.json" \
    --egress-security-rules "file://$WORK/plan/egress.unchanged.api.json" >/dev/null
  journal "network: changed $SECLIST_ID; backup $backup"
  NET_BACKUP="$backup"
  local now; now="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  [ "$(jq -S -c '.data."ingress-security-rules"' <<<"$now")" = "$(jq -S -c . "$WORK/plan/ingress.after.json")" ] \
    || bad "security list does not read back as planned. Roll back: $0 rollback-network --backup $backup"
  [ "$(jq -S -c '.data."egress-security-rules"' <<<"$now")" = "$(jq -S -c '."egress-security-rules"' "$backup")" ] \
    || bad "egress rules changed unexpectedly. Roll back: $0 rollback-network --backup $backup"
  ok "updated and verified: SSH only from your home IP, 80/443 open, egress unchanged"
}

rollback_network() {
  [ -f "$BACKUP" ] || bad "--backup FILE is required"
  SECLIST_ID="$(jq -r '."security-list-id"' "$BACKUP")"
  hdr "Roll back security list $(jq -r '."display-name"' "$BACKUP") to $BACKUP"
  local raw; raw="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  diff -u --label current --label backup <(jq -S '.data."ingress-security-rules"' <<<"$raw") <(jq -S '."ingress-security-rules"' "$BACKUP") | mask || true
  diff -u --label current-egress --label backup-egress <(jq -S '.data."egress-security-rules"' <<<"$raw") <(jq -S '."egress-security-rules"' "$BACKUP") || true
  confirm "restore these rules exactly as backed up"
  mkdir -p "$WORK/plan"
  jq '."ingress-security-rules"' "$BACKUP" | camel > "$WORK/plan/rollback.ingress.api.json"
  jq '."egress-security-rules"' "$BACKUP" | camel > "$WORK/plan/rollback.egress.api.json"
  oci network security-list update --security-list-id "$SECLIST_ID" --if-match "$(jq -r .etag <<<"$raw")" --force \
    --ingress-security-rules "file://$WORK/plan/rollback.ingress.api.json" \
    --egress-security-rules "file://$WORK/plan/rollback.egress.api.json" >/dev/null
  local back; back="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  [ "$(jq -S -c '.data."ingress-security-rules"' <<<"$back")" = "$(jq -S -c '."ingress-security-rules"' "$BACKUP")" ] \
    && [ "$(jq -S -c '.data."egress-security-rules"' <<<"$back")" = "$(jq -S -c '."egress-security-rules"' "$BACKUP")" ] \
    || bad "rules do not read back identical to the backup"
  journal "network: rolled back $SECLIST_ID from $BACKUP"
  ok "restored and verified identical to the backup"
}

# ------------------------------------------------------------------------------------------------ cost / eligibility
# Each item: VERIFIED (checked against Oracle's published Always Free limits and live data), NOT BILLABLE (no new
# resource), or UNKNOWN (cannot be verified from published sources). "Eligible" is not a guarantee of $0: Oracle bills
# usage above the free limits, and the account's charges are only known afterwards (run: costs).
COST_UNKNOWN=0
set_unknown() { [ "$COST_UNKNOWN" = 2 ] || COST_UNKNOWN=1; }
set_stop() { COST_UNKNOWN=2; }
cost_line() { printf '  %-36s %-34s %-12s %s\n' "$1" "$2" "$3" "$4"; }
cost_check() {
  hdr "Always Free eligibility (this is NOT a guarantee of \$0; confirm with '$0 costs' on day 2)"
  COST_UNKNOWN=0
  cost_line "Item" "Planned" "Status" "Basis"
  local a1o a1m; a1o=$(awk -v u="$A1_USED_OCPU" -v n="$OCPUS" 'BEGIN{print u+n}'); a1m=$(awk -v u="$A1_USED_MEM" -v n="$MEM_GB" 'BEGIN{print u+n}')
  if awk -v a="$a1o" -v m="$a1m" -v fa="$FREE_A1_OCPU" -v fm="$FREE_A1_MEM_GB" 'BEGIN{exit !(a<=fa && m<=fm)}' && [ "$SHAPE" = VM.Standard.A1.Flex ]; then
    cost_line "A1 compute (1 OCPU, 2 GB)" "total A1 after launch $a1o OCPU / $a1m GB" "VERIFIED" "Always Free 2 OCPU / 12 GB"
  else cost_line "A1 compute" "total $a1o OCPU / $a1m GB" "STOP" "over the free 2 / 12"; set_stop; fi
  if [ "$A1_AVAIL_CORES" = unknown ] || [ "$A1_AVAIL_MEM" = unknown ]; then
    cost_line "A1 quota (limits service)" "need $OCPUS OCPU / $MEM_GB GB" "UNKNOWN" "limits not readable"; set_unknown
  elif awk -v c="$A1_AVAIL_CORES" -v m="$A1_AVAIL_MEM" -v n="$OCPUS" -v g="$MEM_GB" 'BEGIN{exit !(c>=n && m>=g)}'; then
    cost_line "A1 quota (limits service)" "need $OCPUS OCPU / $MEM_GB GB" "VERIFIED" "available $A1_AVAIL_CORES / $A1_AVAIL_MEM"
  else cost_line "A1 quota (limits service)" "need $OCPUS OCPU / $MEM_GB GB" "STOP" "available $A1_AVAIL_CORES / $A1_AVAIL_MEM"; set_stop; fi
  local total=$(( VOL_GB + BOOT_GB_REQUEST ))
  if [ "$total" -le "$FREE_BLOCK_GB" ]; then
    cost_line "Boot volume storage" "$BOOT_GB_REQUEST GB requested + $VOL_GB GB existing = $total GB" "VERIFIED" "Always Free 200 GB"
  else cost_line "Boot volume storage" "$BOOT_GB_REQUEST + $VOL_GB = $total GB" "STOP" "over the free 200 GB"; set_stop; fi
  if [ "$BACKUPS" -le "$FREE_BACKUPS" ]; then cost_line "Volume backups (none created)" "existing $BACKUPS" "VERIFIED" "Always Free 5"
  else cost_line "Volume backups (none created)" "existing $BACKUPS" "STOP" "over the free 5"; set_stop; fi
  if [[ "$CONFIRMED" == *" boot-performance "* ]]; then
    cost_line "Boot volume performance $BOOT_VPUS VPU/GB" "default Balanced" "CONFIRMED" "verified by you (--confirm-verified)"
  else cost_line "Boot volume performance $BOOT_VPUS VPU/GB" "default Balanced" "UNKNOWN" "not stated on the Always Free page"; set_unknown; fi
  if [[ "$CONFIRMED" == *" public-ipv4 "* ]]; then
    cost_line "Public IPv4 (ephemeral)" "1, on the VM" "CONFIRMED" "verified by you (--confirm-verified)"
  else cost_line "Public IPv4 (ephemeral)" "1, on the VM" "UNKNOWN" "no price or free line for A1 found"; set_unknown; fi
  cost_line "Outbound data" "a few GB a month" "VERIFIED" "Always Free 10 TB"
  cost_line "Security-list rule changes" "edit existing list" "NOT BILLABLE" "no new resource"
  cost_line "VCN, subnet, gateway, route table" "existing, reused" "NOT BILLABLE" "nothing created"
  case "$COST_UNKNOWN" in
    0) ok "every item is VERIFIED, CONFIRMED or NOT BILLABLE" ;;
    1) note "UNKNOWN items: apply stops before ANY change unless you verify each yourself and pass --confirm-verified <item>"
       note "(for example, Oracle's Cost Estimator, Oracle support, or the console's Cost Analysis for an existing IP)" ;;
    2) note "a limit would be exceeded: apply will stop" ;;
  esac
}

final_check() {                                # immediately before the launch; re-reads live data
  hdr "Final eligibility check before launch (re-read from Oracle)"
  local region; region="$(oci iam region-subscription list --tenancy-id "$TENANCY" --query 'data[?"is-home-region"]|[0]."region-name"' --raw-output)"
  [ "$region" = "$REGION_EXPECTED" ] || bad "not the home region"
  discover >/dev/null
  [ -z "$EXISTING_ID" ] || bad "$INSTANCE_NAME appeared ($EXISTING_STATE) since the start; not launching a duplicate"
  cost_check
  [ "$COST_UNKNOWN" = 0 ] || bad "eligibility is not fully verified; nothing launched"
  [[ "$IMAGE_NAME" == Canonical-Ubuntu-24.04*aarch64* ]] || bad "image is not a Canonical Ubuntu 24.04 aarch64 platform image"
  ok "on-demand only: no preemptible, capacity reservation or dedicated host; ephemeral public IP only"
  ok "no billing or subscription API is called; the account tier is not changed"
}

costs() {
  find_tenancy
  hdr "Charges this month (Usage API, read-only)"
  local start end; start="$(date -u +%Y-%m-01)T00:00:00Z"; end="$(date -u -d tomorrow +%Y-%m-%d)T00:00:00Z"
  local r; r="$(oci usage-api usage-summary request-summarized-usages --tenant-id "$TENANCY" --time-usage-started "$start" \
    --time-usage-ended "$end" --granularity DAILY --query-type COST --group-by '["service"]')"
  jq -r '[.data.items[]|{s:.service,c:(."computed-amount"//0)}]|group_by(.s)|map({s:.[0].s,c:(map(.c)|add)})|.[]|"  \(.s): $\(.c)"' <<<"$r"
  local total; total="$(jq '[.data.items[]."computed-amount"//0]|add // 0' <<<"$r")"
  say "  TOTAL $start .. now: \$$total (Usage API figures can lag by up to a day)"
  if awk -v t="$total" 'BEGIN{exit !(t+0==0)}'; then ok "\$0.00 so far"; else bad "charges are not zero: check Cost Analysis now"; fi
}

# ------------------------------------------------------------------------------------------------ instance
launch_details() {
  say "  launch: $INSTANCE_NAME | $SHAPE $OCPUS OCPU / $MEM_GB GB | $IMAGE_NAME | ${AD##*:} | subnet $SUBNET_NAME"
  say "          boot volume $BOOT_GB_REQUEST GB at $BOOT_VPUS VPU/GB | ephemeral public IPv4 | on-demand | tags $TAGS"
  say "          Oracle Cloud Agent: Compute Instance Monitoring ENABLED | first boot: cloud-init.yaml (no secrets)"
  say "          SSH key: $(awk '{print $1}' "$PUBKEY") $(ssh-keygen -lf "$PUBKEY" 2>/dev/null | awk '{print $2}')"
}

launch_once() {                                # $1 = optional fault domain; 0 ok, 3 no capacity, 1 other error
  local fd_args=(); [ -n "${1:-}" ] && fd_args=(--fault-domain "$1")
  mkdir -p "$WORK"
  journal "launch: requested ${1:-default fault domain}"
  if oci compute instance launch --compartment-id "$TENANCY" --availability-domain "$AD" "${fd_args[@]}" \
      --display-name "$INSTANCE_NAME" --shape "$SHAPE" --shape-config "{\"ocpus\":$OCPUS,\"memoryInGBs\":$MEM_GB}" \
      --source-details "{\"sourceType\":\"image\",\"imageId\":\"$IMAGE_ID\",\"bootVolumeSizeInGBs\":$BOOT_GB_REQUEST,\"bootVolumeVpusPerGB\":$BOOT_VPUS}" \
      --subnet-id "$SUBNET_ID" --assign-public-ip true --ssh-authorized-keys-file "$PUBKEY" --user-data-file "$CLOUD_INIT" \
      --agent-config '{"isMonitoringDisabled":false,"isManagementDisabled":false,"pluginsConfig":[{"name":"Compute Instance Monitoring","desiredState":"ENABLED"}]}' \
      --freeform-tags "$TAGS" --wait-for-state RUNNING --max-wait-seconds 1200 > "$WORK/launch.json" 2> "$WORK/launch.err"; then
    journal "launch: ok $(jq -r '.data.id' "$WORK/launch.json")"; return 0
  fi
  if grep -qiE "out of (host )?capacity|OutOfCapacity|insufficient capacity" "$WORK/launch.err"; then journal "launch: out of capacity"; return 3; fi
  journal "launch: failed"
  sed -E 's/"opc-request-id": "[^"]*"/"opc-request-id": "..."/' "$WORK/launch.err" >&2
  return 1
}

after_failed_launch() {                        # $1 = reason; networking was already restricted
  hdr "STOPPED: $1"
  say "  No instance exists from this attempt (checked below). No other shape was tried."
  local now; now="$( (discover >/dev/null 2>&1 && printf '%s' "$EXISTING_STATE") || printf 'unreadable')"
  if [ -n "$now" ]; then say "  NOTE: $INSTANCE_NAME shows as '$now'; re-run apply later and it will be picked up, not duplicated."
  else say "  Checked: no $INSTANCE_NAME instance exists."; fi
  if [ -n "${NET_BACKUP:-}" ]; then
    say "  The security list WAS changed in step 2 (SSH restricted to your home IP, 80/443 opened)."
    say "  Keeping it is harmless without a VM. To undo it exactly:"
    say "    $0 rollback-network --backup $NET_BACKUP"
    printf '  Type rollback to restore the original rules now, or press Enter to keep them: '
    local ans=""; read -r ans || true
    if [ "$ans" = rollback ]; then BACKUP="$NET_BACKUP"; MODE=rollback-network; rollback_network_noconfirm; fi
  else
    say "  The security list was not changed by this run."
  fi
}

rollback_network_noconfirm() {                 # used right after a failed launch, when the user typed "rollback"
  local raw; raw="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  jq '."ingress-security-rules"' "$BACKUP" | camel > "$WORK/plan/rollback.ingress.api.json"
  jq '."egress-security-rules"' "$BACKUP" | camel > "$WORK/plan/rollback.egress.api.json"
  oci network security-list update --security-list-id "$SECLIST_ID" --if-match "$(jq -r .etag <<<"$raw")" --force \
    --ingress-security-rules "file://$WORK/plan/rollback.ingress.api.json" --egress-security-rules "file://$WORK/plan/rollback.egress.api.json" >/dev/null
  local back; back="$(oci network security-list get --security-list-id "$SECLIST_ID")"
  [ "$(jq -S -c '.data."ingress-security-rules"' <<<"$back")" = "$(jq -S -c '."ingress-security-rules"' "$BACKUP")" ] || bad "rollback did not read back identical; run rollback-network again"
  journal "network: rolled back $SECLIST_ID from $BACKUP after failed launch"
  ok "original rules restored and verified"
}

instance_apply() {
  hdr "Step 3: launch the VM"
  if [ -n "$EXISTING_ID" ]; then
    case "$EXISTING_STATE" in
      RUNNING|STOPPED|STOPPING|STARTING) ok "$INSTANCE_NAME exists ($EXISTING_STATE): not launched again"; return 0;;
      PROVISIONING|CREATING_IMAGE|MOVING) bad "$INSTANCE_NAME is $EXISTING_STATE (an earlier launch in progress); wait and re-run";;
      TERMINATING) bad "$INSTANCE_NAME is TERMINATING; wait until it is gone, then re-run";;
      *) bad "$INSTANCE_NAME is in state $EXISTING_STATE; review in the console";;
    esac
  fi
  final_check
  launch_details
  confirm "launch $INSTANCE_NAME"
  local tries=(""); [ "$TRY_FD" = 1 ] && tries=(FAULT-DOMAIN-1 FAULT-DOMAIN-2 FAULT-DOMAIN-3)
  local fd rc=1
  for fd in "${tries[@]}"; do
    discover >/dev/null; [ -z "$EXISTING_ID" ] || { ok "$INSTANCE_NAME appeared ($EXISTING_STATE); not launching again"; break; }
    rc=0; launch_once "$fd" || rc=$?
    [ "$rc" = 3 ] && { say "  Oracle: out of host capacity for $SHAPE in ${AD##*:}${fd:+ $fd}."; continue; }
    break
  done
  if [ "$rc" = 3 ]; then after_failed_launch "no A1 capacity"; exit 3; fi
  if [ "$rc" != 0 ] && [ -z "$EXISTING_ID" ]; then after_failed_launch "launch failed (error above)"; exit 1; fi
  [ -n "$EXISTING_ID" ] || EXISTING_ID="$(jq -r '.data.id' "$WORK/launch.json")"
  verify_instance
}

verify_instance() {
  hdr "Step 4: verify what exists (actual, not planned)"
  local i; i="$(oci compute instance get --instance-id "$EXISTING_ID")"
  [ "$(jq -r '.data.shape' <<<"$i")" = "$SHAPE" ] || bad "shape differs"
  awk -v o="$(jq -r '.data."shape-config".ocpus' <<<"$i")" -v m="$(jq -r '.data."shape-config"."memory-in-gbs"' <<<"$i")" -v n="$OCPUS" -v g="$MEM_GB" \
    'BEGIN{exit !(o==n && m==g)}' || bad "size differs from $OCPUS OCPU / $MEM_GB GB"
  ok "shape $SHAPE, $OCPUS OCPU, $MEM_GB GB, $(jq -r '.data."lifecycle-state"' <<<"$i")"
  [ "$(jq -r '.data."preemptible-instance-config" // "none"' <<<"$i")" = none ] || bad "instance is preemptible"
  local bva bv; bva="$(oci_list "boot volume attachments" compute boot-volume-attachment list --availability-domain "$AD" --compartment-id "$TENANCY" --instance-id "$EXISTING_ID")"
  local nbva; nbva="$(count_of "$bva" '.data|length')"; [ "$nbva" -ge 1 ] || bad "no boot volume attachment found for the instance"
  bv="$(oci bv boot-volume get --boot-volume-id "$(jq -r '.data[0]."boot-volume-id"' <<<"$bva")")"
  [ "$(jq -r '.data."size-in-gbs"' <<<"$bv")" = "$BOOT_GB_REQUEST" ] || bad "boot volume is $(jq -r '.data."size-in-gbs"' <<<"$bv") GB, not $BOOT_GB_REQUEST"
  [ "$(jq -r '.data."vpus-per-gb"' <<<"$bv")" = "$BOOT_VPUS" ] || bad "boot volume performance is not $BOOT_VPUS VPU/GB"
  ok "boot volume $BOOT_GB_REQUEST GB, $BOOT_VPUS VPU/GB"
  local va vnic pip; va="$(oci_list "VNIC attachments" compute vnic-attachment list --compartment-id "$TENANCY" --instance-id "$EXISTING_ID")"
  local nva; nva="$(count_of "$va" '.data|length')"; [ "$nva" -ge 1 ] || bad "no VNIC attachment found for the instance"
  vnic="$(oci network vnic get --vnic-id "$(jq -r '.data[0]."vnic-id"' <<<"$va")")"; pip="$(jq -r '.data."public-ip"' <<<"$vnic")"
  [ "$(oci network public-ip get --public-ip-address "$pip" --query 'data.lifetime' --raw-output)" = EPHEMERAL ] || bad "public IP is not ephemeral"
  ok "public IPv4 $pip (EPHEMERAL)"
  journal "verified $EXISTING_ID ip $pip"
  say "  Next: wait ~10 minutes for first-boot setup; point DuckDNS at $pip; ssh -i ~/.ssh/modelroom_oracle ubuntu@$pip"
  say "        then: cat /var/lib/modelroom/cloud-init.done   (Node, Caddy, swap, SSH hardening, Oracle Cloud Agent)"
}

# ------------------------------------------------------------------------------------------------ preflight (shared)
preflight() {                                  # everything apply needs, checked BEFORE any change
  hdr "Preflight (read-only)"
  [ -z "$LEFTOVERS" ] || bad "unattached boot volume(s) from an earlier run ($LEFTOVERS) count against the 200 GB; review/delete in the console first"
  [ -z "$OTHER_TAGGED" ] || bad "other instances are tagged $TAG_KEY=$TAG_VAL ($OTHER_TAGGED); review first"
  case "$EXISTING_STATE" in ""|RUNNING|STOPPED|STOPPING|STARTING) ;; *) bad "$INSTANCE_NAME is $EXISTING_STATE; wait or review, then re-run";; esac
  [ -f "$WORK/journal.log" ] && { note "earlier runs recorded in $WORK/journal.log:"; tail -5 "$WORK/journal.log" | sed 's/^/           /'; }
  analyze_ssh
  ok "SSH analysis: action '$SSH_ACTION' on one security list; no ambiguous or conflicting SSH rules"
  if [ -z "$EXISTING_ID" ]; then cost_check; else ok "VM exists; no new resource to check"; COST_UNKNOWN=0; fi
}

# ------------------------------------------------------------------------------------------------ main
case "$MODE" in
  discover) discover ;;
  plan)     need_inputs; discover; preflight
            hdr "Step 2 (apply) would change the security list"; seclist_diff || true
            hdr "Step 3 (apply) would launch"; if [ -n "$EXISTING_ID" ]; then ok "nothing: $INSTANCE_NAME exists"; else launch_details; fi
            say ""
            if [ "$COST_UNKNOWN" = 0 ]; then say "Plan only: nothing was changed. apply would proceed."
            else say "Plan only: nothing was changed. apply would STOP before any change (see UNKNOWN/STOP above)."; fi ;;
  apply)    need_inputs; lock; discover; preflight
            [ "$COST_UNKNOWN" = 0 ] || bad "not every cost item is verified (UNKNOWN/STOP above). Nothing was changed."
            NET_BACKUP=""; seclist_apply          # SSH restricted first, with backup, diff and "yes"
            instance_apply                         # final eligibility check, diff, "yes", launch; failure -> rollback offer
            say ""; say "Done. Run '$0 costs' on day 2 and day 7." ;;
  costs)    costs ;;
  rollback-network) lock; rollback_network ;;
  selftest-guard) MODE=plan; oci compute instance launch --display-name guard-test ;;   # must be refused (exit 90)
  *) sed -n '2,35p' "$0"; exit 2 ;;
esac
