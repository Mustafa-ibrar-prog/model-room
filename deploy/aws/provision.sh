#!/usr/bin/env bash
# Model Room TEST server on AWS (Free plan, us-east-2). TEST ONLY: production, Vercel, Supabase data, GitHub Actions,
# models and schedules are never touched. Uses the AWS CLI profile "modelroom" (aws login).
#
#   ./provision.sh discover               read-only: plan state, credits, region, what already exists
#   ./provision.sh plan                   read-only: discover + cost table + exactly what apply would create + gates
#   ./provision.sh costs                  read-only: Free plan state and remaining credits (free API)
#   ./provision.sh apply --approve-cost   creates the TEST server (see plan); asks for "yes" unless --yes
#   ./provision.sh status                 read-only: server, address, Systems Manager connection, site check
#   ./provision.sh server <action>        runs ONE fixed action on the server through Systems Manager (no SSH):
#                                         status | logs | redeploy | rollback | unpin | refresh-env | rebootstrap
#   ./provision.sh teardown               deletes the TEST server resources (asks you to type the server name)
#
# Never: paid instance types, unlimited CPU credits, SSH port 22, reading the settings parameter's VALUE,
# printing secrets, other regions, Savings Plans/Reserved Instances, upgrading the account plan.
set -euo pipefail

PROFILE="${AWS_PROFILE_NAME:-modelroom}"
REGION="us-east-2"
NAME="modelroom-test"
TYPE="t4g.small"                 # Free plan eligible (verified: describe-instance-types free-tier-eligible, 2026-12-11)
DISK_GB=20
TAGS="Key=project,Value=model-room-test"
PARAM="/modelroom/test/env"
ROLE="modelroom-test-ec2"
SG="modelroom-test-web"
AMI_PARAM="/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
REPO="https://github.com/Mustafa-ibrar-prog/model-room.git"
DEPLOY_BRANCH="deploy/aws-test"
# us-east-2 on-demand prices from the AWS Price List API, 2026-12-11 (USD)
P_INSTANCE_HR=0.0168; P_IPV4_HR=0.005; P_GP3_GB_MO=0.08; HOURS_MO=730
WORK="${MODELROOM_AWS_WORK:-$HOME/model-room-aws}"
AWS_BIN="${AWS_BIN:-$(command -v aws || echo "$HOME/.local/bin/aws")}"

MODE="${1:-}"; shift || true
APPROVE=no; YES=no; DEPLOY_REF=""; SITE_NAME=""; SERVER_ACTION=""
[ "$MODE" = server ] && { SERVER_ACTION="${1:-}"; shift || true; }
while [ $# -gt 0 ]; do
  case "$1" in
    --approve-cost) APPROVE=yes;; --yes) YES=yes;;
    --deploy-ref) DEPLOY_REF="$2"; shift;; --site-name) SITE_NAME="$2"; shift;;
    *) echo "unknown option $1" >&2; exit 2;;
  esac; shift
done

say()  { printf '%s\n' "$*"; }
ok()   { printf '  [ok]   %s\n' "$*"; }
note() { printf '  [note] %s\n' "$*"; }
bad()  { printf '  [STOP] %s\n' "$*" >&2; exit 1; }
journal() { mkdir -p "$WORK"; echo "$(date -Is) $MODE $*" >> "$WORK/journal.log"; }

# Every AWS call goes through here. Outside apply/server/teardown, anything that is not a read is refused (exit 90).
# The settings parameter's value is never read by this script, in any mode.
aws() {
  local op="${2:-}"
  case " $* " in *" --with-decryption "*) echo "guard: refused to read a decrypted value" >&2; exit 90;; esac
  if ! [[ "$op" =~ ^(describe|get|list|wait|lookup|search)(-|$) ]]; then
    case "$MODE" in apply|server|teardown) ;; *) echo "read-only guard: refused '$1 $op' in $MODE mode" >&2; exit 90;; esac
  fi
  "$AWS_BIN" --profile "$PROFILE" --region "$REGION" --output json "$@"
}
money() { awk -v x="$1" 'BEGIN{printf "$%.2f", x}'; }

