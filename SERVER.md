# The Flyby backend server

The backend runs on Flyby's own AWS server, in a Docker container behind nginx. It is managed from a browser terminal (Cockpit).

| What | Address |
|---|---|
| Website | https://flybyai.net |
| Backend (API) | https://api.flybyai.net |
| FlybyPath (employee portal front page) | https://api.flybyai.net: signed out, the FlybyPath page with **Sign in**; employees land on their company profile (`/me`), admins on the console overview |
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
| Employees | Console → **Employees** (old /interns link redirects): add name, email and role (everyone gets an 8-digit **Flyby ID**), then **Upload signed letter** (PDF) on their row; the welcome email goes out and they show as Processed. **Send portal setup link** emails their personal address the Flyby ID and a 7-day link (`/sso/claim`) to choose a portal ID and password; signing in with it at `/sso/console` opens only their **company profile** (`/me`): photo, full name, role and Flyby ID top left, their details and letters, and a CalTime-style weekly **timecard** (`/me/timecard`: clock-in/out shifts per day, up to 4, daily and period totals; Save draft, Submit for approval, Withdraw while waiting). Weeks count from the **start date** set on their row (Week 1 begins that day). A submitted timecard waits under their row with its day-by-day shifts: **Approve** certifies the week and emails them (as Save hours used to), **Decline** emails the reason; the menu shows a count, and ahaan@flybyai.net (`HOURS_APPROVER_EMAIL`) gets an email per submission. Their profile also has an **ID card** page (`/me/card`): a printable staff ID (front and back, bank-card size) made from their photo, name, role, Flyby ID and start date, with a Code 39 barcode of the Flyby ID; profiles and cards name the supervisor (`SUPERVISOR_NAME`, `SUPERVISOR_EMAIL`, default Ahaan K Vaidyanathan, ahaan@flybyai.net; not shown on his own). **Open profile** on an employee's row (not admin rows) opens their company profile from the admin's own sign-in, exactly as they see it (timecard, ID card, photo), with a banner and **Back to my account**; their login, password and sessions don't change, every action is in the audit log (`employee_view_as`, `employee_view_as_action`, `employee_view_as_end`), and it ends after 2 hours. Admins have the same profile (**My profile** in the console menu; Onboarding shows **Cofounder**, `ADMIN_ONBOARDING_LABEL`) and timecard; any admin can approve any timecard, their own included. An admin whose portal login was made but never set up shows **Not set up yet** with the same **Send portal setup link** (it asks which address to send to, since their @flybyai.net inbox may need the login first); the link finishes that same login, keeping its console access and Google link. Profile photos are re-encoded to 320×320 JPEGs and kept with their letters; a photo is required (admins too): the timecard stays locked, and saving or submitting is refused, until one is uploaded. Once their @flybyai.net account exists in Google Admin, **Link** it on their row (emails their personal address); the same portal login then signs them in to Google. Admins are listed separately with role Admin. **Generate Certification Letter** (PDF emailed as an attachment; **Preview letter** sends nothing). Letters and issued certificates are kept in `~/flyby_ai/instance/interns/` (survives rebuilds, never in git). **UCPath-style profile pages** (new tables only, `model/people.py`): an **onboarding checklist** on the profile (ticked from what's on file); **Contact and emergency** (`/me/details`: preferred name, which goes on the ID card, pronouns, phone, mailing address, emergency contact); **Time off** (`/me/time-off`: request, cancel; approved days show on the timecard); **Hours** (`/me/hours`: chart and every week, plus a printable **Hours statement**, not a signed letter); **Goals** (`/me/goals`: learning goals and shared evaluations, printable); **Policies** (`/me/policies`: read and accept; a policy is for everyone or for interns only, which skips admins' rows; a policy can count as accepted for interns whose signed onboarding letter is on file (no click recorded, shown as "No need to accept"); a text change makes a new version to accept again; an admin who opened someone's profile can't accept for them; lines starting with "- " show as a list); **Help** (`/me/help`: questions to `SUPERVISOR_EMAIL`); **Announcements** (`/me/announcements`). The profile names a **Mentor** (`MENTOR_EMAIL`, default julia@flybyai.net, for employees, not admins; change it per person). In the console: **View record** on each row (`/employees/<id>/manage`: contact details, mentor, goals, evaluations: drafts until **Share** emails them), **Requests** (`/employees/requests`: approve or deny time off, answer questions; each emails them), **Announcements** and **Policies** (post, optionally emailing everyone but you, or only the interns for an interns-only policy) |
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

**Adding a new teammate.**

1. Create their @flybyai.net account in Google Admin.
2. In the console, open Users → **Add a teammate**. Enter their name, their @flybyai.net address and, if you have it, a personal email.
3. Flyby creates their account, links their portal login, puts them in the FlyBy AI team, and sends the setup link to the personal email. With no personal email, the dialog shows the link: send it to them privately. They can't open their Gmail until their portal login works.

**Someone who already has a Flyby account.** Open Users → their row → **Link**, and enter their @flybyai.net address. They get a setup email at their account's email and join the FlyBy AI team. If that email is their @flybyai.net one, also click **New password** and send them the portal ID and password privately.

**How it works for them afterwards.**
- One portal sign-in a day: after they enter their portal ID and password, that browser stays signed in to the portal for 12 hours, so Gmail, Google Calendar and the console don't ask again. Signing out of Google, signing out of the console, or changing the portal password ends it.
- On flybyai.net, **Flyby team? Sign in with your @flybyai.net account** takes them in through the portal and connects their Google Calendar.
- Anyone who signs in through the portal, or with an @flybyai.net Google account, joins the FlyBy AI team as a member, unless they're already in a company. Nobody's existing role is changed.

**@flybyai.net addresses are admin-only.** Only an admin can create a Flyby account for one (`sso_admin.py`; linking Google accounts for employees is on the Employees page, not Accounts). They sign in only with the team option on the sign-in page. The website refuses them everywhere else: email sign-up, password sign-in, password reset, changing an account's email to one, the regular Google and Microsoft buttons, and connecting one from Settings. Someone an admin hasn't added gets "ask your admin to add you". Customers' accounts work as before.

**Locked out of the console.** Run `docker exec -it flyby-backend python /sso_admin.py reset <flyby-account-email>` in Cockpit.

## Company billing (book without a card)

For companies Flyby bills by invoice: their travelers book Duffel flights with no card, the fare comes out of **Flyby's Duffel balance**, and the company gets a **Stripe invoice**. Hotels and United/Emirates still go through RouteStack's checkout.

**Turning it on**

1. **Duffel.** Top up the balance: Duffel dashboard (live mode) → Balance → Top-up, then send the bank transfer with the reference shown. Keep it topped up; when it runs low, bookings are refused with nothing charged.
2. **Stripe.** Get a restricted key (Customers and Invoices: Write) and add a webhook for `https://api.flybyai.net/api/billing/stripe/webhook`, with the events `invoice.paid`, `invoice.payment_failed`, `invoice.overdue` and `invoice.voided`.
3. **Server.** In `.env`, set:
   ```
   COMPANY_BILLING_ENABLED=true
   STRIPE_SECRET_KEY=rk_live_…
   STRIPE_WEBHOOK_SECRET=whsec_…
   BILLING_AUTO_INVOICE=true      # optional: invoices go out on the 1st by themselves
   ```
   Then run `docker-compose up -d`.
4. **Console** → Companies → the company → **Billing**. Tick **Bill by invoice**, enter the billing email, set a monthly limit (recommended) and the days to pay, then click **Save**.

**Every month**

- **Invoices.** With `BILLING_AUTO_INVOICE=true`, each company gets last month's invoice on the 1st. Otherwise, use **Invoice now** on the company's Billing section.
- **Reconciling.** Check the Duffel balance against the console's "Not billed yet" and "Owed" figures.
- **Fixing a booking that shouldn't be billed.**
  - Not invoiced yet: **Remove** it in the console.
  - Already invoiced: void the invoice in Stripe. Its bookings come back as "Not billed yet", and the next invoice picks them up.

Until `COMPANY_BILLING_ENABLED` is set, nothing changes: every traveler pays by card. You can still prepare companies in the console beforehand.

**How Flyby makes money: the service fee**

Flyby takes a service fee on every booking billed to a company: **5% by default**, so a company that books $300,000 of travel a year pays Flyby $15,000. The more a company books, the more Flyby earns.

- **Where it shows.** The traveler sees the fee and the total before they book. The Stripe invoice lists it as its own line ("Flyby service fee, 5% of $X in bookings on this invoice"). The console shows it on every booking, and shows this year's bookings and fees, both overall (top of Companies) and per company.
- **Which bookings.**
  - Duffel flights: Flyby's balance pays the airline. The invoice has the fare plus the fee.
  - Hotels and United/Emirates (RouteStack): the traveler pays on RouteStack's checkout. Once RouteStack confirms the booking, only the fee goes on the invoice.
  - A traveler paying with their own card (company not on billing): no fee. Duffel charges the card the airline's exact price and allows no markup.
  - A United booking made on united.com: no fee. It isn't booked through Flyby.
- **The rate.** Set `FLYBY_FEE_PERCENT` in `.env` to change the standard rate (blank means 5). To give one company its own rate, use **Service fee (%)** in its Billing section; leave it blank for the standard rate.
- **Changes aren't retroactive.** Each booking keeps the rate it was booked at, so a change only affects new bookings. Bookings made before the fee existed carry no fee.
- **Monthly limit.** The fee counts toward a company's monthly limit, because it's part of what they're invoiced.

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
