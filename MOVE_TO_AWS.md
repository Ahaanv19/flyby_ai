# Moving the backend to our own AWS

Today the backend runs on the school server (`hungerheros.opencodingsociety.com`). We reach that server only through its Cockpit terminal. This guide moves the backend to our own AWS server, which will have its own Cockpit at `https://cockpit.flybyai.net/system/terminal`. After the move, deploys work exactly as they do now: `git pull && docker-compose up -d --build`.

You never need the teacher's AWS. On the school side you only type commands in its Cockpit terminal.

## Where things stand (Dec 5, 2026)

Done:
- **Server.** `flyby-server` (`i-067d81a48c6638bde`) at **13.184.199.206**: Ubuntu 24.04, t3.small, us-east-2.
- **Firewall.** Security group `sg-01aa97b280d9791ab`. It allows SSH from your Mac and from the school server, and the web from anywhere.
- **Setup (step 3).** Docker, nginx, Cockpit, swap. Certbot is installed but has no certificates yet.
- **Cockpit password.** Saved in `~/.ssh/flyby-cockpit-password.txt` on your Mac. Change it any time with `passwd` in Cockpit.
- **Mac SSH key.** `~/.ssh/flyby-key.pem`

Still to do:
1. **DNS (step 2).** Records for `api` and `cockpit` → 13.184.199.206. After that, get the certificates (see "No HTTPS yet" at the bottom).
2. **Test copy (step 4).** It's now a single paste. Copy all of `~/.ssh/flyby-school-paste.txt` into the school Cockpit terminal. It prints `SENT OK` when done.
   - It sends the data straight to the new server, so no copy is left on the school server.
   - It uses a one-time key that can only drop that one file, and only from the school's address.
3. **Push the backend.** The server builds from GitHub.
4. **Sign-in redirect addresses (step 5).**
5. **Move day (step 6).** Run `docker stop flyby-backend` in the school terminal, then paste the same block again.
6. **Clean up (step 7).**
   - Remove the `flyby-move-once` line from the new server's `~/.ssh/authorized_keys`.
   - Remove the SSH rule for `3.129.109.200/32`.
   - Delete `~/.ssh/flyby-school-paste.txt` on your Mac.

Each step says where to type it:

| Label | Where |
|---|---|
| **[Mac]** | Terminal on your Mac, in `~/flyby_ai` |
| **[School]** | The school Cockpit terminal (`cockpit.stu.opencodingsociety.com`) |
| **[New]** | The new server's terminal: Cockpit once it's up, or SSH from your Mac |
| **[Ryan]** | Ryan, in Squarespace (DNS) |

The new addresses:

| What | Old | New |
|---|---|---|
| Backend / API | `https://hungerheros.opencodingsociety.com` | `https://api.flybyai.net` |
| Browser terminal | `https://cockpit.stu.opencodingsociety.com` | `https://cockpit.flybyai.net` |
| Console | `…opencodingsociety.com/users/table` | `https://api.flybyai.net/users/table` |

---

## 0. Before you start

1. **Plan.** The project was on the free plan as of Nov 21, 2026. It shuts down when the $100 credit runs out or on 2027-05-21, and the server costs about $21 a month. Upgrade before production moves: AWS Settings → Billing.
2. **Region.** Make sure it is **us-east-2 (Ohio)**: AWS Settings → View all projects → Overview → Additional Info → Region.
3. **Push the backend to GitHub.** The new server gets the code with `git clone`, so it only sees what's pushed. That includes `scripts/server_setup.sh`, `scripts/aws_create_server.sh` and `move_backend.py`.

## 1. Create the server

**[Mac]**
```
aws login --profile flyby
bash scripts/aws_create_server.sh
```
This creates the following in us-east-2:
- The key `~/.ssh/flyby-key.pem`.
- A firewall that allows SSH only from your Mac's IP, and web traffic from anywhere.
- An Ubuntu 24.04 t3.small server with a 30 GB disk.
- A permanent IP address.

At the end it prints that IP. Below, **SERVER_IP** means that address.

## 2. DNS

**[Ryan]** In Squarespace, open Domains → flybyai.net → DNS settings → Custom records. Add two records, and leave the existing Google and website records alone:

