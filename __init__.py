"""
Flyby AI — backend application object.

This module builds the single Flask ``app`` used by the whole backend and wires
up the pieces every other module imports:

    from __init__ import app, db, login_manager

The structure is unchanged from the original template (one Flask app, one
SQLAlchemy ``db``, Flask-Login for the server-rendered console, JWT for the
React frontend) — only the configuration is now tailored to Flyby AI:

* SQLite database at ``instance/volumes/flyby.db``
* CORS that allows the Vite dev server, with credentials so auth cookies flow
* Port 8659 (see ``main.py``)
"""

from flask import Flask
from flask_login import LoginManager
from flask_cors import CORS
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from dotenv import load_dotenv
import os

# Load environment variables from .env file
load_dotenv()

# Setup of key Flask object (app)
app = Flask(__name__)

# Initialize Flask-Login object (used by the server-rendered admin console)
login_manager = LoginManager()
login_manager.init_app(app)

# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------
# The React frontend (Vite) runs on :8080 in development and proxies /api,
# /auth, /rest, /storage and /functions to this backend, so in dev the browser
# is same-origin and CORS is not strictly required. It is configured anyway so
# a split deployment (frontend hosted elsewhere) works without code changes.
#
# Extra origins: FRONTEND_ORIGINS="https://a.com,https://b.com"
_default_origins = [
    'http://localhost:8080',
    'http://127.0.0.1:8080',
    'http://localhost:5173',
    'http://127.0.0.1:5173',
    'http://localhost:4173',
    'http://127.0.0.1:4173',
    'http://localhost:8659',
    'http://127.0.0.1:8659',
    # The GitHub Pages deploy of the frontend. Its requests come from this
    # origin, so the local backend must allow it (a Pages-hosted site can talk
    # to a localhost backend because browsers treat localhost as trustworthy).
    'https://rbrandt2006-hash.github.io',
    # Flyby's own domain, for when the app moves there (flybyai.net, with the
    # backend at api.flybyai.net). Allowed ahead of time so the switch is DNS
    # and settings only.
    'https://flybyai.net',
    'https://www.flybyai.net',
]
_extra_origins = [
    o.strip() for o in os.environ.get('FRONTEND_ORIGINS', '').split(',') if o.strip()
]

# Also the only places a link in an email may point (see api.notify): a reset
# link built from a caller-supplied address would let anyone have Flyby email a
# victim a real reset token wrapped in a link to somewhere else.
app.config['FRONTEND_ORIGINS'] = _default_origins + _extra_origins

cors = CORS(
    app,
    supports_credentials=True,
    origins=_default_origins + _extra_origins,
    allow_headers=['Content-Type', 'Authorization', 'X-Origin', 'Prefer', 'X-Client-Info'],
    expose_headers=['Content-Range', 'X-Total-Count'],
    methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
)

# ---------------------------------------------------------------------------
# System defaults — seeded accounts for local development
# ---------------------------------------------------------------------------
app.config['ADMIN_USER'] = os.environ.get('ADMIN_USER') or 'admin@flyby.ai'
app.config['ADMIN_PASSWORD'] = os.environ.get('ADMIN_PASSWORD') or os.environ.get('DEFAULT_PASSWORD') or 'Flyby!2024'
app.config['DEFAULT_USER'] = os.environ.get('DEFAULT_USER') or 'demo@flyby.ai'
app.config['DEFAULT_PASSWORD'] = os.environ.get('DEFAULT_PASSWORD') or 'Flyby!2024'

# ---------------------------------------------------------------------------
# Session / token settings
# ---------------------------------------------------------------------------
SECRET_KEY = os.environ.get('SECRET_KEY') or 'flyby-dev-secret-change-me'
SESSION_COOKIE_NAME = os.environ.get('SESSION_COOKIE_NAME') or 'flyby_session'
JWT_TOKEN_NAME = os.environ.get('JWT_TOKEN_NAME') or 'flyby_jwt'
app.config['SECRET_KEY'] = SECRET_KEY
app.config['SESSION_COOKIE_NAME'] = SESSION_COOKIE_NAME
app.config['JWT_TOKEN_NAME'] = JWT_TOKEN_NAME
# Access tokens are short-lived; the frontend silently refreshes them using the
# long-lived refresh token, mirroring the auth client it replaced.
app.config['JWT_ACCESS_TTL_SECONDS'] = int(os.environ.get('JWT_ACCESS_TTL_SECONDS') or 60 * 60)
app.config['JWT_REFRESH_TTL_SECONDS'] = int(os.environ.get('JWT_REFRESH_TTL_SECONDS') or 60 * 60 * 24 * 30)