discover() {
  say "== Discover (read-only) =="
  local id; id="$(aws sts get-caller-identity)" || bad "not signed in: run  aws login --remote --profile $PROFILE --region $REGION"
  ok "signed in: account ****$(jq -r .Account <<<"$id" | tail -c 5)"
  PLAN="$("$AWS_BIN" --profile "$PROFILE" --region us-east-1 --output json freetier get-account-plan-state)" || bad "could not read the account plan"
  PLAN_TYPE="$(jq -r .accountPlanType <<<"$PLAN")"; PLAN_STATUS="$(jq -r .accountPlanStatus <<<"$PLAN")"
  CREDITS="$(jq -r '.accountPlanRemainingCredits.amount // empty' <<<"$PLAN")"; EXPIRES="$(jq -r '.accountPlanExpirationDate // empty' <<<"$PLAN")"
  [[ "$CREDITS" =~ ^[0-9]+([.][0-9]+)?$ ]] || CREDITS=unknown
  ok "plan $PLAN_TYPE ($PLAN_STATUS), credits \$$CREDITS, ends ${EXPIRES%%T*}"
  VPC="$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' | jq -r '. // empty')"
  [ -n "$VPC" ] || bad "no default VPC in $REGION"
  SUBNET="$(aws ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" Name=default-for-az,Values=true --query 'Subnets[].[AvailabilityZone,SubnetId]' \
    | jq -r 'sort_by(.[0]) | .[0][1] // empty')"
  [ -n "$SUBNET" ] || bad "no default subnet"
  ok "default network: VPC and subnet found"
  local inst; inst="$(aws ec2 describe-instances --filters Name=tag:project,Values=model-room-test \
    Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down --query 'Reservations[].Instances[]')"
  INST_N="$(jq length <<<"$inst")"
  [ "$INST_N" -le 1 ] || bad "$INST_N Model Room TEST servers exist; review in the console"
  INST_ID="$(jq -r '.[0].InstanceId // empty' <<<"$inst")"; INST_STATE="$(jq -r '.[0].State.Name // empty' <<<"$inst")"
  EIP_JSON="$(aws ec2 describe-addresses --filters Name=tag:project,Values=model-room-test --query 'Addresses')"
  [ "$(jq length <<<"$EIP_JSON")" -le 1 ] || bad "more than one tagged Elastic IP; review in the console"
  EIP="$(jq -r '.[0].PublicIp // empty' <<<"$EIP_JSON")"; EIP_ALLOC="$(jq -r '.[0].AllocationId // empty' <<<"$EIP_JSON")"
  SG_ID="$(aws ec2 describe-security-groups --filters Name=vpc-id,Values="$VPC" Name=group-name,Values="$SG" --query 'SecurityGroups[0].GroupId' | jq -r '. // empty')"
  ROLE_OK="$(aws iam list-instance-profiles-for-role --role-name "$ROLE" --query 'InstanceProfiles[0].InstanceProfileName' 2>/dev/null | jq -r '. // empty' || true)"
  PARAM_OK="$(aws ssm describe-parameters --parameter-filters Key=Name,Values="$PARAM" --query 'Parameters[0].Type' | jq -r '. // empty')"
  AMI="$(aws ssm get-parameter --name "$AMI_PARAM" --query Parameter.Value | jq -r .)"
  ok "server: ${INST_ID:+exists ($INST_STATE)}${INST_ID:-none}; Elastic IP: ${EIP:-none}; firewall group: ${SG_ID:+exists}${SG_ID:-none}; role: ${ROLE_OK:+exists}${ROLE_OK:-none}"
  ok "settings parameter $PARAM: ${PARAM_OK:-MISSING}${PARAM_OK:+ present ($PARAM_OK; value not read)}"
  ok "image: Ubuntu 24.04 arm64 ($AMI)"
  local types; types="$(aws ec2 describe-instance-types --filters Name=free-tier-eligible,Values=true --query 'InstanceTypes[].InstanceType' | jq -r '.[]')"
  if grep -qx "$TYPE" <<<"$types"; then ok "$TYPE is Free plan eligible here"; else bad "$TYPE is not Free plan eligible in this project"; fi
}