| Host | Type | Data |
|---|---|---|
| `api` | A | SERVER_IP |
| `cockpit` | A | SERVER_IP |

Check from your Mac with `dig +short api.flybyai.net`; it should print SERVER_IP. This can take a few minutes. If your usual network blocks flybyai.net, check from another network, such as a phone hotspot.

## 3. Set up the server (one time)

**[Mac]**
```
ssh -i ~/.ssh/flyby-key.pem ubuntu@SERVER_IP
```
You're now on the new server. Run:
```
git clone https://github.com/Ahaanv19/flyby_ai.git ~/flyby_ai
cd ~/flyby_ai
sudo bash scripts/server_setup.sh api.flybyai.net cockpit.flybyai.net ahaan@flybyai.net
sudo passwd ubuntu
exit
```

The script installs and sets up:
- Updates, plus a 2 GB swap file.
- Docker, with `docker-compose` (with the dash) working like on the school server.
- nginx, using our `nginx_file` with the new name.
- Cockpit.
- sqlite3.
- HTTPS certificates. If DNS isn't live yet, it prints the `certbot` command to run later.

`passwd` sets your Cockpit password. Make it long, because Cockpit is a full terminal.

**Open https://cockpit.flybyai.net/system/terminal**, then sign in as `ubuntu` with that password. This is your Cockpit from now on.

## 4. Test copy of the data (school server stays live)

This copies the database, uploads, portal keys and `.env` while everything keeps running, so you can check the new server before switching.

**[School]** Pack it up, and make a one-time key for sending it:
```
cd ~/flyby_ai
(umask 077; docker run --rm -v "$PWD":/app -w /app flyby-backend tar czf - .env instance > ~/flyby-move.tgz)
ssh-keygen -t ed25519 -f ~/.ssh/flyby_move -N "" -q
cat ~/.ssh/flyby_move.pub
curl -s https://checkip.amazonaws.com
```
Keep the `ssh-ed25519 …` line and the IP it printed. Below, **SCHOOL_IP** means that IP.

**[Mac]** Let the school server reach the new one over SSH:
```
aws ec2 authorize-security-group-ingress --profile flyby --region us-east-2 --group-name flyby-server --protocol tcp --port 22 --cidr SCHOOL_IP/32
```

**[New]** Trust the one-time key. Paste the whole `ssh-ed25519 …` line between the quotes:
```
echo 'ssh-ed25519 PASTE-THE-LINE' >> ~/.ssh/authorized_keys
```

**[School]** Send it, then delete the school copy. It contains secrets.
```
scp -i ~/.ssh/flyby_move ~/flyby-move.tgz ubuntu@SERVER_IP:~/ && rm ~/flyby-move.tgz
```
Type `yes` if it asks about the host.

**[New]** Unpack it and point `.env` at the new address:
```
cd ~/flyby_ai
sudo tar xzf ~/flyby-move.tgz
nano .env
```
In nano, change one line and add one:
```
PUBLIC_BACKEND_URL=https://api.flybyai.net
FLYBY_DISABLE_JOBS=1
```
`FLYBY_DISABLE_JOBS=1` stops the test copy from sending duplicate weekly and flight-change emails. Save with Ctrl+O, Enter, then exit with Ctrl+X.

**[New]** Start it and check it:
```
docker-compose up -d --build
docker logs --tail 30 flyby-backend
curl -s https://api.flybyai.net/health
docker exec -it flyby-backend python /move_backend.py https://hungerheros.opencodingsociety.com
```
The last line is a **dry run**. It lists the saved photo and receipt links that still point at the school server, and changes nothing. Then open `https://api.flybyai.net/sso/console`; your portal login should work there.

## 5. Sign-in redirect addresses

Add the new addresses now, and keep the old ones until the move is done.

- **Google Cloud** → APIs & Services → Credentials → the OAuth client → Authorized redirect URIs → add `https://api.flybyai.net/auth/google/callback`
- **Azure** → App registrations → the app → Authentication → Redirect URIs → add `https://api.flybyai.net/auth/outlook/callback`

## 6. Move day (about 10 minutes of downtime)