# ---------------------------------------------------------------------------
# Database settings
# ---------------------------------------------------------------------------
dbName = 'flyby'
DB_ENDPOINT = os.environ.get('DB_ENDPOINT') or None
DB_USERNAME = os.environ.get('DB_USERNAME') or None
DB_PASSWORD = os.environ.get('DB_PASSWORD') or None
if DB_ENDPOINT and DB_USERNAME and DB_PASSWORD:
    # Production - Use MySQL
    DB_PORT = '3306'
    DB_NAME = dbName
    dbString = f'mysql+pymysql://{DB_USERNAME}:{DB_PASSWORD}@{DB_ENDPOINT}:{DB_PORT}'
    dbURI = dbString + '/' + dbName
    backupURI = None  # MySQL backup would require a different approach
else:
    # Development - Use SQLite (instance/volumes/flyby.db)
    dbString = 'sqlite:///volumes/'
    dbURI = dbString + dbName + '.db'
    backupURI = dbString + dbName + '_bak.db'

app.config['DB_ENDPOINT'] = DB_ENDPOINT
app.config['DB_USERNAME'] = DB_USERNAME
app.config['DB_PASSWORD'] = DB_PASSWORD
app.config['SQLALCHEMY_DATABASE_NAME'] = dbName
app.config['SQLALCHEMY_DATABASE_STRING'] = dbString
app.config['SQLALCHEMY_DATABASE_URI'] = dbURI
app.config['SQLALCHEMY_BACKUP_URI'] = backupURI
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# The SQLite folder must exist before the first connection is opened.
os.makedirs(os.path.join(app.instance_path, 'volumes'), exist_ok=True)

db = SQLAlchemy(app)
migrate = Migrate(app, db)

# ---------------------------------------------------------------------------
# Uploads (avatars + expense receipts)
# ---------------------------------------------------------------------------
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024  # maximum size of uploaded content
app.config['UPLOAD_EXTENSIONS'] = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.pdf']
app.config['UPLOAD_FOLDER'] = os.path.join(app.instance_path, 'uploads')
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
# Buckets used by the frontend storage client (avatars, receipts).
app.config['STORAGE_FOLDER'] = os.path.join(app.instance_path, 'storage')
os.makedirs(app.config['STORAGE_FOLDER'], exist_ok=True)

# ---------------------------------------------------------------------------
# Public URLs — how this instance is reached from a browser
# ---------------------------------------------------------------------------
# Derived rather than hard-coded so ONE .env works locally and in production.
# The Dockerfile sets FLASK_ENV=production inside the container, so the deployed
# instance resolves to the real hostnames while a local run resolves to
# localhost — no per-environment file to keep in sync, and no OAuth redirect
# pointing at the wrong host. Override either with an env var if the domains
# ever change.
_IS_PRODUCTION = (
    os.environ.get('FLASK_ENV') == 'production'
    or os.environ.get('ENV', '').lower() in ('prod', 'production')
)
# Exposed so request handlers can refuse development-only conveniences in a
# deployed environment, whatever database it happens to use.
app.config['IS_PRODUCTION'] = _IS_PRODUCTION

PUBLIC_BACKEND_URL = (
    os.environ.get('PUBLIC_BACKEND_URL')
    or ('https://api.flybyai.net' if _IS_PRODUCTION
        else 'http://localhost:8659')
).rstrip('/')
# Read by anything that hands Flyby's address to an outside service — e.g. the
# Plaid webhook, so new card charges are pulled in without the app open.
app.config['PUBLIC_BACKEND_URL'] = PUBLIC_BACKEND_URL
PUBLIC_APP_URL = (
    os.environ.get('APP_URL')
    or ('https://rbrandt2006-hash.github.io/flyby' if _IS_PRODUCTION
        else 'http://localhost:8080')
).rstrip('/')