MONTHLY=""
cost_table() {
  local inst ip disk
  inst="$(awk -v p="$P_INSTANCE_HR" -v h="$HOURS_MO" 'BEGIN{print p*h}')"; ip="$(awk -v p="$P_IPV4_HR" -v h="$HOURS_MO" 'BEGIN{print p*h}')"
  disk="$(awk -v p="$P_GP3_GB_MO" -v g="$DISK_GB" 'BEGIN{print p*g}')"; MONTHLY="$(awk -v a="$inst" -v b="$ip" -v c="$disk" 'BEGIN{print a+b+c}')"
  say "== Cost (us-east-2 list prices, AWS Price List API 2026-12-11) =="
  printf '  %-44s %10s\n' "EC2 $TYPE (2 vCPU, 2 GB), 730 h" "$(money "$inst")" "Public IPv4 (Elastic IP, attached), 730 h" "$(money "$ip")" \
    "Disk: $DISK_GB GB gp3 (3,000 IOPS/125 MB/s included)" "$(money "$disk")" \
    "Security group, IAM role, Systems Manager" "\$0.00" "Settings parameter (standard tier)" "\$0.00" \
    "Data out (TEST traffic, a few GB; not itemized)" "~\$0.00"
  printf '  %-44s %10s\n' "Monthly at list price" "$(money "$MONTHLY")"
  if [ "$CREDITS" != unknown ] && [ -n "$EXPIRES" ]; then
    local days; days=$(( ( $(date -d "$EXPIRES" +%s) - $(date +%s) ) / 86400 ))
    COST_TO_END="$(awk -v m="$MONTHLY" -v d="$days" 'BEGIN{print m*d/30.42}')"
    say "  Until the Free plan ends (${EXPIRES%%T*}, $days days): $(money "$COST_TO_END") against \$$CREDITS credits."
    if awk -v a="$COST_TO_END" -v c="$CREDITS" 'BEGIN{exit !(a>c)}'; then
      note "credits run out about $(date -d "@$(( $(date +%s) + $(awk -v c="$CREDITS" -v m="$MONTHLY" 'BEGIN{printf "%d", c/m*30.42*86400}') ))" +%F) unless more are earned."
      note "Earning \$20 each for 'Launch an EC2 instance' (done by apply) and 'Set up a cost budget' covers the gap."
      note "On the Free plan, running out of credits CLOSES the account. It never charges your card."
    fi
  fi
  say "  Out of pocket on the Free plan: \$0.00 (the Free plan cannot charge). After ${EXPIRES%%T*}: the account closes unless"
  say "  you upgrade to the Paid plan, which would then cost about $(money "$MONTHLY")/month. Nothing upgrades automatically."
}

gates() {  # every gate must pass before apply creates anything
  GATE_FAIL=""
  [ "$PLAN_TYPE" = FREE ] && [ "$PLAN_STATUS" = ACTIVE ] || GATE_FAIL+=" plan-not-free-active"
  [ -n "$PARAM_OK" ] || note "settings parameter not created yet: the server installs and then waits up to 2 hours for it"
  [ "$CREDITS" != unknown ] && awk -v c="$CREDITS" -v m="$MONTHLY" 'BEGIN{exit !(c>=m)}' || GATE_FAIL+=" credits-below-one-month"
  [ -n "$DEPLOY_REF" ] || GATE_FAIL+=" no-deploy-ref"
  case "$INST_STATE" in ""|running|stopped) ;; *) GATE_FAIL+=" server-busy-$INST_STATE";; esac
}

resolve_ref() {
  [ -n "$DEPLOY_REF" ] && return 0
  DEPLOY_REF="$(git ls-remote "$REPO" "refs/heads/$DEPLOY_BRANCH" 2>/dev/null | cut -f1 || true)"
}

