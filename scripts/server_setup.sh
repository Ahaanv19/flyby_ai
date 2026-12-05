#!/usr/bin/env bash
#
# One-time setup for a new Ubuntu 24.04 server (an EC2 instance) that runs the
# Flyby backend the same way the school server does:
#   - Docker, with `docker-compose up -d --build` working as before
#   - nginx in front of the backend (the repo's nginx_file, with your host name)
#   - Cockpit, a browser terminal at https://COCKPIT_HOST/system/terminal
#   - Certbot for HTTPS on both names, renewing itself
#
# Run it from the repo on the new server:
#   git clone https://github.com/Ahaanv19/flyby_ai.git ~/flyby_ai
#   cd ~/flyby_ai
#   sudo bash scripts/server_setup.sh api.flybyai.net cockpit.flybyai.net you@yourdomain.com
#
# The email is only for Let's Encrypt certificate-expiry notices.
#
# Safe to run again: it won't overwrite nginx files Certbot has already
# changed, and it never touches .env, instance/ or the container.

set -euo pipefail

usage="usage: sudo bash scripts/server_setup.sh API_HOST COCKPIT_HOST EMAIL"
API_HOST="${1:?$usage}"
COCKPIT_HOST="${2:?$usage}"
EMAIL="${3:?$usage}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="${SUDO_USER:-ubuntu}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run it with sudo: $usage" >&2
  exit 1
fi

step() { printf '\n== %s\n' "$*"; }

step "Installing updates, nginx, Certbot, Docker, Cockpit and sqlite3"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
keep_configs=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)
apt-get update
apt-get -y "${keep_configs[@]}" upgrade
apt-get install -y "${keep_configs[@]}" nginx certbot python3-certbot-nginx docker.io docker-compose-v2 sqlite3 git curl dnsutils
# Just Cockpit itself (terminal, logs, services, accounts). The optional
# network and software-update pages pull in NetworkManager, which EC2's
# networking doesn't use.
apt-get install -y --no-install-recommends cockpit

step "Docker"
systemctl enable --now docker
# The school server uses `docker-compose` with a dash; make that work too.
if ! command -v docker-compose >/dev/null 2>&1; then
  for plugin in /usr/libexec/docker/cli-plugins/docker-compose /usr/lib/docker/cli-plugins/docker-compose; do
    if [ -x "$plugin" ]; then ln -s "$plugin" /usr/local/bin/docker-compose; break; fi
  done
fi
docker-compose version
# Lets $APP_USER run docker without sudo (takes effect at the next sign-in).
usermod -aG docker "$APP_USER"

step "Swap (2 GB), so image builds don't run out of memory"
if ! grep -q '^/swapfile ' /proc/swaps; then
  [ -f /swapfile ] || fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
fi
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab

step "Cockpit"
mkdir -p /etc/cockpit
cat > /etc/cockpit/cockpit.conf <<EOF
[WebService]
Origins = https://$COCKPIT_HOST wss://$COCKPIT_HOST
ProtocolHeader = X-Forwarded-Proto
EOF
# Listen on this machine only; nginx (below) is the one way in from outside.
mkdir -p /etc/systemd/system/cockpit.socket.d
cat > /etc/systemd/system/cockpit.socket.d/listen.conf <<'EOF'
[Socket]
ListenStream=
ListenStream=127.0.0.1:9090
EOF
systemctl daemon-reload
systemctl enable cockpit.socket
systemctl restart cockpit.socket
systemctl try-restart cockpit.service || true

step "nginx"
API_SITE=/etc/nginx/sites-available/flyby
COCKPIT_SITE=/etc/nginx/sites-available/cockpit
if [ -f "$API_SITE" ]; then
  echo "Kept the existing $API_SITE (it may have Certbot's HTTPS lines)."
else
  sed "s/^\([[:space:]]*server_name\) .*;/\1 $API_HOST;/" "$REPO/nginx_file" > "$API_SITE"
fi
if [ -f "$COCKPIT_SITE" ]; then
  echo "Kept the existing $COCKPIT_SITE (it may have Certbot's HTTPS lines)."
else
  cat > "$COCKPIT_SITE" <<'EOF'
# Cockpit (browser terminal) — nginx reverse proxy. Cockpit itself listens on
# 127.0.0.1:9090 only; this HTTPS site is the one way in from outside.
server {
    listen 80;
    listen [::]:80;
    server_name COCKPIT_HOST;

    location / {
        proxy_pass https://127.0.0.1:9090;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;

        # The terminal runs over a WebSocket.
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 1h;

        # Cockpit relies on ETag headers, which gzip would drop.
        gzip off;
    }
}
EOF
  sed -i "s/COCKPIT_HOST/$COCKPIT_HOST/" "$COCKPIT_SITE"
fi
ln -sf "$API_SITE" /etc/nginx/sites-enabled/flyby
ln -sf "$COCKPIT_SITE" /etc/nginx/sites-enabled/cockpit
nginx -t
systemctl enable nginx
systemctl reload nginx || systemctl restart nginx

step "HTTPS certificates"
PUBLIC_IP="$(curl -fsS --max-time 5 https://checkip.amazonaws.com || true)"
pending=()
for host in "$API_HOST" "$COCKPIT_HOST"; do
  resolved="$(dig +short A "$host" || true)"
  if [ -n "$PUBLIC_IP" ] && grep -qxF "$PUBLIC_IP" <<<"$resolved"; then
    certbot --nginx --non-interactive --agree-tos -m "$EMAIL" --redirect -d "$host" \
      || pending+=("$host")
  else
    echo "$host doesn't point at this server ($PUBLIC_IP) yet."
    pending+=("$host")
  fi
done

step "Done"
if [ ${#pending[@]} -gt 0 ]; then
  echo "No certificate yet for: ${pending[*]}"
  echo "Once DNS points them at $PUBLIC_IP, run:"
  for host in "${pending[@]}"; do
    echo "  sudo certbot --nginx --agree-tos -m $EMAIL --redirect -d $host"
  done
  echo
fi
cat <<EOF
Next:
  1. Give $APP_USER a password for the Cockpit sign-in:   sudo passwd $APP_USER
  2. Sign out and back in, so docker works without sudo.
  3. Cockpit: https://$COCKPIT_HOST/system/terminal  (user: $APP_USER)
EOF