# ---------------------------------------------------------------------------
# Optional third-party integrations
# ---------------------------------------------------------------------------
# Travel search, transcription and SMS all fall back to deterministic local
# implementations when these are unset, so the app is fully usable offline.
app.config['GEMINI_API_KEY'] = os.environ.get('GEMINI_API_KEY') or None
app.config['GEMINI_SERVER'] = (
    os.environ.get('GEMINI_SERVER')
    or 'https://generativelanguage.googleapis.com/v1beta/models/'
       'gemini-flash-latest:generateContent'
)
app.config['OPENAI_API_KEY'] = os.environ.get('OPENAI_API_KEY') or None

# ---------------------------------------------------------------------------
# Plaid — automatic expense capture from a linked card
# ---------------------------------------------------------------------------
# Read-only (Transactions product). Flyby never sees a card number: the traveler
# authenticates with their bank inside Plaid Link and we hold only an opaque
# access token. Unset, card linking reports itself as unavailable and the app
# behaves exactly as it does without it.
app.config['PLAID_CLIENT_ID'] = os.environ.get('PLAID_CLIENT_ID') or None
app.config['PLAID_SECRET'] = os.environ.get('PLAID_SECRET') or None
app.config['PLAID_ENV'] = (os.environ.get('PLAID_ENV') or 'sandbox').lower()
# Not needed on the web: OAuth banks (Chase, Capital One, Amex…) sign in through
# a pop-up that Plaid Link opens itself — verified against Plaid's sandbox OAuth
# bank. Plaid only wants a redirect URI for mobile apps and webviews, and then it
# must be registered in the Plaid dashboard AND have a page that resumes Link;
# sending an unregistered one makes Plaid refuse to start Link at all
# (INVALID_FIELD). So it is only sent when explicitly set.
app.config['PLAID_REDIRECT_URI'] = os.environ.get('PLAID_REDIRECT_URI') or None

# ---------------------------------------------------------------------------
# Google Calendar — meeting-to-trip detection and trip calendar sync
# ---------------------------------------------------------------------------
# The traveler authenticates with Google directly; Flyby only holds tokens.
# Unset, calendar sync reports itself as unavailable and the UI shows
# "Coming soon" rather than pretending to connect.
app.config['GOOGLE_CLIENT_ID'] = os.environ.get('GOOGLE_CLIENT_ID') or None
app.config['GOOGLE_CLIENT_SECRET'] = os.environ.get('GOOGLE_CLIENT_SECRET') or None
app.config['GOOGLE_REDIRECT_URI'] = (
    os.environ.get('GOOGLE_REDIRECT_URI')
    or f'{PUBLIC_BACKEND_URL}/auth/google/callback'
)

# ---------------------------------------------------------------------------
# Outlook / Microsoft 365 — calendar sync via Microsoft Graph
# ---------------------------------------------------------------------------
# Registered multi-tenant, so employees at any customer company can connect.
# MS_AUTHORITY controls who may sign in: "organizations" means any work or
# school account; set a tenant id to restrict it to one company.
app.config['MS_CLIENT_ID'] = os.environ.get('MS_CLIENT_ID') or None
app.config['MS_CLIENT_SECRET'] = os.environ.get('MS_CLIENT_SECRET') or None
app.config['MS_TENANT_ID'] = os.environ.get('MS_TENANT_ID') or None
app.config['MS_AUTHORITY'] = os.environ.get('MS_AUTHORITY') or 'organizations'
app.config['MS_REDIRECT_URI'] = (
    os.environ.get('MS_REDIRECT_URI')
    or f'{PUBLIC_BACKEND_URL}/auth/outlook/callback'
)

# Where to send the traveler back to after an OAuth round-trip. The provider
# redirects to this backend (the redirect URI is registered there, not on the
# static frontend), and the backend hands the one-time code back to the app.
app.config['APP_URL'] = PUBLIC_APP_URL
app.config['TWILIO_ACCOUNT_SID'] = os.environ.get('TWILIO_ACCOUNT_SID') or None
app.config['TWILIO_AUTH_TOKEN'] = os.environ.get('TWILIO_AUTH_TOKEN') or None
app.config['TWILIO_FROM_NUMBER'] = os.environ.get('TWILIO_FROM_NUMBER') or None

