#!/usr/bin/env bash
# Model Room TEST server: first-boot setup on Ubuntu 24.04 (arm64), run as root by the launch user-data.
# Idempotent: safe to run again (provision.sh server rebootstrap). Contains no secrets.
# Does: updates + automatic security updates, 4 GB swap, Node.js 22, Caddy (HTTPS), AWS CLI (to read the settings
# parameter), the `modelroom` user, systemd services (site, 2-minute sync, health check, memory log), first deploy.
# Never: SSH changes (port 22 stays closed at the AWS firewall; access is via Systems Manager), load generators,
# anything outside this server. GitHub Actions, models, schedules, Supabase and Vercel are untouched.
#   Env: SITE_HOST (e.g. 3-14-15-92.sslip.io), EXPECTED_IP (the Elastic IP), AWS_REGION. Called from the deploy checkout.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
: "${SITE_HOST:?SITE_HOST required}"; : "${AWS_REGION:=us-east-2}"
R=/srv/modelroom
status() { mkdir -p /var/lib/modelroom; echo "$(date -Is) $*" | tee -a /var/lib/modelroom/bootstrap.log; }
export DEBIAN_FRONTEND=noninteractive

status "start (site $SITE_HOST)"
apt-get update -q
apt-get -y -q -o Dpkg::Options::=--force-confold upgrade
apt-get -y -q install git curl jq gnupg ca-certificates unattended-upgrades debian-keyring debian-archive-keyring apt-transport-https
echo "unattended-upgrades unattended-upgrades/enable_auto_updates boolean true" | debconf-set-selections
dpkg-reconfigure -f noninteractive unattended-upgrades

# 4 GB swap: build headroom on a 2 GB machine
if [ ! -f /swapfile ]; then fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile \
  && echo "/swapfile none swap sw 0 0" >> /etc/fstab; fi
echo "vm.swappiness=10" > /etc/sysctl.d/99-modelroom.conf && sysctl -q --system
mkdir -p /etc/systemd/journald.conf.d && printf '[Journal]\nSystemMaxUse=200M\n' > /etc/systemd/journald.conf.d/size.conf
systemctl restart systemd-journald

# Node.js 22 LTS (NodeSource) and Caddy (official repository)
if ! node -v 2>/dev/null | grep -q '^v22\.'; then
  curl -fsSL https://deb.nodesource.com/setup_22.x -o /tmp/nodesource_setup.sh && bash /tmp/nodesource_setup.sh && apt-get -y -q install nodejs
fi
if ! command -v caddy >/dev/null; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -q && apt-get -y -q install caddy
fi
command -v aws >/dev/null || snap install aws-cli --classic
status "packages: node $(node -v), $(caddy version | cut -d' ' -f1), aws $(aws --version 2>&1 | cut -d' ' -f1)"

# Site user, folders, scripts (root-owned: the site user can't change them), services
id modelroom >/dev/null 2>&1 || useradd --system --create-home --home-dir "$R/home" --shell /usr/sbin/nologin modelroom
install -d -o root -g root -m 0755 "$R" "$R/bin" "$R/releases" "$R/data" "$R/state"
install -d -o modelroom -g modelroom "$R/home"
for f in sync.sh fetch-env.sh health.sh rollback.sh; do install -o root -g root -m 0755 "$HERE/$f" "$R/bin/$f"; done
rm -rf "$R/bin/next-patch" && cp -r "$HERE/next-patch" "$R/bin/next-patch" && chown -R root:root "$R/bin/next-patch"
install -m 0644 "$HERE"/systemd/*.service "$HERE"/systemd/*.timer /etc/systemd/system/
if SITE_HOST="$SITE_HOST" caddy validate --config "$HERE/Caddyfile" --adapter caddyfile >/dev/null 2>&1; then
  install -m 0644 "$HERE/Caddyfile" /etc/caddy/Caddyfile
else status "new Caddyfile did not validate; keeping the current one"; fi
mkdir -p /var/log/caddy && chown caddy:caddy /var/log/caddy
printf 'SITE_HOST=%s\n' "$SITE_HOST" > /etc/caddy/site.env
mkdir -p /etc/systemd/system/caddy.service.d && printf '[Service]\nEnvironmentFile=/etc/caddy/site.env\n' > /etc/systemd/system/caddy.service.d/site.conf
systemctl daemon-reload

# Settings from Systems Manager (value never printed)
for i in $(seq 1 360); do AWS_REGION="$AWS_REGION" "$R/bin/fetch-env.sh" && break; [ $((i % 15)) = 1 ] && status "waiting for the settings parameter (try $i/360)"; sleep 20; done
[ -s /etc/modelroom/env ] || { status "STOPPED: settings parameter not readable; site not started"; exit 1; }

# Wait until the Elastic IP is attached, so the certificate request reaches this server
if [ -n "${EXPECTED_IP:-}" ]; then
  for _ in $(seq 1 60); do
    tok="$(curl -s -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' http://169.254.169.254/latest/api/token)"
    [ "$(curl -s -H "X-aws-ec2-metadata-token: $tok" http://169.254.169.254/latest/meta-data/public-ipv4)" = "$EXPECTED_IP" ] && break
    sleep 10
  done
fi

# First deploy (builds the current preview branch), then start everything
"$R/bin/sync.sh" || true
[ -L "$R/current" ] || { status "STOPPED: first build failed; see $R/state/build.log"; exit 1; }
systemctl enable --now modelroom-web.service modelroom-sync.timer modelroom-health.timer modelroom-memlog.timer
systemctl enable caddy && systemctl restart caddy
sleep 5; "$R/bin/health.sh"
status "done: $(cat "$R/state/health.json")"