plan() {
  discover; cost_table; resolve_ref; gates
  say "== What apply creates (all tagged project=model-room-test, region $REGION) =="
  say "  1. IAM role $ROLE + instance profile: Systems Manager core access, and read of $PARAM only."
  say "  2. Security group $SG: inbound TCP 80 and 443 from anywhere. No SSH (22) at all."
  say "  3. One Elastic IP (stable address; same \$0.005/h as any public IPv4)."
  say "  4. One EC2 $TYPE, Ubuntu 24.04 arm64, $DISK_GB GB gp3 encrypted (deleted with the server), IMDSv2 required,"
  say "     CPU credits STANDARD (never 'unlimited' surplus charges), on-demand, no Spot/Savings Plan/Reservation."
  say "     First boot installs the site from deploy commit ${DEPLOY_REF:0:12} and follows the public preview branch."
  say "  Site address: https://${SITE_NAME:-<elastic-ip-with-dashes>.sslip.io} (free certificate from Let's Encrypt via Caddy)."
  say "== Gates =="
  if [ -z "$GATE_FAIL" ]; then say "  all pass: apply would proceed after --approve-cost and your yes"
  else say "  apply would STOP:$GATE_FAIL"; fi
}

confirm() { [ "$YES" = yes ] && return 0; local a; read -r -p "$1 Type yes to continue: " a; [ "$a" = yes ] || { say "Stopped; nothing more was changed."; exit 4; }; }

user_data() {  # no secrets: the server reads its settings from Systems Manager itself
  cat <<EOF
#!/bin/bash
set -euo pipefail
exec >> /var/log/modelroom-bootstrap.log 2>&1
apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q git
rm -rf /opt/modelroom-deploy
git clone -q --filter=blob:none --no-checkout "$REPO" /opt/modelroom-deploy
git -C /opt/modelroom-deploy checkout -q "$DEPLOY_REF" -- deploy/aws/server
SITE_HOST="$SITE_HOST" EXPECTED_IP="$EIP" AWS_REGION="$REGION" bash /opt/modelroom-deploy/deploy/aws/server/bootstrap.sh
EOF
}

apply() {
  [ "$APPROVE" = yes ] || bad "apply needs --approve-cost (your approval of the cost shown by plan)"
  mkdir -p "$WORK"; exec 9>"$WORK/.lock"; flock -n 9 || bad "another apply is running"
  plan
  [ -z "$GATE_FAIL" ] || bad "gates failed:$GATE_FAIL. Nothing was created."
  if [ -n "$INST_ID" ]; then ok "server already exists ($INST_STATE): not launched again"; status_report; return 0; fi
  confirm "This creates the resources listed above (about $(money "$MONTHLY")/month from credits)."

  say "== Step 1: role =="
  if [ -z "$ROLE_OK" ]; then
    aws iam create-role --role-name "$ROLE" --tags Key=project,Value=model-room-test --assume-role-policy-document \
      '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
    aws iam attach-role-policy --role-name "$ROLE" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
    local acct; acct="$(aws sts get-caller-identity --query Account | jq -r .)"
    aws iam put-role-policy --role-name "$ROLE" --policy-name read-modelroom-settings --policy-document \
      "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"ssm:GetParameter\",\"Resource\":\"arn:aws:ssm:$REGION:$acct:parameter$PARAM\"}]}"
    aws iam create-instance-profile --instance-profile-name "$ROLE" --tags Key=project,Value=model-room-test >/dev/null
    aws iam add-role-to-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE"
    journal "created role $ROLE"; ok "role and instance profile created"; sleep 10   # IAM propagation
  else ok "role exists"; fi

  say "== Step 2: firewall =="
  if [ -z "$SG_ID" ]; then
    SG_ID="$(aws ec2 create-security-group --group-name "$SG" --description "Model Room TEST: HTTP/HTTPS only" --vpc-id "$VPC" \
      --tag-specifications "ResourceType=security-group,Tags=[{$TAGS}]" --query GroupId | jq -r .)"
    aws ec2 authorize-security-group-ingress --group-id "$SG_ID" --ip-permissions \
      'IpProtocol=tcp,FromPort=80,ToPort=80,IpRanges=[{CidrIp=0.0.0.0/0,Description=HTTP for certificate and redirect}]' \
      'IpProtocol=tcp,FromPort=443,ToPort=443,IpRanges=[{CidrIp=0.0.0.0/0,Description=HTTPS}]' >/dev/null
    journal "created security group $SG_ID"; ok "security group created (80, 443; no 22)"
  else ok "security group exists"; fi

  say "== Step 3: address =="
  if [ -z "$EIP" ]; then
    local a; a="$(aws ec2 allocate-address --domain vpc --tag-specifications "ResourceType=elastic-ip,Tags=[{$TAGS}]")"
    EIP="$(jq -r .PublicIp <<<"$a")"; EIP_ALLOC="$(jq -r .AllocationId <<<"$a")"; journal "allocated Elastic IP $EIP_ALLOC"
    ok "Elastic IP allocated: $EIP"
  else ok "Elastic IP exists: $EIP"; fi
  SITE_HOST="${SITE_NAME:-${EIP//./-}.sslip.io}"

  say "== Step 4: server =="
  local ud; ud="$(mktemp)"; user_data > "$ud"
  INST_ID="$(aws ec2 run-instances --image-id "$AMI" --instance-type "$TYPE" --subnet-id "$SUBNET" --security-group-ids "$SG_ID" \
    --iam-instance-profile Name="$ROLE" --credit-specification CpuCredits=standard \
    --metadata-options HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=1 \
    --block-device-mappings "DeviceName=/dev/sda1,Ebs={VolumeSize=$DISK_GB,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}" \
    --tag-specifications "ResourceType=instance,Tags=[{$TAGS},{Key=Name,Value=$NAME}]" "ResourceType=volume,Tags=[{$TAGS}]" \
    --user-data "file://$ud" --count 1 --query 'Instances[0].InstanceId' | jq -r .)"
  rm -f "$ud"; journal "launched $INST_ID ($TYPE)"; ok "launched $INST_ID; waiting for it to run"
  aws ec2 wait instance-running --instance-ids "$INST_ID"
  aws ec2 associate-address --instance-id "$INST_ID" --allocation-id "$EIP_ALLOC" >/dev/null
  journal "associated $EIP_ALLOC"; ok "address attached"
  say "== Done =="
  say "  The server is installing itself (about 10 minutes). Then: https://$SITE_HOST"
  say "  Check progress:  ./provision.sh status"
}