# ---------------------------------------------------------------------------
# Email — sign-in alerts, booking confirmations, password resets
# ---------------------------------------------------------------------------
# Sent over SMTP, which every mail provider speaks (Gmail, Outlook, SendGrid,
# Resend, Mailgun, Amazon SES…), so there is no provider-specific code. Unset,
# no email is sent and the app works exactly as it does without it — the admin
# page says email isn't set up rather than pretending.
#
#   SMTP_HOST=smtp.gmail.com
#   SMTP_PORT=587
#   SMTP_USERNAME=you@gmail.com
#   SMTP_PASSWORD=<app password>
#   MAIL_FROM=you@gmail.com            (defaults to SMTP_USERNAME)
#
# SMTP_SECURITY is "starttls" (port 587, the default), "ssl" (port 465) or
# "none" (a local test server only — it sends the password unencrypted).
app.config['SMTP_HOST'] = (os.environ.get('SMTP_HOST') or '').strip() or None
try:
    app.config['SMTP_PORT'] = int(os.environ.get('SMTP_PORT') or 587)
except ValueError:
    app.config['SMTP_PORT'] = 587
app.config['SMTP_USERNAME'] = (os.environ.get('SMTP_USERNAME') or '').strip() or None
app.config['SMTP_PASSWORD'] = os.environ.get('SMTP_PASSWORD') or None
app.config['SMTP_SECURITY'] = (
    os.environ.get('SMTP_SECURITY')
    or ('ssl' if app.config['SMTP_PORT'] == 465 else 'starttls')
).strip().lower()
app.config['MAIL_FROM'] = (
    (os.environ.get('MAIL_FROM') or '').strip() or app.config['SMTP_USERNAME']
)
app.config['MAIL_FROM_NAME'] = (os.environ.get('MAIL_FROM_NAME') or 'Flyby AI').strip()
app.config['MAIL_REPLY_TO'] = (os.environ.get('MAIL_REPLY_TO') or '').strip() or None
# Where to email when someone asks for a company portal, so it gets verified.
# Unset, requests still appear on the console's Companies page.
app.config['PORTAL_REVIEW_EMAIL'] = (os.environ.get('PORTAL_REVIEW_EMAIL') or '').strip() or None
# Where the Contact support form goes (defaults to MAIL_REPLY_TO, then MAIL_FROM).
app.config['SUPPORT_EMAIL'] = (os.environ.get('SUPPORT_EMAIL') or '').strip() or None

# ---------------------------------------------------------------------------
# Duffel — real flight search + booking
# ---------------------------------------------------------------------------
# When the token is unset, flight search falls back to the local generator so
# the app still works. A token beginning "duffel_live_" books REAL flights and
# charges REAL money; "duffel_test_" uses Duffel's sandbox. Guardrails below
# apply to live bookings regardless.
app.config['DUFFEL_ACCESS_TOKEN'] = os.environ.get('DUFFEL_ACCESS_TOKEN') or None
app.config['DUFFEL_API_URL'] = os.environ.get('DUFFEL_API_URL') or 'https://api.duffel.com'
app.config['DUFFEL_VERSION'] = os.environ.get('DUFFEL_VERSION') or 'v2'
# Payment model for bookings:
#   "card"    Duffel Payments — the traveler pays with their own card (default).
#             Requires Duffel Payments enabled on the account.
#   "balance" the order is paid from Flyby's own Duffel balance instead.
app.config['DUFFEL_PAYMENT_TYPE'] = (os.environ.get('DUFFEL_PAYMENT_TYPE') or 'card').lower()
# Whether the configured token is live (books real tickets). Derived from the
# token prefix so the booking path can require confirmation only where it counts.
app.config['DUFFEL_LIVE'] = bool(
    (app.config['DUFFEL_ACCESS_TOKEN'] or '').startswith('duffel_live_')
)
# Hard spend cap: the backend refuses to create any order above this amount
# (USD), so a bug or bad input can never book a runaway-priced ticket.
app.config['DUFFEL_MAX_BOOKING_USD'] = float(
    os.environ.get('DUFFEL_MAX_BOOKING_USD') or 5000
)
# Extra safety switch: booking is DISABLED unless this is explicitly enabled.
# Search/pricing (read-only, no charge) always work. Set DUFFEL_BOOKING_ENABLED=
# true in .env only when you're ready to let the app create real orders.
app.config['DUFFEL_BOOKING_ENABLED'] = (
    os.environ.get('DUFFEL_BOOKING_ENABLED', '').lower() in ('1', 'true', 'yes')
)

