# The Flyby backend server

The backend runs on Flyby's own AWS server, in a Docker container behind nginx. It is managed from a browser terminal (Cockpit).

| What | Address |
|---|---|
| Website | https://flybyai.net |
| Backend (API) | https://api.flybyai.net |
| Admin console | https://api.flybyai.net/sso/console |
| Server terminal (Cockpit) | https://cockpit.flybyai.net/system/terminal (user `ubuntu`) |

## Deploying backend changes

1. **On your Mac.** Commit and push to `main`.
2. **In Cockpit.** Run:
   ```
   cd ~/flyby_ai
   git pull
   docker-compose up -d --build
   ```
3. **Check it worked.** Open https://api.flybyai.net/health. It should say `"status":"ok"`.

Rebuilding never touches the database or uploads. They live in `~/flyby_ai/instance/`, outside the container.

Frontend changes need no server step: pushing to the frontend repo rebuilds the site on GitHub Pages.

## Everyday commands

Run these in Cockpit, after `cd ~/flyby_ai`.

| Task | Command |
|---|---|
| Watch the logs | `docker logs -f --tail 100 flyby-backend` (Ctrl+C stops watching) |
| Restart the backend | `docker restart flyby-backend` |
| Change a setting or key | `nano .env`, then `docker-compose up -d` |
| Back up the database | `sudo sqlite3 instance/volumes/flyby.db ".backup instance/volumes/flyby-backup.db"` |
| Open the database | `sudo sqlite3 instance/volumes/flyby.db` (`.quit` to leave) |
| Portal logins | `docker exec -it flyby-backend python /sso_admin.py list` (also `link`, `reset`, `unlink`) |
| Demo teammates | `docker exec -it flyby-backend python /demo_team.py add --company "FlyBy AI"` (`remove` takes them out) |
| Check disk space | `df -h /`; free space with `docker image prune -f` |

These run on their own:

- Ubuntu security updates.
- HTTPS certificate renewal (Certbot).
- The backend restarting after a reboot.

## Google Workspace sign-in (the Flyby portal)

@flybyai.net Google sign-ins go through the Flyby portal. Google Admin's SAML profile points at these addresses:

| Field | Value |
|---|---|
| IdP entity ID | https://api.flybyai.net/sso/metadata |
| Sign-in page URL | https://api.flybyai.net/sso/saml |
| Sign-out page URL | https://api.flybyai.net/sso/logout |
| Change password URL | https://api.flybyai.net/sso/password |
| Verification certificate | https://api.flybyai.net/sso/certificate.pem |

The signing key lives in `instance/sso/` on the server. Never commit it. If the key is ever recreated, upload the new certificate in Google Admin.

**Giving a teammate a portal login.**

1. They sign up at https://flybyai.net with email and password.
2. In the console, open Users → their row → **Link**, and enter their @flybyai.net address.
3. What happens next depends on the email they signed up with:
   - **A personal email:** they get a setup email and choose their own portal ID and password.
   - **Their @flybyai.net email:** also click **New password**, then send them the portal ID and password it shows, privately. They can't open their Gmail yet, so the setup email won't reach them.

**Locked out of the console.** Run `docker exec -it flyby-backend python /sso_admin.py reset <flyby-account-email>` in Cockpit.

## The server

| Item | Value |
|---|---|
| AWS project | 409539727730, region us-east-2 (Ohio). On the Mac, sign in with `aws login --profile flyby` |
| Server | `flyby-server` (i-067d81a48c6638bde): Ubuntu 24.04, t3.small (2 vCPU, 2 GB RAM, plus 2 GB swap), 30 GB disk |
| Address | 13.184.199.206 (Elastic IP). DNS A records `api` and `cockpit` in Squarespace point here |
| Firewall | Security group `flyby-server`: HTTP and HTTPS from anywhere, SSH only from the admin's Mac |
| Database | SQLite at `~/flyby_ai/instance/volumes/flyby.db` |
| Cost | About $21 a month: server $15, disk $2.40, IP $3.65 |
| On the admin's Mac | `~/.ssh/flyby-key.pem` (SSH key), `~/.ssh/flyby-cockpit-password.txt`, `~/.ssh/flyby-portal-login.txt` |

SSH from the Mac: `ssh -i ~/.ssh/flyby-key.pem ubuntu@13.184.199.206`. If it times out, your IP changed. Run `bash scripts/aws_create_server.sh` again: it adds your current IP and changes nothing else.

## Building the server from scratch

You only need this to replace the server.

1. **[Mac]** `aws login --profile flyby`, then `bash scripts/aws_create_server.sh`. This creates the key, firewall, server and IP, and prints the IP.
2. Point the `api` and `cockpit` DNS records at that IP.
3. **[Server]** Set up the server and the backend:
   ```
   git clone https://github.com/Ahaanv19/flyby_ai.git ~/flyby_ai
   cd ~/flyby_ai
   sudo bash scripts/server_setup.sh api.flybyai.net cockpit.flybyai.net ahaan@flybyai.net
   sudo passwd ubuntu
   ```
4. **[Server]** Put the production settings in `~/flyby_ai/.env` (`chmod 600`), then run `docker-compose up -d --build`.
5. If the server got a new signing key, upload `https://api.flybyai.net/sso/certificate.pem` in Google Admin.

## If something's wrong

| What you see | Fix |
|---|---|
| The site can't load any data | In Cockpit, run `cd ~/flyby_ai && docker-compose up -d`, then check `docker logs --tail 100 flyby-backend` |
| A flybyai.net address won't open on one network | That network blocks flybyai.net. Use another network, or clear the browser's DNS cache (`chrome://net-internals/#dns`) |
| The browser warns "connection is not private" | `sudo certbot --nginx -d api.flybyai.net` (or `-d cockpit.flybyai.net`) |
| Google sign-in shows `redirect_uri_mismatch` | Add `https://api.flybyai.net/auth/google/callback` in Google Cloud → Credentials |
| Microsoft sign-in shows `AADSTS50011` | Add `https://api.flybyai.net/auth/outlook/callback` in Azure → App registrations → Authentication |
| Microsoft sign-in breaks after the client secret expires, or you switch to a new Azure app | Make a new client secret (or app) in Azure, then on the Mac run `bash scripts/set_microsoft_app.sh`. It updates the server and the local `.env` files |
| AWS says Access Denied, or the server stops answering | Check the plan and spend in AWS Settings → Billing |