status_report() {
  say "== Status (read-only) =="
  [ -n "${INST_ID:-}" ] || { say "  no TEST server"; return 0; }
  local d; d="$(aws ec2 describe-instances --instance-ids "$INST_ID" --query 'Reservations[0].Instances[0]')"
  ok "server $INST_ID: $(jq -r .State.Name <<<"$d"), $(jq -r .InstanceType <<<"$d"), credits $(aws ec2 describe-instance-credit-specifications \
    --instance-ids "$INST_ID" --query 'InstanceCreditSpecifications[0].CpuCredits' | jq -r .)"
  ok "address: $(jq -r '.PublicIpAddress // "none"' <<<"$d")"
  ok "Systems Manager: $(aws ssm describe-instance-information --filters Key=InstanceIds,Values="$INST_ID" \
    --query 'InstanceInformationList[0].PingStatus' | jq -r '. // "not connected yet"')"
}

server_cmd() {
  [ -n "$INST_ID" ] || bad "no TEST server"
  local c
  # shellcheck disable=SC2016  # the rebootstrap line runs on the server, not here
  case "$SERVER_ACTION" in
    status)      c='cat /srv/modelroom/state/health.json; /srv/modelroom/bin/rollback.sh status; tail -n 3 /var/lib/modelroom/bootstrap.log; free -m | head -2; df -h / | tail -1';;
    update)      resolve_ref; [[ "$DEPLOY_REF" =~ ^[0-9a-f]{40}$ ]] || bad "could not resolve the deploy branch commit"
                 c="cd /opt/modelroom-deploy && git fetch -q origin && git checkout -q $DEPLOY_REF -- deploy/aws/server && SITE_HOST=\$(sed -n 's/^SITE_HOST=//p' /etc/caddy/site.env) bash deploy/aws/server/bootstrap.sh > /var/log/modelroom-update.log 2>&1; tail -n 3 /var/lib/modelroom/bootstrap.log; systemctl is-active modelroom-web caddy | tr \"\\n\" \" \"";;
    fix-envdir)  c='install -d -m 0750 /etc/modelroom && ls -ld /etc/modelroom';;
    bootlog)     c='cloud-init status 2>&1 | head -3; tail -n 25 /var/log/modelroom-bootstrap.log 2>/dev/null; tail -n 8 /var/lib/modelroom/bootstrap.log 2>/dev/null';;
    logs)        c='tail -n 30 /srv/modelroom/state/deploy.log; tail -n 20 /srv/modelroom/state/health.log 2>/dev/null; journalctl -u modelroom-web -n 30 --no-pager';;
    redeploy)    c='/srv/modelroom/bin/fetch-env.sh; rm -f /srv/modelroom/state/synced /srv/modelroom/state/failed /srv/modelroom/state/code && systemctl start modelroom-sync.service && tail -n 3 /srv/modelroom/state/deploy.log';;
    rollback)    c='/srv/modelroom/bin/rollback.sh rollback';;
    unpin)       c='/srv/modelroom/bin/rollback.sh unpin';;
    refresh-env) c='/srv/modelroom/bin/fetch-env.sh && systemctl restart modelroom-web && echo restarted';;
    rebootstrap) c='cd /opt/modelroom-deploy && SITE_HOST=$(sed -n "s/^SITE_HOST=//p" /etc/caddy/site.env) bash deploy/aws/server/bootstrap.sh 2>&1 | tail -n 5';;
    *) bad "server actions: status | bootlog | update | fix-envdir | logs | redeploy | rollback | unpin | refresh-env | rebootstrap";;
  esac
  local cid; cid="$(aws ssm send-command --instance-ids "$INST_ID" --document-name AWS-RunShellScript --comment "modelroom $SERVER_ACTION" \
    --parameters "$(jq -cn --arg c "$c" '{commands:[$c],executionTimeout:["2400"]}')" --query Command.CommandId | jq -r .)"
  journal "server $SERVER_ACTION ($cid)"
  for _ in $(seq 1 240); do
    local r; r="$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$INST_ID" 2>/dev/null || echo '{}')"
    case "$(jq -r '.Status // "Pending"' <<<"$r")" in
      Pending|InProgress|Delayed) sleep 5;;
      *) jq -r '.StandardOutputContent, .StandardErrorContent' <<<"$r"; return 0;;
    esac
  done; bad "no result after 20 minutes (command $cid)"
}