# RouteStack — hotels, and the airlines Duffel can't sell. When these are set,
# hotel search, rates and checkout go through RouteStack instead of Duffel Stays
# (api/routestack.py), and United/Emirates fares come from RouteStack next to
# Duffel's (api/routestack_flights.py). RouteStack takes payment on its own
# hosted checkout, so Flyby never handles the card. Unset = everything is Duffel.
app.config['ROUTESTACK_ENDPOINT'] = (os.environ.get('ROUTESTACK_ENDPOINT') or 'https://mcp.routestack.ai').rstrip('/')
app.config['ROUTESTACK_API_KEY'] = os.environ.get('ROUTESTACK_API_KEY') or None
app.config['ROUTESTACK_API_SECRET'] = os.environ.get('ROUTESTACK_API_SECRET') or None
# Airlines Duffel can't sell that are booked through RouteStack instead (IATA
# codes, comma-separated). Unset = United and Emirates; set it empty to keep
# every flight on Duffel. See api/routestack_flights.py.
app.config['ROUTESTACK_FLIGHT_AIRLINES'] = os.environ.get('ROUTESTACK_FLIGHT_AIRLINES')

# Company billing (api/company_billing.py): travelers in a company that Flyby
# bills by invoice book Duffel flights without a card. Duffel takes the fare
# from Flyby's Duffel balance, Flyby records it against the company, and Stripe
# invoices the company. OFF unless COMPANY_BILLING_ENABLED is set; then it also
# has to be switched on per company in the console (/companies).
app.config['COMPANY_BILLING_ENABLED'] = (
    os.environ.get('COMPANY_BILLING_ENABLED', '').lower() in ('1', 'true', 'yes')
)
# Flyby's revenue: a service fee, as a percent of every booking billed to a
# company (cost + fee on the monthly invoice). 5 means 5%. A company can be
# given its own rate in the console (/companies -> Billing); blank uses this.
try:
    app.config['FLYBY_FEE_PERCENT'] = min(max(float(os.environ.get('FLYBY_FEE_PERCENT') or 5), 0.0), 30.0)
except ValueError:
    app.config['FLYBY_FEE_PERCENT'] = 5.0
# Stripe: a restricted key (rk_live_… / rk_test_…) with Customers and Invoices
# write access, and the signing secret of the webhook at
# /api/billing/stripe/webhook (whsec_…).
app.config['STRIPE_SECRET_KEY'] = os.environ.get('STRIPE_SECRET_KEY') or None
app.config['STRIPE_WEBHOOK_SECRET'] = os.environ.get('STRIPE_WEBHOOK_SECRET') or None
app.config['STRIPE_API_URL'] = (os.environ.get('STRIPE_API_URL') or 'https://api.stripe.com').rstrip('/')
# Send each company last month's invoice automatically on the 1st. Off: an
# admin sends invoices from the console.
app.config['BILLING_AUTO_INVOICE'] = (
    os.environ.get('BILLING_AUTO_INVOICE', '').lower() in ('1', 'true', 'yes')
)

# Security hardening: rate limiting, security/CSP headers, audit logging,
# secure cookies (prod), and weak-secret checks. Safe-by-default — see
# utils/security.py. Wired last so it can read the config set above.
# Wrapped defensively: if a security dependency is missing in an environment,
# the app still boots (degraded) rather than returning 502, and logs loudly.
try:
    from utils.security import init_security
    init_security(app)
except Exception as _sec_err:  # noqa: BLE001
    import logging as _logging
    _logging.getLogger(__name__).error(
        "Security hardening failed to initialize (%s). The app is running "
        "WITHOUT the new security middleware. Check that Flask-Limiter and "
        "bleach are installed (pip install -r requirements.txt).", _sec_err,
    )