1. **[School]** Stop the old backend, then pack and send again:
   ```
   cd ~/flyby_ai
   docker stop flyby-backend
   (umask 077; docker run --rm -v "$PWD":/app -w /app flyby-backend tar czf - .env instance > ~/flyby-move.tgz)
   scp -i ~/.ssh/flyby_move ~/flyby-move.tgz ubuntu@SERVER_IP:~/ && rm ~/flyby-move.tgz
   ```
2. **[New]** Swap in the fresh data. This unpacks only `instance`, so your edited `.env` stays.
   ```
   cd ~/flyby_ai
   docker-compose down
   sudo mv instance instance.test
   sudo tar xzf ~/flyby-move.tgz instance && rm ~/flyby-move.tgz
   nano .env
   ```
   In nano, delete the `FLYBY_DISABLE_JOBS=1` line and save. Then:
   ```
   docker-compose up -d
   docker exec -it flyby-backend python /move_backend.py https://hungerheros.opencodingsociety.com --apply
   ```
   `--apply` saves a copy of the database, then updates the saved links. It also tells Plaid to send card updates to the new address.
3. **[Mac]** Point the website at the new backend. In `~/flyby/.github/workflows/deploy-pages.yml`, change `'https://hungerheros.opencodingsociety.com'` to `'https://api.flybyai.net'`, then push the frontend. If a `VITE_API_URL` variable is set on the frontend repo (Settings → Secrets and variables → Actions → Variables), set it to `https://api.flybyai.net` too.
4. Open https://flybyai.net, sign in, and check Trips, Team and a receipt image.

## 7. Clean up

- **[New]** Remove the one-time key: `nano ~/.ssh/authorized_keys`, delete the `ssh-ed25519 …` line you pasted, and save.
- **[School]** Delete the one-time key: `rm ~/.ssh/flyby_move ~/.ssh/flyby_move.pub`
- **[Mac]** Remove the school server's SSH access:
  ```
  aws ec2 revoke-security-group-ingress --profile flyby --region us-east-2 --group-name flyby-server --protocol tcp --port 22 --cidr SCHOOL_IP/32
  ```
- Leave the school container **stopped, not deleted**, for a week as a fallback. To roll back: run `docker start flyby-backend` on the school server and change the frontend address back.
- **[New]** After a week, when you no longer need the test copy: `sudo rm -rf ~/flyby_ai/instance.test`

---

## Everyday use

All of these run in **[New]** (your Cockpit terminal). Run `cd ~/flyby_ai` first.

| Task | Command |
|---|---|
| Deploy new code | `git pull && docker-compose up -d --build` |
| Watch the logs | `docker logs -f --tail 100 flyby-backend` (Ctrl+C to stop) |
| Restart | `docker restart flyby-backend` |
| Back up the database | `sudo sqlite3 instance/volumes/flyby.db ".backup instance/volumes/flyby-backup.db"` |
| Open the database | `sudo sqlite3 instance/volumes/flyby.db` |
| Portal logins | `docker exec -it flyby-backend python /sso_admin.py list` (also `link` / `reset` / `unlink`) |
| Demo teammates | `docker exec -it flyby-backend python /demo_team.py add --company "Test"` |
| Edit secrets | `nano .env`, then `docker-compose up -d` |
| Disk space | `df -h /`; clear old images with `docker image prune -f` |

Ubuntu installs security updates on its own. Certificates renew on their own; `sudo certbot renew --dry-run` checks that renewal works.

## If something's wrong

- **Cockpit doesn't load.** On a network that blocks flybyai.net, the domain won't open; try another network. Otherwise **[Mac]** `ssh -i ~/.ssh/flyby-key.pem ubuntu@SERVER_IP` and run `sudo systemctl status nginx cockpit.socket`.
- **SSH times out from your Mac.** Your IP changed. Run `bash scripts/aws_create_server.sh` again; it adds your current IP and changes nothing else.
- **No HTTPS yet.** **[New]** `sudo certbot --nginx --agree-tos -m ahaan@flybyai.net --redirect -d api.flybyai.net`, and the same with `-d cockpit.flybyai.net`.
- **AWS suddenly says "Access Denied" for things that worked.** Check the spend status and the plan in AWS Settings → Billing.