teardown() {
  discover
  say "== Teardown: permanently deletes these TEST resources =="
  say "  server: ${INST_ID:-none} (its disk is deleted with it) | Elastic IP: ${EIP:-none} | security group: ${SG_ID:-none} | role: ${ROLE_OK:-none}"
  say "  Kept: the settings parameter $PARAM (delete it in the console if wanted), Vercel, GitHub, Supabase, R2."
  local a; read -r -p "Type the server name ($NAME) to delete: " a; [ "$a" = "$NAME" ] || { say "Stopped; nothing was deleted."; exit 4; }
  if [ -n "$INST_ID" ]; then aws ec2 terminate-instances --instance-ids "$INST_ID" >/dev/null; aws ec2 wait instance-terminated --instance-ids "$INST_ID"; journal "terminated $INST_ID"; ok "server terminated"; fi
  if [ -n "$EIP_ALLOC" ]; then aws ec2 release-address --allocation-id "$EIP_ALLOC"; journal "released $EIP_ALLOC"; ok "Elastic IP released"; fi
  if [ -n "$SG_ID" ]; then aws ec2 delete-security-group --group-id "$SG_ID"; journal "deleted $SG_ID"; ok "security group deleted"; fi
  if [ -n "$ROLE_OK" ]; then
    aws iam remove-role-from-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE"; aws iam delete-instance-profile --instance-profile-name "$ROLE"
    aws iam delete-role-policy --role-name "$ROLE" --policy-name read-modelroom-settings
    aws iam detach-role-policy --role-name "$ROLE" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
    aws iam delete-role --role-name "$ROLE"; journal "deleted role $ROLE"; ok "role deleted"
  fi
}

case "$MODE" in
  discover) discover;;
  plan)     plan;;
  costs)    discover >/dev/null; cost_table;;
  apply)    apply;;
  status)   discover >/dev/null; status_report;;
  server)   discover >/dev/null; server_cmd;;
  teardown) teardown;;
  selftest-guard) MODE=plan; aws ec2 run-instances --instance-type "$TYPE";;
  *) sed -n '2,14p' "$0"; exit 2;;
esac
