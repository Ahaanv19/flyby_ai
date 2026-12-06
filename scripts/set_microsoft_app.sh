#!/usr/bin/env bash
# Point Flyby's "Sign in with Microsoft" / Outlook calendar at a different
# Azure app (new app, or a renewed client secret).
#
# Run on the Mac, from the repo:   bash scripts/set_microsoft_app.sh
#
# It asks for the Application (client) ID and the client secret VALUE
# (typed hidden), then:
#   1. updates MS_CLIENT_ID / MS_CLIENT_SECRET in the server's ~/flyby_ai/.env
#      and restarts the backend (no rebuild),
#   2. updates the same two lines in the local .env and .env.production,
#   3. checks the live site uses the new app and that personal Microsoft
#      accounts accept https://api.flybyai.net/auth/outlook/callback.
# Old files are kept next to the originals as *.before-ms-switch.
# The secret is never put on a command line, so it can't leak into history.
set -euo pipefail
cd "$(dirname "$0")/.."

KEY="$HOME/.ssh/flyby-key.pem"
HOST="ubuntu@13.184.199.206"
API="https://api.flybyai.net"
GUID='^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'

read -r -p "Application (client) ID: " MS_ID
MS_ID="$(printf '%s' "$MS_ID" | tr -d '[:space:]')"
[[ $MS_ID =~ $GUID ]] || { echo "That isn't a client ID. Copy 'Application (client) ID' from the app's Overview page."; exit 1; }

read -r -s -p "Client secret VALUE (hidden while you paste): " MS_SECRET; echo
MS_SECRET="$(printf '%s' "$MS_SECRET" | tr -d '[:space:]')"
[[ $MS_SECRET =~ $GUID ]] && { echo "That's the Secret ID. Copy the Value column instead."; exit 1; }
[ ${#MS_SECRET} -ge 30 ] || { echo "That secret looks too short. Copy the whole Value column."; exit 1; }

# Python that rewrites the two lines in the .env file named by argv[1].
read -r -d '' UPDATE_PY <<'PY' || true
import os, sys
path = sys.argv[1]
vals = {"MS_CLIENT_ID": os.environ["MS_ID"], "MS_CLIENT_SECRET": os.environ["MS_SECRET"]}
out, seen = [], set()
for line in open(path).read().splitlines(keepends=True):
    key = line.split("=", 1)[0].strip()
    if key in vals and "=" in line:
        out.append(f"{key}={vals[key]}\n"); seen.add(key)
    else:
        out.append(line)
for key, val in vals.items():
    if key not in seen:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(f"{key}={val}\n")
open(path, "w").write("".join(out))
PY

echo "1/3 Updating the server..."
if ! { printf '%s\n%s\n' "$MS_ID" "$MS_SECRET"; printf '%s\n' "$UPDATE_PY"; } | \
  ssh -i "$KEY" -o ConnectTimeout=10 -o BatchMode=yes "$HOST" '
    set -e; cd ~/flyby_ai
    IFS= read -r MS_ID; IFS= read -r MS_SECRET; export MS_ID MS_SECRET
    cp -p .env .env.before-ms-switch
    python3 - .env
    docker-compose up -d --force-recreate >/dev/null 2>&1'; then
  echo "Couldn't reach the server. If SSH timed out, your Mac's IP changed:"
  echo "run 'aws login --profile flyby' and 'bash scripts/aws_create_server.sh', then rerun this."
  exit 1
fi

echo "2/3 Updating the local .env files..."
for f in .env .env.production; do
  [ -f "$f" ] || continue
  cp -p "$f" "$f.before-ms-switch"
  MS_ID="$MS_ID" MS_SECRET="$MS_SECRET" python3 -c "$UPDATE_PY" "$f"
done

echo "3/3 Checking..."
for _ in $(seq 1 30); do
  curl -fs -m 5 "$API/health" >/dev/null 2>&1 && break; sleep 2
done
auth=$(curl -s -m 10 -o /dev/null -w '%{redirect_url}' "$API/auth/v1/authorize?provider=microsoft")
if [[ $auth == *"client_id=$MS_ID"* ]]; then
  echo "  OK   the live site now uses the new app"
else
  echo "  FAIL the live site is not using the new client ID. Check: docker logs --tail 50 flyby-backend"
  exit 1
fi
hop=$(curl -s -m 20 -A "Mozilla/5.0" "${auth/common/consumers}" | LC_ALL=C grep -o 'https://login.live.com[^"]*' | head -1 | sed 's/&amp;/\&/g')
if [ -n "$hop" ] && ! curl -s -m 20 -L -A "Mozilla/5.0" "$hop" | LC_ALL=C grep -qi "invalid_request"; then
  echo "  OK   personal Microsoft accounts accept the sign-in address"
else
  echo "  WAIT personal Microsoft accounts don't accept it yet. Give Microsoft a few minutes and try signing in again."
fi
echo "Done. Try 'Sign in with Microsoft' at https://flybyai.net"
