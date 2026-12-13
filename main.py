"""
Flyby AI — backend entry point.

Serves two things:

* **The API the React frontend runs on** — authentication (``/auth/v1``), the
  data layer (``/rest/v1``), file storage (``/storage/v1``), service endpoints
  (``/functions/v1``) and the feature API (``/api``).
* **The operations console** — a server-rendered landing page and admin area for
  managing accounts, protected by Flask-Login.

Run locally:  python main.py   ->   http://localhost:8659
"""

import json
import logging
import os
from datetime import datetime
import shutil
from urllib.parse import urljoin, urlparse

from flask import (abort, jsonify, redirect, render_template, request,
                   send_from_directory, url_for)
from flask.cli import AppGroup
from flask import current_app
from flask_login import current_user, login_required, login_user, logout_user

# import "objects" from "this" project
from __init__ import app, db, login_manager

# Security helpers: RBAC, IP allowlist, audit logging, rate limiting.
# Imported defensively: if a security dependency is missing in some environment,
# fall back to no-op shims so the app still boots (degraded) instead of 502.
try:
    from utils.security import admin_required, ip_allowlist, audit, limiter
except Exception as _sec_err:  # noqa: BLE001
    logging.getLogger(__name__).error(
        "Security helpers unavailable (%s); running WITHOUT RBAC/rate-limit "
        "decorators. Install deps: pip install -r requirements.txt", _sec_err,
    )

    def admin_required(func):
        return func

    def ip_allowlist(*_args, **_kwargs):
        def decorator(func):
            return func
        return decorator

    def audit(*_args, **_kwargs):
        return None

    class _NoopLimiter:
        def limit(self, *_args, **_kwargs):
            def decorator(func):
                return func
            return decorator

    limiter = _NoopLimiter()

# API endpoints
from api.auth import auth_api
from api.rest import rest_api
from api.storage import storage_api
from api.functions import functions_api
from api.flyby import flyby_api
from api.duffel_api import duffel_api
from api.plaid_api import plaid_api
from api.stays_api import stays_api
from api.oauth_login import (available_providers, complete_login, is_login_state,
                             oauth_login_api)
from model.identity import UserIdentity
from model.sso import SsoAccount, ensureSsoColumns
from model.plaid import PlaidItem, PlaidTransaction
from api.google_api import google_api
from api.outlook_api import outlook_api
from api.email_api import email_api
from api.company_api import company_api, review_portal
from api.company_billing import billing_api, summary as billing_summary
from model.billing import BillingCharge, BillingInvoice  # noqa: F401  (tables made by db.create_all)
from model.intern import (ADMIN_ROLE, DEFAULT_ROLE, MAX_WEEK, UNDATED_WEEKS, Intern, InternCertificate,
                          InternHours, ensureInternColumns, format_hours, new_flyby_id)
from model.timecard import Timecard

# database Initialization functions
from model.user import User, Profile, ensureProfileColumns, initUsers
from model.company import Company, TravelPolicy, ensureCompanyColumns, format_join_code, initCompanies
from model.trip import (CalendarSuggestion, Document, Itinerary, TravelAlert,
                        Trip, initTrips)
from model.expense import Expense, initExpenses
from model.preferences import (ClientCompany, LoyaltyProgram, TravelPreference,
                               ensurePreferenceColumns, initPreferences)
from model.roles import UserRole, Permission, RolePermission, initRoles
from model.security import (ActiveSession, AuditLog, FileUploadPolicy,
                            SecurityAlert, TwoFactorAuditLog, initSecurity)
from model.chat import Chat, Message, initChats
from model.notification import Notification, initNotifications
from model.mfa import MfaCredential, PendingVerification, initMFA

# register URIs for api endpoints
app.register_blueprint(auth_api)        # /auth/v1/*
app.register_blueprint(rest_api)        # /rest/v1/*
app.register_blueprint(storage_api)     # /storage/v1/*
app.register_blueprint(functions_api)   # /functions/v1/*
app.register_blueprint(flyby_api)       # /api/*
app.register_blueprint(duffel_api)      # /api/duffel/*  (real flight search + booking)
app.register_blueprint(plaid_api)       # /api/plaid/*   (card linking + expense capture)
app.register_blueprint(stays_api)       # /api/stays/*   (real hotel search + booking)
app.register_blueprint(oauth_login_api) # /auth/v1/authorize, identities (Google/Microsoft sign-in)
app.register_blueprint(google_api)      # /api/google/*  (Google Calendar sync)
app.register_blueprint(outlook_api)     # /api/outlook/* (Outlook / Microsoft 365 sync)
app.register_blueprint(email_api)       # /api/email/*   (email status + test message)
app.register_blueprint(company_api)     # /api/company/* (company portals: join, request, manage)
app.register_blueprint(billing_api)     # /api/billing/* (company billing: Stripe webhook, company admin view)

# Sign-in portal for @flybyai.net Google accounts (SAML IdP, api/sso_portal.py).
from api.sso_portal import sso_portal  # noqa: E402
app.register_blueprint(sso_portal)     # /sso/*

# Weekly summary emails and airline flight-change alerts (api/background_jobs.py).
from api import background_jobs  # noqa: E402
background_jobs.init_app(app)


# Tell Flask-Login the view function name of your login route
login_manager.login_view = "login"


@login_manager.unauthorized_handler
def unauthorized_callback():
    return redirect(url_for('login', next=request.path))


# register URIs for server pages
@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


@app.context_processor
def inject_user():
    # app_url: where "Open the app" links go — the deployed app in production,
    # not a hardcoded localhost address.
    pending_portals = pending_hours = 0
    if getattr(current_user, "is_authenticated", False) and current_user.is_admin():
        try:
            pending_portals = Company.query.filter_by(_status="pending").count()
        except Exception:  # noqa: BLE001 — a count must never break a page
            pending_portals = 0
        try:
            pending_hours = Timecard.query.filter_by(_status=Timecard.PENDING).count()
        except Exception:  # noqa: BLE001
            pending_hours = 0
    return dict(
        current_user=current_user,
        app_url=(current_app.config.get('APP_URL') or 'http://localhost:8080').rstrip('/'),
        signin_providers=available_providers(),
        pending_portals=pending_portals,
        pending_hours=pending_hours,
    )


# Helper function to check if the URL is safe for redirects
def is_safe_url(target):
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return test_url.scheme in ('http', 'https') and ref_url.netloc == test_url.netloc


@app.route('/login', methods=['GET', 'POST'])
def login():
    """
    Sign in to the operations console: always through the Flyby Authentication
    Service (portal ID + password, admins only — api/sso_portal.py). Email and
    password no longer open the console; anything sent here goes to the portal.
    """
    next_page = request.args.get('next', '') or request.form.get('next', '')
    if next_page and is_safe_url(next_page) and next_page.startswith('/') and not next_page.startswith('//'):
        return redirect(url_for('sso_portal.console_sign_in', next=next_page))
    return redirect(url_for('sso_portal.console_sign_in'))


# ---------------------------------------------------------------------------
# Opening the console from the app
# ---------------------------------------------------------------------------
# The app's "Flyby console" link opens the portal sign-in page. It no longer
# signs anyone in by itself: the portal (admins only) is the console's one way in.

@app.route('/api/console/handoff', methods=['POST'])
@limiter.limit("20 per minute")
def console_handoff():
    """
    The app's "Flyby console" link. It used to sign the app user straight in;
    now it opens the portal sign-in page, the console's only way in.
    """
    target = (request.get_json(silent=True) or {}).get("next") or ""
    base = app.config.get('PUBLIC_BACKEND_URL') or request.host_url.rstrip('/')
    if target.startswith("/") and not target.startswith("//"):
        return jsonify({"url": base + url_for('sso_portal.console_sign_in', next=target)})
    return jsonify({"url": base + url_for('sso_portal.console_sign_in')})


@app.route('/console/enter')
def console_enter():
    """Old one-click console links now open the portal sign-in page instead."""
    return redirect(url_for('sso_portal.console_sign_in'))


@app.route('/account', methods=['GET', 'POST'])
@login_required
def account():
    """
    Your account, for every signed-in user — not just administrators.

    Shows who you are, how you can sign in (password, Google, Microsoft) with
    buttons to connect another, recent sign-ins, and your trips with the
    airline and hotel confirmations they carry. Lets you set or change your
    password, and disconnect a sign-in method as long as another remains.
    """
    import secrets as _secrets
    from flask import session as flask_session
    from model.security import ActiveSession

    if 'csrf' not in flask_session:
        flask_session['csrf'] = _secrets.token_urlsafe(24)
    notice, error = None, None
    if request.args.get('linked'):
        notice = f"{request.args.get('linked').title()} sign-in connected."

    if request.method == 'POST':
        if not _secrets.compare_digest(request.form.get('csrf', ''), flask_session.get('csrf', '')):
            abort(400)
        action = request.form.get('action')
        has_password = not UserIdentity.password_was_never_set(current_user.uuid)

        if action == 'password':
            new_password = request.form.get('new_password', '')
            if len(new_password) < 8:
                error = "Your new password must be at least 8 characters."
            elif new_password != request.form.get('confirm_password', ''):
                error = "The two passwords don't match."
            elif has_password and not current_user.is_password(request.form.get('current_password', '')):
                error = "Your current password is incorrect."
            else:
                current_user.set_password(new_password)
                db.session.commit()
                UserIdentity.mark_password_set(current_user.uuid)
                AuditLog.record(current_user.uuid, "password_changed", True, source="console")
                notice = "Password updated." if has_password else "Password set — you can now also sign in with your email."

        elif action == 'unlink':
            identity = UserIdentity.query.filter_by(id=request.form.get('identity_id', ''),
                                                    _user_id=current_user.uuid).first()
            others = [i for i in UserIdentity.for_user(current_user.uuid) if identity and i.id != identity.id]
            if identity is None:
                error = "That sign-in method wasn't found."
            elif not has_password and not others:
                # Removing it would leave no way to sign in at all.
                error = "Set a password first — otherwise you'd have no way to sign in."
            else:
                name = identity.read()['providerName']
                db.session.delete(identity)
                db.session.commit()
                AuditLog.record(current_user.uuid, "oauth_unlinked", True, provider=identity._provider)
                notice = f"{name} sign-in disconnected."

    identities = [i.read() for i in UserIdentity.for_user(current_user.uuid)]
    linked = {i['provider'] for i in identities}
    sessions = (ActiveSession.query.filter_by(_user_id=current_user.uuid)
                .order_by(ActiveSession._created_at.desc()).limit(8).all())

    trips = []
    for trip in Trip.query.filter_by(_user_id=current_user.uuid).all():
        data = dict(getattr(trip, '_client_data', None) or {})
        flight, hotel = data.get('flight') or {}, data.get('hotel') or {}
        trips.append({
            'destination': data.get('destination') or '—',
            'start': (data.get('startDate') or '')[:10],
            'end': (data.get('endDate') or '')[:10],
            'status': data.get('status') or 'draft',
            'airline': flight.get('airline'),
            'flight_ref': flight.get('bookingReference'),
            'round_trip': flight.get('tripType') == 'round_trip',
            'hotel': hotel.get('name'),
            'hotel_reserved': bool(hotel.get('reserved')),
            'hotel_ref': hotel.get('bookingReference'),
        })
    trips.sort(key=lambda t: t['start'] or '', reverse=True)

    return render_template(
        "account.html",
        csrf=flask_session['csrf'], notice=notice, error=error,
        identities=identities, linked=linked,
        has_password=not UserIdentity.password_was_never_set(current_user.uuid),
        sessions=sessions, trips=trips,
    )


@app.route('/logout')
def logout():
    from api.sso_portal import forget
    logout_user()
    # Also end the portal's "signed in today" on this browser, or the console
    # would sign straight back in.
    return forget(redirect(url_for('index')))


@app.errorhandler(404)  # catch for URL not found
def page_not_found(e):
    # API clients get JSON; browsers get the styled 404 page.
    if request.path.startswith(('/api/', '/auth/', '/rest/', '/storage/', '/functions/')):
        return jsonify({"error": "not_found", "message": "No such endpoint."}), 404
    return render_template('404.html'), 404


@app.route('/')  # connects default URL to index() function
def index():
    """The console landing page: live service status and system totals."""
    from api.duffel_stays import LAST_STATUS
    from api import mailer
    email_status = dict(mailer.LAST_STATUS, configured=mailer.is_configured(),
                        sender=app.config.get("MAIL_FROM"), host=app.config.get("SMTP_HOST"))
    return render_template("index.html", stats=_system_stats(), stays_status=dict(LAST_STATUS),
                           email_status=email_status)


def _system_stats():
    """
    Collect the counts shown on the landing page and admin console.

    Best-effort: a reporting query must never take the page down, so any
    failure degrades to zeros.
    """
    try:
        return {
            "users": User.query.count(),
            "trips": Trip.query.count(),
            "expenses": Expense.query.count(),
            "companies": Company.query.count(),
            "chats": Chat.query.count(),
            "notifications": Notification.query.count(),
            "sessions": ActiveSession.query.filter_by(_revoked=False).count(),
        }
    except Exception as error:  # noqa: BLE001
        app.logger.warning("Could not collect stats: %s", error)
        return {"users": 0, "trips": 0, "expenses": 0, "companies": 0,
                "chats": 0, "notifications": 0, "sessions": 0}


@app.route('/users/table')
@login_required
@admin_required
@ip_allowlist()
def utable():
    """
    The account management console.

    Shows every account with its role and activity, so an admin can see who is
    using the platform and adjust access without touching the database.
    """
    users = User.query.order_by(User._created_at.desc()).all()

    activity = {}
    for user in users:
        try:
            activity[user.uuid] = {
                "trips": Trip.query.filter_by(_user_id=user.uuid).count(),
                "expenses": Expense.query.filter_by(_user_id=user.uuid).count(),
                "role": UserRole.role_for(user.uuid),
                "two_factor": bool(user.profile and user.profile._two_factor_enabled),
                "company": _company_name(user),
            }
        except Exception:  # noqa: BLE001
            activity[user.uuid] = {"trips": 0, "expenses": 0, "role": "user",
                                   "two_factor": False, "company": None}

    # Sign-in portal logins for @flybyai.net Google accounts, by Flyby account.
    # (Employees' own portal logins have no website account, so they're on the Employees page instead.)
    sso = {row._user_id: row.read() for row in SsoAccount.query.filter(SsoAccount._user_id.isnot(None)).all()}
    from api.sso_portal import _base_url, _setting, domain as sso_domain, idp_entity_id, staff_team
    team = staff_team()
    return render_template("utable.html", user_data=users, activity=activity,
                           stats=_system_stats(), sso=sso, sso_domain=sso_domain(),
                           sso_base=_base_url(), sso_entity=idp_entity_id(), sso_acs=_setting("SSO_ACS_URL"),
                           staff_team=team._name if team else None)


def _company_name(user):
    profile = user.profile
    if not profile or not profile.company_id:
        return None
    company = Company.query.get(profile.company_id)
    return company._name if company else None


@app.route('/users/table2')
@login_required
@admin_required
@ip_allowlist()
def u2table():
    # Consolidated into a single management console; keep the route working by
    # redirecting so old links/bookmarks don't break.
    return redirect(url_for('utable'))


# Helper function to extract uploads for a user
@app.route('/companies')
@login_required
@admin_required
@ip_allowlist()
def companies_console():
    """
    Verify company portals.

    A portal lets its admins see their members' trips and expenses, so nobody
    can create one on their own: it is asked for in the app and decided here.
    Pending requests come first.
    """
    order = {"pending": 0, "active": 1, "suspended": 2, "rejected": 3}
    rows = []
    for company in Company.query.order_by(Company._created_at.desc()).all():
        # Workspaces made automatically from email domains before portals
        # existed have no requester and no code; they aren't portals.
        if not company._created_by and not company._join_code:
            continue
        members = Profile.query.filter_by(_company_id=company.id).filter(
            Profile._company_role.in_(("admin", "member"))).all()
        requester = User.by_uuid(company._created_by) if company._created_by else None
        reviewer = User.by_uuid(company._reviewed_by) if company._reviewed_by else None
        same_name = Company.query.filter(
            Company.id != company.id, Company._status == "active",
            db.func.lower(Company._name) == (company._name or "").lower()).first()
        settings = company._settings or {}
        email_domain = ((requester.email if requester else "") or "").split("@")[-1].lower()
        rows.append({
            "company": company,
            "code": format_join_code(company._join_code) if company._join_code else None,
            "requester": requester,
            "requester_title": settings.get("requesterTitle"),
            "website": settings.get("website") or company._domain,
            "team_size": settings.get("teamSize"),
            "note": settings.get("note"),
            # The quickest real check: does the requester's email match the
            # company's website? A Gmail address asking for "acme.com" is
            # worth a second look.
            "email_matches": bool(email_domain and company._domain and
                                  (email_domain == company._domain or email_domain.endswith("." + company._domain))),
            "email_domain": email_domain,
            "admins": [m for m in members if m._company_role == "admin"],
            "member_count": len(members),
            "reviewer": reviewer,
            "duplicate_of": same_name,
            "billing": billing_summary(company) if company._status in ("active", "suspended") else None,
        })
    rows.sort(key=lambda r: (order.get(r["company"]._status, 9), -(r["company"]._created_at.timestamp() if r["company"]._created_at else 0)))
    from api import stripe_billing
    billing_status = {
        "feature": bool(app.config.get("COMPANY_BILLING_ENABLED")),
        "stripe": stripe_billing.mode() if app.config.get("STRIPE_SECRET_KEY") else None,
        "webhook": bool(app.config.get("STRIPE_WEBHOOK_SECRET")),
        "duffel": "live" if app.config.get("DUFFEL_LIVE") else ("test" if app.config.get("DUFFEL_ACCESS_TOKEN") else None),
        "auto": bool(app.config.get("BILLING_AUTO_INVOICE")),
    }
    return render_template("companies.html", rows=rows, stats=_system_stats(), billing_status=billing_status)


def _billing_company_or_404(company_id):
    company = Company.query.get(company_id)
    if not company or (not company._created_by and not company._join_code):
        return None
    return company


@app.route('/companies/<company_id>/billing', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def companies_billing_save(company_id):
    """Turn invoice billing on or off for a company, with its billing email and limits."""
    from api.company_billing import save_billing_settings
    if not request.is_json:
        return jsonify({'error': 'Expected JSON.'}), 400
    company = _billing_company_or_404(company_id)
    if company is None:
        return jsonify({'error': 'No such company portal.'}), 404
    problem = save_billing_settings(company, request.get_json(silent=True) or {}, current_user.uuid)
    if problem:
        return jsonify({'error': problem}), 400
    audit("company_billing_settings", company_id=company.id)
    return jsonify({'message': f"Billing settings saved for {company._name}"}), 200


@app.route('/companies/<company_id>/billing/invoice', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def companies_billing_invoice(company_id):
    """Send the company an invoice now for everything not billed yet."""
    from api.company_billing import invoice_company
    if not request.is_json:
        return jsonify({'error': 'Expected JSON.'}), 400
    company = _billing_company_or_404(company_id)
    if company is None:
        return jsonify({'error': 'No such company portal.'}), 404
    period = datetime.utcnow().strftime("%Y-%m-%d")
    rows, errors = invoice_company(company, period, admin_uuid=current_user.uuid)
    if errors and not rows:
        return jsonify({'error': errors[0]}), 409
    if not rows:
        return jsonify({'message': 'Nothing to invoice: there are no unbilled bookings.'}), 200
    total = sum(r._amount_cents for r in rows) / 100
    note = f" ({errors[0]})" if errors else ""
    return jsonify({'message': f"Invoice sent to {company._name} for ${total:,.2f}{note}"}), 200


@app.route('/companies/<company_id>/billing/charges/<charge_id>/remove', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def companies_billing_remove_charge(company_id, charge_id):
    """Take a booking off the company's bill before it's invoiced."""
    from api.company_billing import remove_charge
    if not request.is_json:
        return jsonify({'error': 'Expected JSON.'}), 400
    company = _billing_company_or_404(company_id)
    if company is None:
        return jsonify({'error': 'No such company portal.'}), 404
    note = ((request.get_json(silent=True) or {}).get('note') or '').strip()
    problem = remove_charge(company, charge_id, current_user.uuid, note)
    if problem:
        return jsonify({'error': problem}), 409
    return jsonify({'message': 'Removed from the bill'}), 200


# ---------------------------------------------------------------------------
# Employees (console, /employees; the old /interns link redirects here).
#
# Add an employee; once their signed onboarding letter is uploaded (with the
# entry or later on their row) the welcome email goes out and they show as
# processed. Everyone gets a Flyby ID. A processed employee can be sent a link
# to claim a portal login with it, which opens their company profile (/me):
# there they submit hours week by week, and an admin approves each submission
# here (approving certifies the week and emails them, as before) or declines
# it with a reason. Admins link their @flybyai.net Google account here once
# it exists, and can issue a work-experience certification letter (PDF,
# emailed as an attachment). Letters and issued certificates are kept
# privately under instance/interns/<id>/ (on the server's data volume, never
# in git); admins and the employee they belong to can open them.
# ---------------------------------------------------------------------------

INTERN_LETTER_MAX_BYTES = 10 * 1024 * 1024
INTERN_REPLY_TO = "ahaan@flybyai.net"
# Who signs the certification letters and emails.
CERT_SIGNER_NAME = os.getenv("CERT_SIGNER_NAME", "Ahaan Vaidyanathan")
CERT_SIGNER_TITLE = os.getenv("CERT_SIGNER_TITLE", "Chief Technology Officer & Work Experience Program Director")
CERT_CONTACT = INTERN_REPLY_TO
CERT_TIMEZONE = "America/Los_Angeles"     # dates on emails and letters are Flyby's local dates
# Who's emailed when an employee submits a timecard for approval.
HOURS_APPROVER_EMAIL = os.getenv("HOURS_APPROVER_EMAIL", INTERN_REPLY_TO)
# What an admin's profile shows for Onboarding (admins have no onboarding letter to process).
ADMIN_ONBOARDING_LABEL = os.getenv("ADMIN_ONBOARDING_LABEL", "Cofounder")
# The supervisor named on every company profile and ID card (not on the supervisor's own).
SUPERVISOR_NAME = os.getenv("SUPERVISOR_NAME", "Ahaan K Vaidyanathan")
SUPERVISOR_EMAIL = os.getenv("SUPERVISOR_EMAIL", INTERN_REPLY_TO)
MAX_PHOTO_BYTES = 8 * 1024 * 1024
PHOTO_SIZE = 320                          # profile photos are kept as 320×320 JPEGs


def _intern_or_404(intern_id):
    return db.session.get(Intern, intern_id)


def _local_date(when=None):
    """'December 10, 2026' in Flyby's time zone (UTC if the zone isn't available)."""
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from model.base import utcnow
    when = (when or utcnow()).replace(tzinfo=timezone.utc)
    try:
        when = when.astimezone(ZoneInfo(CERT_TIMEZONE))
    except Exception:  # noqa: BLE001 — no tz database: UTC is still a true date
        pass
    return f"{when:%B} {when.day}, {when.year}"


def _read_intern_letter(letter):
    """Read an uploaded letter. Returns (bytes, None) or (None, the problem to show)."""
    data = letter.read(INTERN_LETTER_MAX_BYTES + 1)
    if len(data) > INTERN_LETTER_MAX_BYTES:
        return None, 'That file is over 10 MB.'
    if not data.startswith(b"%PDF"):
        return None, 'That file isn\'t a PDF. Upload the signed letter as a PDF.'
    return data, None


def _private_write(folder, filename, data):
    """Write a file only the server can read, under instance/interns/. Returns its path."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, filename)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return path


def _store_intern_letter(intern, filename, data):
    """Write the onboarding letter to the employee's private folder (not committed here)."""
    from werkzeug.utils import secure_filename
    path = _private_write(os.path.join(app.instance_path, "interns", intern.id), "onboarding-letter.pdf", data)
    intern._letter_filename = (secure_filename(filename or "") or "onboarding-letter.pdf")[:255]
    intern._letter_size = len(data)
    intern._letter_path = os.path.relpath(path, app.instance_path)


def _send_private_pdf(relative_path, download_name):
    """Serve a PDF from instance/interns/ (admins only; callers check access)."""
    from flask import send_file
    path = os.path.realpath(os.path.join(app.instance_path, relative_path or ""))
    root = os.path.realpath(os.path.join(app.instance_path, "interns"))
    if not relative_path or not path.startswith(root + os.sep) or not os.path.isfile(path):
        abort(404)
    response = send_file(path, mimetype="application/pdf", as_attachment=False, download_name=download_name)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _send_intern_welcome(intern):
    """Send the welcome email now and record the outcome. Returns (ok, problem)."""
    from api import mailer
    from api.email_templates import intern_welcome
    from model.base import utcnow
    subject, text, html = intern_welcome()
    ok, problem = mailer.send_now(intern._email, subject, text, html, kind="intern_welcome",
                                  reply_to=INTERN_REPLY_TO)
    if ok:
        intern._email_sent_at = utcnow()
        intern._emails_sent = (intern._emails_sent or 0) + 1
        intern._email_error = None
    else:
        intern._email_error = (problem or "The email couldn't be sent.")[:255]
    db.session.commit()
    AuditLog.record(current_user.uuid, "intern_welcome_email", bool(ok), target_type="intern",
                    target_id=intern.id, error=None if ok else intern._email_error)
    return ok, problem


def _portal_summary(account):
    """What the Employees page shows about a portal login (never the hash)."""
    if account is None:
        return None
    return {"portalId": account._portal_id, "googleEmail": account._google_email,
            "lastLoginAt": account.read()["lastLoginAt"], "pending": bool(account._setup_pending),
            "hasWebsiteAccount": bool(account._user_id)}


def _shift_text(shifts):
    return ", ".join(f"{start}–{end}" for start, end in shifts)


def _timecard_view(card, dates):
    """A timecard for the Employees page and emails: its days with shifts, and totals."""
    days = [{**day, "shiftText": _shift_text(day["shifts"])} for day in card.days(dates) if day["shifts"]]
    return {**card.read(), "days": days, "submittedOn": _local_date(card._submitted_at or card._updated_at)}


def _week_label(intern, week):
    """'Week 3 (Feb 8 – Feb 14, 2027)', or 'Week 3' without a start date."""
    from model.timecard import week_dates
    dates = week_dates(intern._start_date, week)
    if not dates:
        return f"Week {week}"
    return f"Week {week} ({dates[0]:%b} {dates[0].day} – {dates[-1]:%b} {dates[-1].day}, {dates[-1].year})"


def _employee_row(intern, hours, certificate, pending=()):
    """Everything the Employees page shows for one person."""
    from model.timecard import week_dates
    weeks = {entry._week: format_hours(entry._centihours) for entry in hours}
    total = sum(entry._centihours for entry in hours)
    uploader = User.by_uuid(intern._uploaded_by) if intern._uploaded_by else None
    row = {**intern.read(), "weeks": weeks, "totalHours": format_hours(total), "totalCentihours": total,
           "uploadedBy": uploader.name if uploader else None, "portal": _portal_summary(intern.portal_account()),
           "startedOn": _local_date_of(intern._start_date),
           "pending": [{**_timecard_view(card, week_dates(intern._start_date, card._week)),
                        "weekLabel": _week_label(intern, card._week), "approvedHours": weeks.get(card._week)}
                       for card in pending]}
    if certificate:
        row["certificate"] = {**certificate.read(), "issuedOn": _local_date(certificate._issued_at),
                              "url": url_for('employees_certificate_file', intern_id=intern.id,
                                             certificate_id=certificate.id)}
    return row


def _local_date_of(day):
    """A calendar date as 'January 25, 2027' (dates have no time zone)."""
    return f"{day:%B} {day.day}, {day.year}" if day else None


def _local_today():
    """Today's date in Flyby's time zone."""
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from model.base import utcnow
    now = utcnow().replace(tzinfo=timezone.utc)
    try:
        now = now.astimezone(ZoneInfo(CERT_TIMEZONE))
    except Exception:  # noqa: BLE001
        pass
    return now.date()


def _own_employee_row():
    """The Employees-page row of the admin signed in to the console, if they have one."""
    if not getattr(current_user, "is_authenticated", False):
        return None
    account = SsoAccount.for_user(current_user.uuid)
    return Intern.for_portal_account(account.id) if account else None


def _parse_start_date(raw):
    """'2027-01-25' → (date, None); '' → (None, None); a problem to show otherwise."""
    from datetime import date as _date
    text = str(raw or "").strip()
    if not text:
        return None, None
    try:
        value = _date.fromisoformat(text)
    except ValueError:
        return None, "Enter the start date as a date."
    if not 2020 <= value.year <= 2100:
        return None, "Enter a real start date."
    return value, None


@app.route('/interns')
@login_required
def interns_console():
    """The page's old address."""
    return redirect(url_for('employees_console'))


@app.route('/employees')
@login_required
@admin_required
@ip_allowlist()
def employees_console():
    """The Employees page: everyone added, their Flyby ID, onboarding letter and
    status, portal login and Flyby Google account, timecards waiting for
    approval, the hours certified each week, and their latest certification
    letter. Admins are listed separately."""
    hours_by_person, latest_certificate, pending_by_person = {}, {}, {}
    for entry in InternHours.query.order_by(InternHours._week).all():
        hours_by_person.setdefault(entry._intern_id, []).append(entry)
    for certificate in InternCertificate.query.order_by(InternCertificate._issued_at).all():
        latest_certificate[certificate._intern_id] = certificate
    for card in (Timecard.query.filter_by(_status=Timecard.PENDING)
                 .order_by(Timecard._week, Timecard._submitted_at).all()):
        pending_by_person.setdefault(card._intern_id, []).append(card)
    rows = [_employee_row(intern, hours_by_person.get(intern.id, []), latest_certificate.get(intern.id),
                          pending_by_person.get(intern.id, []))
            for intern in Intern.query.order_by(Intern._created_at.desc()).all()]
    from api.sso_portal import CLAIM_DAYS, domain as sso_domain
    own = _own_employee_row()
    return render_template("interns.html", employees=[row for row in rows if not row["isAdmin"]],
                           admins=[row for row in rows if row["isAdmin"]], max_week=MAX_WEEK,
                           pending_total=sum(len(row["pending"]) for row in rows), sso_domain=sso_domain(),
                           claim_days=CLAIM_DAYS, own_row_id=own.id if own else None, stats=_system_stats())


@app.route('/employees', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_add():
    """Add an employee. With their signed letter (PDF) the welcome email goes out now;
    without it they wait on the list until the letter is uploaded on their row."""
    import re as _re
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    name = (request.form.get('name') or '').strip()[:120]
    email = (request.form.get('email') or '').strip().lower()
    role = (request.form.get('role') or '').strip()[:80] or DEFAULT_ROLE
    start_date, start_problem = _parse_start_date(request.form.get('startDate'))
    letter = request.files.get('letter')
    if not name:
        return jsonify({'error': "Enter the employee's name."}), 400
    if not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(email) > 255:
        return jsonify({'error': 'Enter a valid email address.'}), 400
    if start_problem:
        return jsonify({'error': start_problem}), 400
    if role.lower() == ADMIN_ROLE.lower():
        return jsonify({'error': 'Admins are listed from their console portal login, not added here. '
                                 'Choose their job title as the role.'}), 400
    data = None
    if letter is not None and letter.filename:
        data, problem = _read_intern_letter(letter)
        if problem:
            return jsonify({'error': problem}), 400
    if Intern.query.filter(db.func.lower(Intern._email) == email).first():
        return jsonify({'error': f'{email} is already on the list.'}), 409

    intern = Intern(_name=name, _email=email, _role=role, _uploaded_by=current_user.uuid, _flyby_id=new_flyby_id(),
                    _start_date=start_date)
    db.session.add(intern)
    db.session.flush()
    if data is not None:
        _store_intern_letter(intern, letter.filename, data)
    db.session.commit()
    audit("intern_added", intern_id=intern.id)
    AuditLog.record(current_user.uuid, "intern_added", True, target_type="intern", target_id=intern.id)

    if data is None:
        return jsonify({'message': f'{name} added. Upload their signed letter on their row when it comes back '
                                   'and the welcome email goes out then.', 'waiting': True}), 201
    ok, problem = _send_intern_welcome(intern)
    if ok:
        return jsonify({'message': f'{name} added and processed. Welcome email sent to {email}.', 'emailed': True}), 201
    return jsonify({'message': f"{name} added, but the welcome email didn't send: {problem}. Use Resend email.",
                    'emailed': False}), 201


@app.route('/employees/<intern_id>/letter', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_upload_letter(intern_id):
    """Upload the signed onboarding letter to someone already on the list. If they
    haven't had the welcome email yet it goes out now and they show as processed."""
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    if intern._letter_path:
        return jsonify({'error': f'{intern._name} already has a signed letter on file.'}), 409
    letter = request.files.get('letter')
    if letter is None or not letter.filename:
        return jsonify({'error': 'Choose their signed onboarding letter (PDF).'}), 400
    data, problem = _read_intern_letter(letter)
    if problem:
        return jsonify({'error': problem}), 400
    _store_intern_letter(intern, letter.filename, data)
    db.session.commit()
    audit("intern_letter_uploaded", intern_id=intern.id)
    AuditLog.record(current_user.uuid, "intern_letter_uploaded", True, target_type="intern", target_id=intern.id)

    if intern._email_sent_at:   # already welcomed: just keep the letter on record
        return jsonify({'message': f'Letter saved for {intern._name}.', 'emailed': None}), 200
    ok, problem = _send_intern_welcome(intern)
    if ok:
        return jsonify({'message': f'Letter saved and {intern._name} is processed. Welcome email sent to '
                                   f'{intern._email}.', 'emailed': True}), 200
    return jsonify({'message': f"Letter saved, but the welcome email didn't send: {problem}. Use Resend email.",
                    'emailed': False}), 200


@app.route('/employees/<intern_id>/letter')
@login_required
@admin_required
@ip_allowlist()
def employees_letter(intern_id):
    """Open an employee's signed onboarding letter (admins only)."""
    intern = _intern_or_404(intern_id)
    if intern is None:
        abort(404)
    return _send_private_pdf(intern._letter_path, intern._letter_filename or "onboarding-letter.pdf")


@app.route('/employees/<intern_id>/resend', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_resend(intern_id):
    """Send the welcome email again."""
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    if not intern._letter_path:   # the email says their letter has been processed
        return jsonify({'error': 'Upload their signed letter first. The welcome email goes out then.'}), 400
    ok, problem = _send_intern_welcome(intern)
    if ok:
        return jsonify({'message': f'Welcome email sent to {intern._email}.'}), 200
    return jsonify({'error': f"The email didn't send: {problem}"}), 502


def _certify_hours(intern, week, centihours, reviewer_uuid):
    """
    Certify an employee's hours for one week and email them the certification
    (what Save hours used to do, now run when an admin approves hours the
    employee submitted). Returns (changed, ok, problem, total centihours):
    certifying the hours a week already has changes nothing and sends nothing.
    """
    from api import mailer
    from api.email_templates import hours_certified
    from model.base import utcnow
    entry = InternHours.query.filter_by(_intern_id=intern.id, _week=week).first()
    if entry is not None and entry._centihours == centihours:
        return False, None, None, intern.total_centihours()
    updated = entry is not None
    if entry is None:
        entry = InternHours(_intern_id=intern.id, _week=week)
        db.session.add(entry)
    entry._centihours = centihours
    entry._certified_by = reviewer_uuid
    entry._certified_at = utcnow()
    db.session.commit()

    total = intern.total_centihours()
    subject, text, html = hours_certified(
        intern._name, week, format_hours(centihours), format_hours(total), _local_date(entry._certified_at),
        CERT_SIGNER_NAME, CERT_SIGNER_TITLE, updated=updated)
    ok, problem = mailer.send_now(intern._email, subject, text, html, kind="hours_certified",
                                  reply_to=INTERN_REPLY_TO)
    entry._email_sent_at = utcnow() if ok else entry._email_sent_at
    entry._email_error = None if ok else (problem or "The email couldn't be sent.")[:255]
    db.session.commit()
    AuditLog.record(reviewer_uuid, "intern_hours_certified", True, target_type="intern", target_id=intern.id,
                    week=week, hours=format_hours(centihours), emailed=bool(ok))
    return True, ok, problem, total


def _timecard_or_none(intern, timecard_id):
    card = db.session.get(Timecard, timecard_id)
    if card is None or intern is None or card._intern_id != intern.id:
        return None
    return card


def _weeks_payload(intern):
    hours = intern.hours()
    pending = Timecard.query.filter_by(_intern_id=intern.id, _status=Timecard.PENDING).count()
    return {'weeks': {e._week: format_hours(e._centihours) for e in hours},
            'totalHours': format_hours(sum(e._centihours for e in hours)), 'pendingCount': pending}


def _review_problem(intern, card):
    """Why this timecard can't be reviewed right now, or None. Any admin reviews any
    timecard, their own included."""
    if card is None:
        return 'No such timecard.', 404
    if card._status != Timecard.PENDING:
        return f'This timecard was already {card._status if card._status != Timecard.DRAFT else "withdrawn"}.', 409
    return None


@app.route('/employees/<intern_id>/timecards/<timecard_id>/approve', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_approve_timecard(intern_id, timecard_id):
    """Approve a submitted timecard: its week total is certified and they get the certification email."""
    from model.base import utcnow
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    card = _timecard_or_none(intern, timecard_id)
    problem = _review_problem(intern, card)
    if problem:
        return jsonify({'error': problem[0]}), problem[1]
    week, centihours = card._week, card._centihours
    card._status = Timecard.APPROVED
    card._reviewed_by = current_user.uuid
    card._reviewed_at = utcnow()
    db.session.commit()
    changed, ok, problem, total = _certify_hours(intern, week, centihours, current_user.uuid)
    AuditLog.record(current_user.uuid, "timecard_approved", True, target_type="intern", target_id=intern.id,
                    week=week, hours=format_hours(centihours), timecard_id=card.id)

    payload = {**_weeks_payload(intern), 'week': week, 'emailed': ok}
    if not changed:
        return jsonify({**payload, 'message': f'Approved. Week {week} was already certified at '
                                              f'{format_hours(centihours)} hours, so no email was sent.'}), 200
    saved = (f'Week {week} approved for {intern._name}: {format_hours(centihours)} hours '
             f'(total {format_hours(total)}).')
    if ok:
        return jsonify({**payload, 'message': f'{saved} Certification emailed to {intern._email}.'}), 200
    return jsonify({**payload, 'message': f"{saved} The certification email didn't send: {problem}"}), 200


@app.route('/employees/<intern_id>/timecards/<timecard_id>/decline', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_decline_timecard(intern_id, timecard_id):
    """Decline a submitted timecard, with a reason that's emailed to them."""
    from api import mailer
    from api.email_templates import hours_declined
    from api.sso_portal import _base_url
    from model.base import utcnow
    from model.timecard import MAX_NOTE
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    card = _timecard_or_none(intern, timecard_id)
    problem = _review_problem(intern, card)
    if problem:
        return jsonify({'error': problem[0]}), problem[1]
    reason = ((request.get_json(silent=True) or {}).get('reason') or '').strip()
    if not reason:
        return jsonify({'error': 'Say why, so they can fix it. It goes in the email to them.'}), 400
    if len(reason) > MAX_NOTE:
        return jsonify({'error': f'Keep the reason under {MAX_NOTE} characters.'}), 400
    card._status = Timecard.DECLINED
    card._reviewed_by = current_user.uuid
    card._reviewed_at = utcnow()
    card._decline_reason = reason
    db.session.commit()
    subject, text, html = hours_declined(intern._name, card._week, format_hours(card._centihours), reason,
                                         f"{_base_url()}/me/timecard?week={card._week}")
    ok, problem = mailer.send_now(intern._email, subject, text, html, kind="hours_declined",
                                  reply_to=INTERN_REPLY_TO)
    AuditLog.record(current_user.uuid, "timecard_declined", True, target_type="intern", target_id=intern.id,
                    week=card._week, timecard_id=card.id, emailed=bool(ok))
    payload = {**_weeks_payload(intern), 'week': card._week, 'emailed': ok}
    done = f'Week {card._week} declined for {intern._name}.'
    if ok:
        return jsonify({**payload, 'message': f'{done} They were emailed the reason.'}), 200
    return jsonify({**payload, 'message': f"{done} The email to them didn't send: {problem}"}), 200


@app.route('/employees/<intern_id>/start-date', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_start_date(intern_id):
    """Set (or clear) an employee's start date: Week 1 of their timecard starts on it."""
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    start_date, problem = _parse_start_date((request.get_json(silent=True) or {}).get('startDate'))
    if problem:
        return jsonify({'error': problem}), 400
    intern._start_date = start_date
    db.session.commit()
    AuditLog.record(current_user.uuid, "employee_start_date", True, target_type="intern", target_id=intern.id,
                    start_date=start_date.isoformat() if start_date else None)
    if start_date is None:
        return jsonify({'message': f"{intern._name}'s start date was cleared."}), 200
    return jsonify({'message': f"{intern._name} starts {_local_date_of(start_date)}: Week 1 of their timecard "
                               "begins that day.", 'startDate': start_date.isoformat()}), 200


@app.route('/employees/<intern_id>/photo')
@login_required
@admin_required
@ip_allowlist()
def employees_photo(intern_id):
    """An employee's profile photo, for the Employees page."""
    intern = _intern_or_404(intern_id)
    if intern is None:
        abort(404)
    return _send_photo(intern)


@app.route('/employees/<intern_id>/portal-invite', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_portal_invite(intern_id):
    """
    Email a processed employee their Flyby ID and a link to claim their portal
    login. Sending again replaces the earlier link. If the email can't be sent,
    the link comes back for the admin to pass on privately.

    An admin whose portal login was made but never set up (still waiting) gets
    the same email: the link finishes that login, keeping its console access
    and Google link. ``sendTo`` sends it to another address this once (for
    someone who can't open their @flybyai.net inbox before they're set up).
    """
    import re as _re
    from api import mailer
    from api.email_templates import portal_invite
    from api.sso_portal import CLAIM_DAYS, _base_url, domain as sso_domain, new_claim_link, renew_setup
    from model.base import utcnow
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    account = intern.portal_account()
    if account is not None and not account._setup_pending:
        if intern.is_admin_row:
            return jsonify({'error': f'{intern._name} already has a portal login.'}), 409
        return jsonify({'error': f'{intern._name} already claimed their portal login.'}), 409
    if account is None and intern.is_admin_row:
        return jsonify({'error': 'Admins are listed from their portal logins; this one has none.'}), 409
    if account is None and not intern.processed:
        return jsonify({'error': 'Process them first: upload their signed letter so the welcome email goes out.'}), 400
    send_to = str((request.get_json(silent=True) or {}).get('sendTo') or '').strip().lower() or intern._email
    if not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", send_to) or len(send_to) > 255:
        return jsonify({'error': 'Enter a valid email address to send it to.'}), 400
    if not intern._flyby_id:
        intern._flyby_id = new_flyby_id()
    link = new_claim_link(intern)
    db.session.commit()                       # the new link is the only one that works from here
    if account is not None:
        renew_setup(account)                  # and any setup email sent before this stops working
    subject, text, html = portal_invite(intern._name, intern._flyby_id, link, f"{_base_url()}/sso/console",
                                        days=CLAIM_DAYS, google_domain=sso_domain(),
                                        google_email=account._google_email if account else None,
                                        console=bool(account and account._user_id))
    ok, problem = mailer.send_now(send_to, subject, text, html, kind="employee_portal_invite",
                                  reply_to=INTERN_REPLY_TO)
    if ok:
        intern._portal_invite_sent_at = utcnow()
        intern._portal_invites_sent = (intern._portal_invites_sent or 0) + 1
        intern._portal_invite_error = None
    else:
        intern._portal_invite_error = (problem or "The email couldn't be sent.")[:255]
    db.session.commit()
    AuditLog.record(current_user.uuid, "employee_portal_invite", bool(ok), target_type="intern",
                    target_id=intern.id, error=None if ok else intern._portal_invite_error)
    if ok:
        return jsonify({'message': f'Portal setup link sent to {send_to} with Flyby ID {intern._flyby_id}.',
                        'emailed': True, 'sentAt': intern.read()['portalInviteSentAt']}), 200
    return jsonify({'message': "The email couldn't be sent. Pass this link on privately (it works for "
                               f"{CLAIM_DAYS} days, with Flyby ID {intern._flyby_id}).",
                    'emailed': False, 'problem': problem, 'claimLink': link}), 200


@app.route('/employees/<intern_id>/google', methods=['POST', 'DELETE'])
@login_required
@admin_required
@ip_allowlist()
def employees_google(intern_id):
    """
    Link the employee's @flybyai.net Google account to their portal login (POST)
    and email their personal address that it's ready; or unlink it (DELETE).
    Make the account in Google Admin first. Admins' links are on Accounts.
    """
    from api import mailer
    from api.email_templates import google_account_ready
    from api.sso_portal import PortalError, _base_url, link_google_account, unlink_google_account
    from model.base import utcnow
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    if intern.is_admin_row:
        return jsonify({'error': "Admins' Google accounts are managed on the Accounts page."}), 409
    account = intern.portal_account()
    if account is None:
        return jsonify({'error': 'They need to claim their portal login first. Send them the setup link.'}), 400
    if request.method == 'DELETE':
        if not account._google_email:
            return jsonify({'error': 'No Google account is linked.'}), 404
        email = account._google_email
        unlink_google_account(account)
        intern._google_linked_at = None
        db.session.commit()
        AuditLog.record(current_user.uuid, "employee_google_unlinked", True, target_type="intern",
                        target_id=intern.id, google_email=email)
        return jsonify({'message': f'{email} unlinked. Their portal login still opens their company profile.'}), 200

    try:
        email = link_google_account(account, (request.get_json(silent=True) or {}).get('googleEmail'))
    except PortalError as error:
        return jsonify({'error': str(error)}), 400
    intern._google_linked_at = utcnow()
    db.session.commit()
    subject, text, html = google_account_ready(intern._name, email, account._portal_id, f"{_base_url()}/sso/console")
    ok, problem = mailer.send_now(intern._email, subject, text, html, kind="employee_google_ready",
                                  reply_to=INTERN_REPLY_TO)
    intern._google_notice_sent_at = utcnow() if ok else intern._google_notice_sent_at
    intern._google_notice_error = None if ok else (problem or "The email couldn't be sent.")[:255]
    db.session.commit()
    AuditLog.record(current_user.uuid, "employee_google_linked", True, target_type="intern", target_id=intern.id,
                    google_email=email, emailed=bool(ok))
    if ok:
        return jsonify({'message': f'{email} linked. {intern._name} was emailed at {intern._email} that it\'s ready.',
                        'googleEmail': email, 'emailed': True}), 200
    return jsonify({'message': f"{email} linked, but the email to {intern._email} didn't send: {problem}",
                    'googleEmail': email, 'emailed': False}), 200


def _certificate_pdf(intern, number, issued_on):
    from api.certificate_pdf import build_certificate_pdf
    hours = intern.hours()
    pdf = build_certificate_pdf(
        name=intern._name, role=intern.role, total_hours=format_hours(sum(e._centihours for e in hours)),
        weeks=[(e._week, format_hours(e._centihours)) for e in hours], issued_on=issued_on, number=number,
        signer_name=CERT_SIGNER_NAME, signer_title=CERT_SIGNER_TITLE, contact_email=CERT_CONTACT,
        logo_path=os.path.join(app.root_path, "static", "assets", "flyby-logo.png"))
    return pdf, hours


def _certificate_filename(intern):
    import re as _re
    safe = _re.sub(r"[^A-Za-z0-9 .'-]+", "", intern._name).strip() or "Employee"
    return f"Flyby AI Work Experience Certificate - {safe}.pdf"


@app.route('/employees/<intern_id>/certificate/preview')
@login_required
@admin_required
@ip_allowlist()
def employees_certificate_preview(intern_id):
    """The certification letter as it would be issued right now. Nothing is stored or sent."""
    intern = _intern_or_404(intern_id)
    if intern is None:
        abort(404)
    if intern.total_centihours() <= 0:
        return "Log at least one week of hours first, then preview the letter.", 400
    pdf, _hours = _certificate_pdf(intern, "PREVIEW (not issued)", _local_date())
    response = app.response_class(pdf, mimetype="application/pdf")
    response.headers["Content-Disposition"] = 'inline; filename="certificate-preview.pdf"'
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route('/employees/<intern_id>/certificate', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_issue_certificate(intern_id):
    """Issue a work-experience certification letter for the hours certified so far:
    build the PDF, keep it on record and email it to the employee as an attachment."""
    import secrets
    from api import mailer
    from api.email_templates import certificate_issued
    from model.base import utcnow
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    total = intern.total_centihours()
    if total <= 0:
        return jsonify({'error': 'Log at least one week of hours first.'}), 400

    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    number = None
    for _attempt in range(5):
        candidate = "FLY-WX-" + "".join(secrets.choice(alphabet) for _ in range(6))
        if not InternCertificate.query.filter_by(_number=candidate).first():
            number = candidate
            break
    if number is None:
        return jsonify({'error': "Couldn't make a certificate number. Try again."}), 500

    issued_at = utcnow()
    issued_on = _local_date(issued_at)
    pdf, hours = _certificate_pdf(intern, number, issued_on)
    certificate = InternCertificate(_number=number, _intern_id=intern.id, _role=intern.role,
                                    _total_centihours=total, _weeks_logged=len(hours),
                                    _issued_by=current_user.uuid, _issued_at=issued_at)
    path = _private_write(os.path.join(app.instance_path, "interns", intern.id, "certificates"), f"{number}.pdf", pdf)
    certificate._file_path = os.path.relpath(path, app.instance_path)
    db.session.add(certificate)
    db.session.commit()

    subject, text, html = certificate_issued(intern._name, intern.role, format_hours(total), len(hours), issued_on,
                                             number, CERT_SIGNER_NAME, CERT_SIGNER_TITLE)
    ok, problem = mailer.send_now(intern._email, subject, text, html, kind="certificate_issued",
                                  reply_to=INTERN_REPLY_TO,
                                  attachments=[(_certificate_filename(intern), pdf, "application/pdf")])
    certificate._email_sent_at = utcnow() if ok else None
    certificate._email_error = None if ok else (problem or "The email couldn't be sent.")[:255]
    db.session.commit()
    AuditLog.record(current_user.uuid, "intern_certificate_issued", True, target_type="intern", target_id=intern.id,
                    number=number, hours=format_hours(total), emailed=bool(ok))

    url = url_for('employees_certificate_file', intern_id=intern.id, certificate_id=certificate.id)
    result = {'number': number, 'url': url, 'issuedOn': issued_on, 'totalHours': format_hours(total), 'emailed': bool(ok)}
    if ok:
        return jsonify({**result, 'message': f'Certification letter {number} ({format_hours(total)} hours) '
                                             f'emailed to {intern._email}.'}), 200
    return jsonify({**result, 'message': f"Letter {number} was made, but the email didn't send: {problem}"}), 200


@app.route('/employees/<intern_id>/certificates/<certificate_id>')
@login_required
@admin_required
@ip_allowlist()
def employees_certificate_file(intern_id, certificate_id):
    """Open a certification letter that was issued (the exact PDF that was emailed)."""
    certificate = db.session.get(InternCertificate, certificate_id)
    intern = _intern_or_404(intern_id)
    if certificate is None or intern is None or certificate._intern_id != intern.id:
        abort(404)
    return _send_private_pdf(certificate._file_path, _certificate_filename(intern))


# ---------------------------------------------------------------------------
# Company profile (/me): an employee's own page, like UCPath with a CalTime
# timecard. It's the only page an employee's portal login opens; admins open
# theirs from the console menu (My profile) and keep the console.
#
# Employees get their own session (api.sso_portal.employee_session), never
# Flask-Login, so no console page or admin action is reachable from it.
# Admins come through their console sign-in. Either way the page is about the
# signed-in person's own Employees-page row, and nobody else's.
# ---------------------------------------------------------------------------

VIEW_AS_KEY = "flyby_view_as"   # an admin opened an employee's company profile ("Open profile" on the Employees page)
VIEW_AS_HOURS = 2               # ...for at most this long, then they're back on their own profile


def _view_as_target():
    """
    The employee whose company profile the signed-in admin opened, or None.
    Only for the admin who opened it, only while they're still an admin, never
    an admin row, and for VIEW_AS_HOURS at most. Nothing about the employee's
    own login changes: this lives in the admin's session only.
    """
    import time
    from flask import session
    data = session.get(VIEW_AS_KEY)
    if not isinstance(data, dict):
        return None
    employee = None
    if (getattr(current_user, "is_authenticated", False) and current_user.is_admin()
            and data.get("by") == current_user.uuid and time.time() - float(data.get("t") or 0) < VIEW_AS_HOURS * 3600):
        employee = db.session.get(Intern, data.get("i")) if data.get("i") else None
    if employee is None or employee.is_admin_row:
        session.pop(VIEW_AS_KEY, None)
        return None
    return employee


def _portal_person():
    """(portal login, employee row, is_admin) for whoever is signed in to the company profile.
    An admin who opened an employee's profile gets that employee, exactly as they see it."""
    from api.sso_portal import employee_session
    account, employee = employee_session()
    if employee is not None:
        return account, employee, False
    if getattr(current_user, "is_authenticated", False) and current_user.is_admin():
        target = _view_as_target()
        if target is not None:
            request.environ[VIEW_AS_KEY] = target.id     # this request only
            return target.portal_account(), target, False
        account = SsoAccount.for_user(current_user.uuid)
        return account, (Intern.for_portal_account(account.id) if account else None), True
    return None, None, False


def _portal_signed_out():
    return redirect('/sso/console?next=/me')


def _profile_response(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def _person_view(account, employee, is_admin):
    """The identity shown top left on every profile page."""
    name = employee._name.strip()
    initials = "".join(part[:1] for part in name.split()[:2]).upper() or "?"
    has_photo = _has_photo(employee)
    photo = f"/me/photo?v={int(employee._photo_updated_at.timestamp())}" if has_photo else None
    if photo is None and is_admin:
        profile = current_user.profile if getattr(current_user, "is_authenticated", False) else None
        photo = profile.avatar_url if profile and profile.avatar_url else None
    return {"name": name, "firstName": name.split()[0] if name else "", "initials": initials, "role": employee.role,
            "flybyId": employee._flyby_id, "photo": photo, "hasOwnPhoto": has_photo,
            "isAdmin": is_admin, "portalId": account._portal_id if account else None}


def _viewing_as(employee):
    """Whether this request is an admin acting on this employee's profile."""
    return employee is not None and request.environ.get(VIEW_AS_KEY) == employee.id


def _render_portal(template, account, employee, is_admin, **context):
    from api.sso_portal import domain as sso_domain
    viewing_as = {"viewer": current_user.name or current_user.uid} if _viewing_as(employee) else None
    page = render_template(template, person=_person_view(account, employee, is_admin), sso_domain=sso_domain(),
                           viewing_as=viewing_as, **context)
    return _profile_response(app.make_response(page))


def _no_profile_page():
    """An admin who isn't on the Employees list has no company profile yet."""
    page = render_template("portal/no_profile.html")
    return _profile_response(app.make_response((page, 404)))


def _supervisor_for(account, employee):
    """Who the person reports to, or None for the supervisor themselves."""
    supervisor = SUPERVISOR_EMAIL.strip().lower()
    own = {(employee._email or "").strip().lower(), ((account._google_email if account else None) or "").strip().lower()}
    return None if not SUPERVISOR_NAME or (supervisor and supervisor in own) else SUPERVISOR_NAME


def _hours_summary(employee):
    """Certified total and how many weeks are approved, waiting and in draft."""
    hours = employee.hours()
    cards = Timecard.query.filter(Timecard._intern_id == employee.id, Timecard._status.in_(Timecard.OPEN)).all()
    return {"total": format_hours(sum(e._centihours for e in hours)), "weeksApproved": len(hours),
            "waiting": sum(1 for c in cards if c._status == Timecard.PENDING),
            "drafts": sum(1 for c in cards if c._status == Timecard.DRAFT)}


@app.route('/me')
def employee_profile():
    """The company profile: their information, job details, hours at a glance and documents."""
    account, employee, is_admin = _portal_person()
    if account is None and employee is None and not is_admin:
        return _portal_signed_out()
    if employee is None:
        return _no_profile_page()
    from model.timecard import week_for
    certificates = [{**certificate.read(), "issuedOn": _local_date(certificate._issued_at),
                     "url": url_for('employee_certificate', certificate_id=certificate.id)}
                    for certificate in InternCertificate.query.filter_by(_intern_id=employee.id)
                    .order_by(InternCertificate._issued_at.desc()).all()]
    details = {
        "email": employee._email, "googleEmail": account._google_email if account else None,
        "processedOn": _local_date(employee._email_sent_at) if employee.processed else None,
        "startedOn": _local_date_of(employee._start_date), "addedOn": _local_date(employee._created_at),
        "hasLetter": bool(employee._letter_path), "isAdminRow": employee.is_admin_row,
        "lastLogin": _local_date(account._last_login_at) if account and account._last_login_at else None,
        "currentWeek": week_for(employee._start_date, _local_today(), MAX_WEEK),
    }
    return _render_portal("portal/profile.html", account, employee, is_admin, active="profile", details=details,
                          hours=_hours_summary(employee), certificates=certificates,
                          supervisor=_supervisor_for(account, employee), supervisor_email=SUPERVISOR_EMAIL,
                          admin_onboarding=ADMIN_ONBOARDING_LABEL)


# Code 39 (any barcode scanner reads it): nine bars and spaces per character, three of them wide.
_CODE39 = {"0": "nnnwwnwnn", "1": "wnnwnnnnw", "2": "nnwwnnnnw", "3": "wnwwnnnnn", "4": "nnnwwnnnw",
           "5": "wnnwwnnnn", "6": "nnwwwnnnn", "7": "nnnwnnwnw", "8": "wnnwnnwnn", "9": "nnwwnnwnn",
           "*": "nwnnwnwnn"}


def _code39(digits, narrow=2, wide=5):
    """The bars of a Code 39 barcode for a run of digits: ([(x, width), ...], total width with quiet zones)."""
    x, bars = 10 * narrow, []
    for char in f"*{digits}*":
        for position, kind in enumerate(_CODE39[char]):
            width = wide if kind == "w" else narrow
            if position % 2 == 0:
                bars.append((x, width))
            x += width
        x += narrow
    return bars, x - narrow + 10 * narrow


@app.route('/me/card')
def employee_id_card():
    """The staff ID card, front and back, made from the profile and ready to print at card size."""
    account, employee, is_admin = _portal_person()
    if account is None and employee is None and not is_admin:
        return _portal_signed_out()
    if employee is None:
        return _no_profile_page()
    flyby_id = (employee._flyby_id or "").strip()
    bars, width = _code39(flyby_id) if flyby_id.isdigit() else ([], 0)
    role = employee.role
    start, today = employee._start_date, _local_today()
    card = {
        "designation": "Intern" if "intern" in role.lower() else "Staff",
        "flybyId": f"{flyby_id[:4]} {flyby_id[4:]}" if len(flyby_id) == 8 else flyby_id,
        "started": f"{start:%m/%d/%Y}" if start else None,
        "issued": f"{today:%m/%d/%Y}",
        "supervisor": _supervisor_for(account, employee), "supervisorEmail": SUPERVISOR_EMAIL,
        "barcode": {"bars": bars, "width": width, "text": flyby_id},
    }
    return _render_portal("portal/card.html", account, employee, is_admin, active="card", card=card)


def _week_states(employee):
    """
    Each week's state for the week picker and the All weeks table: {week: {...}}.
    Weeks run from Week 1 to this week (to Week 1 before the start date, and
    Week 30 without one), and further if a later week already has hours.
    """
    from model.timecard import week_dates, week_for
    certified = {entry._week: entry for entry in employee.hours()}
    cards = Timecard.query.filter_by(_intern_id=employee.id).order_by(Timecard._updated_at).all()
    open_cards, reviewed = {}, {}
    for card in cards:
        if card._status in Timecard.OPEN:
            open_cards[card._week] = card
        else:
            reviewed[card._week] = card
    if employee._start_date:
        last_week = week_for(employee._start_date, _local_today(), MAX_WEEK) or 1
    else:
        last_week = UNDATED_WEEKS
    last_week = min(max([last_week, *certified, *open_cards, *reviewed]), MAX_WEEK)
    states = {}
    for week in range(1, last_week + 1):
        dates = week_dates(employee._start_date, week)
        open_card, last, entry = open_cards.get(week), reviewed.get(week), certified.get(week)
        status = (open_card._status if open_card else (last._status if last else None))
        if status is None and entry is not None:
            status = Timecard.APPROVED
        states[week] = {
            "week": week, "status": status,
            "range": (f"{dates[0]:%b} {dates[0].day} – {dates[-1]:%b} {dates[-1].day}" if dates else None),
            "certified": f"{entry._centihours / 100:.2f}" if entry else None,
            "hours": (open_card.hours if open_card else (last.hours if last else None)),
        }
    return states


@app.route('/me/timecard')
def employee_timecard():
    """The CalTime-style timecard for one week: clock-in and clock-out times for each day,
    with shift, daily and week totals, saved as a draft or submitted for approval."""
    from model.timecard import MAX_NOTE, MAX_SHIFTS, week_dates, week_for
    account, employee, is_admin = _portal_person()
    if account is None and employee is None and not is_admin:
        return _portal_signed_out()
    if employee is None:
        return _no_profile_page()
    today = _local_today()
    current = week_for(employee._start_date, today, MAX_WEEK)
    try:
        week = int(request.args.get('week') or 0)
    except ValueError:
        week = 0
    states = _week_states(employee)
    if week not in states:
        # This week if the start date is set, else the first week not done yet.
        week = current or next((w for w, st in states.items() if st["status"] not in ("approved", "pending")), 1)
    dates = week_dates(employee._start_date, week)
    open_card = Timecard.open_for(employee.id, week)
    last = Timecard.last_reviewed(employee.id, week)
    certified = InternHours.query.filter_by(_intern_id=employee.id, _week=week).first()
    shown = open_card or last
    card = {
        "week": week, "status": open_card._status if open_card else (last._status if last else "new"),
        "days": (shown.days(dates) if shown else Timecard().days(dates)),
        "note": shown._note if shown else "", "hours": shown.hours if shown else "0.00",
        "submittedOn": _local_date(shown._submitted_at) if shown and shown._submitted_at else None,
        "savedOn": _local_date(shown._updated_at) if shown else None,
        "reviewedOn": _local_date(last._reviewed_at) if last and last._reviewed_at else None,
        "declineReason": last._decline_reason if last and last._status == Timecard.DECLINED else None,
        "lastStatus": last._status if last else None,
        "certified": format_hours(certified._centihours) if certified else None,
        "certifiedOn": _local_date(certified._certified_at) if certified else None,
        "range": states[week]["range"], "year": dates[-1].year if dates else None,
        "startsOn": _local_date_of(dates[0]) if dates and dates[0] > today else None,
        "future": [bool(dates and day > today) for day in (dates or [None] * 7)],
        "todayIndex": next((index for index, day in enumerate(dates or []) if day == today), None),
        "needsPhoto": not _has_photo(employee),
    }
    return _render_portal("portal/timecard.html", account, employee, is_admin, active="timecard", card=card,
                          weeks=list(states.values()), current_week=current, last_week=len(states), max_note=MAX_NOTE,
                          max_shifts=MAX_SHIFTS, start_date=_local_date_of(employee._start_date),
                          total=_hours_summary(employee)["total"])


def _notify_timecard_submitted(employee, card, correction):
    """Email the approver that a timecard is waiting. Records the outcome on the timecard."""
    from api import mailer
    from api.email_templates import hours_submitted
    from api.sso_portal import _base_url
    from model.base import utcnow
    from model.timecard import week_dates
    dates = week_dates(employee._start_date, card._week)
    days = [(day["label"], _shift_text(day["shifts"]), f'{day["hours"]} h') for day in card.days(dates) if day["shifts"]]
    subject, text, html = hours_submitted(employee._name, card._week, format_hours(card._centihours), card._note,
                                          f"{_base_url()}/employees", correction=correction, days=days,
                                          week_label=_week_label(employee, card._week))
    ok, problem = mailer.send_now(HOURS_APPROVER_EMAIL, subject, text, html, kind="hours_submitted",
                                  reply_to=employee._email)
    card._notified_at = utcnow() if ok else card._notified_at
    card._notify_error = None if ok else (problem or "The email couldn't be sent.")[:255]
    db.session.commit()


def _portal_post_guard():
    """The signed-in person for a company-profile action, or (None, error response)."""
    account, employee, is_admin = _portal_person()
    if employee is None:
        if is_admin:
            return None, (jsonify({'error': "You're not on the Employees list, so you have no timecard."}), 404)
        return None, (jsonify({'error': 'Your sign-in ended. Sign in again.'}), 401)
    if not _same_origin():
        return None, (jsonify({'error': 'Request refused.'}), 403)
    if _viewing_as(employee):
        # An admin acting on an employee's profile: on the record, with who did it.
        AuditLog.record(current_user.uuid, "employee_view_as_action", True, target_type="intern", target_id=employee.id,
                        path=request.path, request_action=(request.get_json(silent=True) or {}).get('action') if request.is_json else None)
    return (account, employee, is_admin), None


@app.route('/me/timecard', methods=['POST'])
@limiter.limit("60 per minute; 600 per day")
def employee_save_timecard():
    """Save a week's timecard as a draft, or submit it for approval (action: save | submit)."""
    from model.base import utcnow
    from model.timecard import MAX_NOTE, TimecardError, minutes_to_centihours, parse_entries, week_dates
    person, error = _portal_post_guard()
    if error:
        return error
    _account, employee, _is_admin = person
    if not request.is_json:
        return jsonify({'error': 'Request refused.'}), 403
    body = request.get_json(silent=True) or {}
    try:
        week = int(body.get('week'))
    except (TypeError, ValueError):
        week = 0
    if not 1 <= week <= MAX_WEEK:
        return jsonify({'error': f'Choose a week from 1 to {MAX_WEEK}.'}), 400
    action = body.get('action')
    if action not in ('save', 'submit'):
        return jsonify({'error': 'Request refused.'}), 400
    if not _has_photo(employee):
        return jsonify({'error': 'Upload your profile photo first. Your timecard unlocks once your photo is '
                                 'on your profile.'}), 409
    note = (body.get('note') or '').strip()
    if len(note) > MAX_NOTE:
        return jsonify({'error': f'Keep the note under {MAX_NOTE} characters.'}), 400
    dates, today = week_dates(employee._start_date, week), _local_today()
    if dates and dates[0] > today:
        return jsonify({'error': f'Week {week} starts {_local_date_of(dates[0])}. Log hours once it has started.'}), 400
    try:
        entries, minutes = parse_entries(body.get('entries'), dates, today)
    except TimecardError as problem:
        return jsonify({'error': str(problem)}), 400

    card = Timecard.open_for(employee.id, week)
    if card is not None and card._status == Timecard.PENDING:
        return jsonify({'error': f'Week {week} is waiting for approval. Withdraw it to make changes.'}), 409
    certified = InternHours.query.filter_by(_intern_id=employee.id, _week=week).first()
    if action == 'submit':
        if minutes == 0:
            return jsonify({'error': 'Add at least one shift before submitting.'}), 400
        if certified is not None and certified._centihours == minutes_to_centihours(minutes):
            return jsonify({'error': f'Week {week} is already approved at {format_hours(certified._centihours)} '
                                     'hours. Change a shift to submit a correction.'}), 409
    if minutes == 0 and not note:
        if card is not None:            # an empty draft is just removed
            db.session.delete(card)
            db.session.commit()
            return jsonify({'message': f'Week {week} draft cleared.', 'status': 'new'}), 200
        return jsonify({'message': 'Nothing to save yet: add a shift first.', 'status': 'new'}), 200

    if card is None:
        card = Timecard(_intern_id=employee.id, _week=week, _status=Timecard.DRAFT)
        db.session.add(card)
    card.set_entries(entries, minutes)
    card._note = note or None
    card._updated_at = utcnow()
    if action == 'save':
        card._status = Timecard.DRAFT
        db.session.commit()
        return jsonify({'message': f'Week {week} saved: {card.hours} hours. Submit it when the week is done.',
                        'status': card._status, 'hours': card.hours}), 200

    card._status = Timecard.PENDING
    card._submitted_at = utcnow()
    db.session.commit()
    _notify_timecard_submitted(employee, card, correction=certified is not None)
    AuditLog.record(current_user.uuid if getattr(current_user, "is_authenticated", False) else None,
                    "timecard_submitted", True, target_type="intern", target_id=employee.id, week=week,
                    hours=card.hours)
    what = 'Correction for week' if certified is not None else 'Week'
    return jsonify({'message': f'{what} {week} submitted: {card.hours} hours. You\'ll get an email once '
                               'it\'s reviewed.', 'status': card._status, 'hours': card.hours}), 200


@app.route('/me/timecard/withdraw', methods=['POST'])
@limiter.limit("60 per minute")
def employee_withdraw_timecard():
    """Take a submitted timecard back to edit it (it goes back to being a draft)."""
    from model.base import utcnow
    person, error = _portal_post_guard()
    if error:
        return error
    _account, employee, _is_admin = person
    try:
        week = int((request.get_json(silent=True) or {}).get('week'))
    except (TypeError, ValueError):
        week = 0
    card = Timecard.open_for(employee.id, week) if 1 <= week <= MAX_WEEK else None
    if card is None or card._status != Timecard.PENDING:
        return jsonify({'error': 'There\'s no submitted timecard to withdraw for that week.'}), 409
    card._status = Timecard.DRAFT
    card._submitted_at = None
    card._updated_at = utcnow()
    db.session.commit()
    return jsonify({'message': f'Week {week} withdrawn. It\'s a draft again: change it and submit it again.',
                    'status': card._status}), 200


def _photo_file(employee):
    path = os.path.realpath(os.path.join(app.instance_path, employee._photo_path or ""))
    root = os.path.realpath(os.path.join(app.instance_path, "interns"))
    return path if employee._photo_path and path.startswith(root + os.sep) and os.path.isfile(path) else None


def _has_photo(employee):
    """Whether they've uploaded a profile photo (required before they can fill out a timecard)."""
    return _photo_file(employee) is not None


def _send_photo(employee):
    from flask import send_file
    path = _photo_file(employee)
    if path is None:
        abort(404)
    response = send_file(path, mimetype="image/jpeg", max_age=0)
    response.headers["Cache-Control"] = "private, max-age=300"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _square_photo(data):
    """A 320×320 JPEG made from an uploaded photo, or raise ValueError saying what's wrong.
    Re-encoding keeps only the pixels (no metadata, nothing else from the upload)."""
    from io import BytesIO
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        image = Image.open(BytesIO(data))
        if image.format not in ("JPEG", "PNG", "WEBP", "GIF"):
            raise ValueError("Use a JPG, PNG or WebP photo.")
        if image.width * image.height > 40_000_000:
            raise ValueError("That photo is too large. Use one under 40 megapixels.")
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA", "P"):
            image = image.convert("RGBA")
            backdrop = Image.new("RGB", image.size, (255, 255, 255))
            backdrop.paste(image, mask=image.split()[-1])
            image = backdrop
        image = ImageOps.fit(image.convert("RGB"), (PHOTO_SIZE, PHOTO_SIZE), Image.LANCZOS)
        out = BytesIO()
        image.save(out, "JPEG", quality=88, optimize=True)
        return out.getvalue()
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError):
        raise ValueError("That file isn't a photo we can read. Use a JPG, PNG or WebP.")


@app.route('/me/photo')
def employee_photo():
    """The signed-in person's profile photo."""
    account, employee, is_admin = _portal_person()
    if employee is None:
        abort(404)
    return _send_photo(employee)


@app.route('/me/photo', methods=['POST'])
@limiter.limit("20 per hour")
def employee_upload_photo():
    """Upload a profile photo (cropped to a square)."""
    from model.base import utcnow
    person, error = _portal_post_guard()
    if error:
        return error
    _account, employee, _is_admin = person
    upload = request.files.get('photo')
    if upload is None or not upload.filename:
        return jsonify({'error': 'Choose a photo.'}), 400
    data = upload.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        return jsonify({'error': 'That photo is over 8 MB.'}), 400
    try:
        jpeg = _square_photo(data)
    except ValueError as problem:
        return jsonify({'error': str(problem)}), 400
    path = _private_write(os.path.join(app.instance_path, "interns", employee.id), "photo.jpg", jpeg)
    employee._photo_path = os.path.relpath(path, app.instance_path)
    employee._photo_updated_at = utcnow()
    db.session.commit()
    return jsonify({'message': 'Photo updated.'}), 200


@app.route('/me/photo/remove', methods=['POST'])
def employee_remove_photo():
    person, error = _portal_post_guard()
    if error:
        return error
    _account, employee, _is_admin = person
    path = _photo_file(employee)
    if path:
        os.remove(path)
    employee._photo_path = None
    employee._photo_updated_at = None
    db.session.commit()
    return jsonify({'message': 'Photo removed.'}), 200


@app.route('/me/letter')
def employee_letter():
    """The signed-in person's own signed onboarding letter."""
    _account, employee, _is_admin = _portal_person()
    if employee is None:
        return _portal_signed_out()
    return _send_private_pdf(employee._letter_path, employee._letter_filename or "onboarding-letter.pdf")


@app.route('/me/certificates/<certificate_id>')
def employee_certificate(certificate_id):
    """A certification letter issued to the signed-in person (the exact PDF that was emailed)."""
    _account, employee, _is_admin = _portal_person()
    if employee is None:
        return _portal_signed_out()
    certificate = db.session.get(InternCertificate, certificate_id)
    if certificate is None or certificate._intern_id != employee.id:
        abort(404)
    return _send_private_pdf(certificate._file_path, _certificate_filename(employee))


@app.route('/employees/<intern_id>/view-as', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_view_as(intern_id):
    """Open an employee's company profile as them (their timecard, ID card, photo), from the admin's own
    sign-in. Their login, password and sessions don't change; it's recorded and ends after VIEW_AS_HOURS."""
    import time
    from flask import session
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    if intern.is_admin_row:
        return jsonify({'error': "Admins' profiles can't be opened this way."}), 409
    session[VIEW_AS_KEY] = {"i": intern.id, "by": current_user.uuid, "t": int(time.time())}
    AuditLog.record(current_user.uuid, "employee_view_as", True, target_type="intern", target_id=intern.id)
    return redirect('/me')


@app.route('/me/view-as/stop', methods=['POST'])
def employee_view_as_stop():
    """Close the employee's profile and go back to the Employees page."""
    from flask import session
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    data = session.pop(VIEW_AS_KEY, None)
    if isinstance(data, dict) and getattr(current_user, "is_authenticated", False):
        AuditLog.record(current_user.uuid, "employee_view_as_end", True, target_type="intern", target_id=data.get("i"))
    return redirect('/employees' if getattr(current_user, "is_authenticated", False) else '/sso/console')


@app.route('/me/logout', methods=['POST'])
def employee_logout():
    """Sign out of the company profile and the portal on this browser (admins: the console too)."""
    from flask import session
    from api.sso_portal import end_employee_session, forget
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    session.pop(VIEW_AS_KEY, None)
    end_employee_session()
    if getattr(current_user, "is_authenticated", False):
        logout_user()
    return forget(redirect('/sso/console'))


@app.route('/companies/<company_id>/<decision>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def companies_decide(company_id, decision):
    """Verify, reject, suspend or reactivate a portal."""
    if decision not in ("verify", "reject", "suspend", "reactivate"):
        return jsonify({'error': 'Unknown action.'}), 404
    # Only from the console page itself: a JSON body can't be sent cross-site
    # without a CORS preflight, which this route doesn't grant.
    if not request.is_json:
        return jsonify({'error': 'Expected JSON.'}), 400
    company = Company.query.get(company_id)
    if not company or (not company._created_by and not company._join_code):
        return jsonify({'error': 'No such company portal.'}), 404
    note = ((request.get_json(silent=True) or {}).get('note') or '').strip()
    problem = review_portal(company, decision, current_user.uuid, note)
    if problem:
        return jsonify({'error': problem}), 409
    audit(f"company_portal_{decision}", company_id=company.id)
    messages = {
        "verify": f"{company._name} verified — join code {format_join_code(company._join_code)}",
        "reject": f"{company._name} rejected",
        "suspend": f"{company._name} suspended",
        "reactivate": f"{company._name} reactivated",
    }
    return jsonify({'message': messages[decision]}), 200


@app.route('/uploads/<path:filename>')
def uploaded_file(filename):
    return send_from_directory(current_app.config['UPLOAD_FOLDER'], filename)


@app.route('/users/delete/<int:user_id>', methods=['DELETE'])
@login_required
@admin_required
@ip_allowlist()
def delete_user(user_id):
    """Delete an account and everything it owns."""
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404
    if user.id == current_user.id:
        return jsonify({'error': "You can't delete your own account."}), 400

    user_uuid = user.uuid
    # Remove owned rows first so nothing is orphaned behind the account.
    for model in (Trip, Expense, Chat, Notification, Itinerary, TravelAlert,
                  CalendarSuggestion, Document, LoyaltyProgram, ClientCompany,
                  TravelPreference, ActiveSession, MfaCredential, UserRole,
                  UserIdentity, PlaidItem, PlaidTransaction, SsoAccount):
        try:
            model.query.filter_by(_user_id=user_uuid).delete()
        except Exception:  # noqa: BLE001
            db.session.rollback()
    db.session.commit()

    user.delete()
    audit("user_deleted", target_user_id=user_id)
    AuditLog.record(current_user.uuid, "user_deleted", True, target_id=user_uuid)
    return jsonify({'message': 'User deleted successfully'}), 200


def _same_origin():
    """Console actions must come from the console itself, not another site."""
    origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
    return not origin or origin.startswith(request.host_url.rstrip("/"))


@app.route('/users/sso/<int:user_id>', methods=['POST', 'DELETE'])
@login_required
@admin_required
@ip_allowlist()
def sso_link(user_id):
    """
    Remove an account's portal login (DELETE). Linking a Flyby Google account
    (POST) moved to the Employees page, next to each employee; it's refused here.
    """
    from api.sso_portal import unlink_account
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    if request.method == 'POST':
        return jsonify({'error': LINK_ON_EMPLOYEES}), 410
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404
    if request.method == 'DELETE':
        account = SsoAccount.for_user(user.uuid)
        if not account:
            return jsonify({'error': 'No portal login to remove.'}), 404
        email = account._google_email
        unlink_account(account)
        AuditLog.record(current_user.uuid, "sso_portal_unlinked", True, target_id=user.uuid, google_email=email)
        return jsonify({'message': f'{email} unlinked. Its portal login no longer works.'}), 200


LINK_ON_EMPLOYEES = ("Flyby Google accounts are linked on the Employees page now, next to each employee: add "
                     "them there, send their portal setup link, then link their Google account.")


@app.route('/users/sso/new', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def sso_new_teammate():
    """Adding a teammate here was replaced by the Employees page (add them, send their portal
    setup link, then link their Flyby Google account). Refused."""
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    return jsonify({'error': LINK_ON_EMPLOYEES}), 410


@app.route('/users/sso/<int:user_id>/invite', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def sso_resend_setup(user_id):
    """Email a new setup link to a portal login that isn't set up yet. Earlier links stop working."""
    from api.sso_portal import renew_setup
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    user = User.query.get(user_id)
    account = SsoAccount.for_user(user.uuid) if user else None
    if not account:
        return jsonify({'error': 'This account has no portal login.'}), 404
    if not account._setup_pending:
        return jsonify({'error': 'They already set up their portal login. Use New password instead.'}), 409
    renew_setup(account)
    AuditLog.record(current_user.uuid, "sso_portal_setup_resent", True, target_id=user.uuid)
    return jsonify(_send_portal_setup(user, account)), 200


def _send_portal_setup(user, account, send_to=None):
    """Email the setup link; what the console shows either way. The link is only returned if the email failed."""
    from api import notify
    from api.sso_portal import SETUP_HOURS, setup_link
    link = setup_link(account)
    to = send_to or user.email
    sent, problem = notify.portal_setup(user, account._google_email, link,
                                        inviter_name=current_user.name, hours=SETUP_HOURS, to=to)
    result = {'googleEmail': account._google_email, 'sentTo': to, 'hours': SETUP_HOURS, 'emailed': sent}
    if sent:
        result['message'] = f'Setup email sent to {to}'
    else:
        result.update(message="The setup email couldn't be sent", problem=problem, setupLink=link)
    return result


@app.route('/users/sso/<int:user_id>/password', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def sso_new_password(user_id):
    """Generate a new portal password (the old one stops working). Returned once."""
    from api.sso_portal import reset_password as reset_portal_password
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    user = User.query.get(user_id)
    account = SsoAccount.for_user(user.uuid) if user else None
    if not account:
        return jsonify({'error': 'This account has no portal login.'}), 404
    password = reset_portal_password(account)
    AuditLog.record(current_user.uuid, "sso_portal_password_reset", True, target_id=user.uuid)
    return jsonify({'message': 'New password generated', 'googleEmail': account._google_email,
                    'portalId': account._portal_id, 'password': password}), 200


@app.route('/users/reset_password/<int:user_id>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def reset_password(user_id):
    """Reset an account's password back to the configured default."""
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404

    user.set_password(app.config['DEFAULT_PASSWORD'])
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        audit("password_reset_failed", target_user_id=user_id)
        return jsonify({'error': 'Password reset failed'}), 500

    audit("password_reset", target_user_id=user_id)
    AuditLog.record(current_user.uuid, "password_reset", True, target_id=user.uuid)
    return jsonify({'message': 'Password reset successfully'}), 200


@app.route('/users/set_role/<int:user_id>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def set_user_role(user_id):
    """
    Promote or demote an account between 'Admin' and 'User'.

    The change is mirrored onto the RBAC table immediately, so what the person
    can do in the app matches what the console says without a re-sync step.
    """
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404

    data = request.get_json(silent=True) or {}
    role = (data.get('role') or '').strip()
    if role not in ('Admin', 'User'):
        return jsonify({'error': 'Invalid role. Must be "Admin" or "User".'}), 400
    # Guard: don't let an admin remove their own admin (avoid self lock-out).
    if user.id == current_user.id and role != 'Admin':
        return jsonify({'error': "You can't remove your own admin role."}), 400

    try:
        user.role = role
        db.session.commit()
        UserRole.sync_from_user(user)
        audit("role_changed", target_user_id=user_id, new_role=role)
        AuditLog.record(current_user.uuid, "role_changed", True,
                        target_id=user.uuid, new_role=role)
        return jsonify({'message': f'Role updated to {role}', 'role': role}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Calendar OAuth callbacks
# ---------------------------------------------------------------------------
# Google and Microsoft redirect here after the traveler consents, because the
# redirect URI has to be a fixed, registered address — it can't point at a
# static frontend route. The one-time code is handed straight back to the app,
# which exchanges it for tokens using its own authenticated session. Nothing
# sensitive is exposed: the code is single-use, short-lived, and useless without
# the client secret, which never leaves this server.

def _oauth_redirect(provider):
    from urllib.parse import urlencode
    from api.app_address import calendar_return_base
    # Back to the app address the traveler started from (see api.app_address).
    app_url = calendar_return_base(request.args.get('state'))
    error = request.args.get('error')
    code = request.args.get('code')
    params = {f'{provider}_error': error} if error else {f'{provider}_code': code or ''}
    return redirect(f"{app_url}/settings?{urlencode(params)}")


# The same two addresses also finish "Sign in with Google / Microsoft". Reusing
# them means no new redirect URLs to register; the state value says which flow
# it is (sign-in states start with "login.").

@app.route('/auth/outlook/callback')
def outlook_callback():
    """Return from Microsoft's consent screen — calendar connect or sign-in."""
    if is_login_state(request.args.get('state')):
        return complete_login()
    return _oauth_redirect('outlook')


@app.route('/auth/google/callback')
def google_callback():
    """Return from Google's consent screen — calendar connect or sign-in."""
    if is_login_state(request.args.get('state')):
        return complete_login()
    return _oauth_redirect('google')


@app.route('/health')
def health():
    """Service health, including database reachability."""
    try:
        db.session.execute(db.text("SELECT 1"))
        database = "ok"
    except Exception as error:  # noqa: BLE001
        database = f"error: {error}"
    return jsonify({
        "status": "ok" if database == "ok" else "degraded",
        "service": "flyby-backend",
        "database": database,
    }), 200 if database == "ok" else 503


# Create an AppGroup for custom commands
custom_cli = AppGroup('custom', help='Custom commands')


@custom_cli.command('generate_data')
def generate_data():
    """Create every table and seed the development data."""
    initializers = [
        ("users", initUsers),
        ("companies", initCompanies),
        ("roles", initRoles),
        ("trips", initTrips),
        ("expenses", initExpenses),
        ("preferences", initPreferences),
        ("chats", initChats),
        ("notifications", initNotifications),
        ("security", initSecurity),
        ("mfa", initMFA),
    ]
    for name, initializer in initializers:
        try:
            initializer()
        except Exception as error:  # noqa: BLE001
            print(f"Error initializing {name}: {error}")


def backup_database(db_uri, backup_uri):
    """Backup the current database."""
    if backup_uri:
        db_path = db_uri.replace('sqlite:///', 'instance/')
        backup_path = backup_uri.replace('sqlite:///', 'instance/')
        shutil.copyfile(db_path, backup_path)
        print(f"Database backed up to {backup_path}")
    else:
        print("Backup not supported for production database.")


def extract_data():
    """Read every table into a plain dict, ready to serialize."""
    data = {}
    with app.app_context():
        data['users'] = [user.read() for user in User.query.all()]
        data['profiles'] = [row.read() for row in Profile.query.all()]
        data['companies'] = [row.read() for row in Company.query.all()]
        data['trips'] = [row.read() for row in Trip.query.all()]
        data['expenses'] = [row.read() for row in Expense.query.all()]
        data['preferences'] = [row.read() for row in TravelPreference.query.all()]
        data['loyalty_programs'] = [row.read() for row in LoyaltyProgram.query.all()]
        data['chats'] = [row.read() for row in Chat.query.all()]
        data['notifications'] = [row.read() for row in Notification.query.all()]
        data['user_roles'] = [row.read() for row in UserRole.query.all()]
    return data


def save_data_to_json(data, directory='backup'):
    """Write each table to its own JSON file."""
    if not os.path.exists(directory):
        os.makedirs(directory)
    for table, records in data.items():
        with open(os.path.join(directory, f'{table}.json'), 'w') as f:
            json.dump(records, f, indent=2)
    print(f"Data backed up to {directory} directory.")


def load_data_from_json(directory='backup'):
    """Read the backup files back into a dict."""
    data = {}
    tables = ['users', 'profiles', 'companies', 'trips', 'expenses',
              'preferences', 'loyalty_programs', 'chats', 'notifications',
              'user_roles']
    for table in tables:
        try:
            with open(os.path.join(directory, f'{table}.json'), 'r') as f:
                data[table] = json.load(f)
        except FileNotFoundError:
            print(f"Warning: {table}.json not found, skipping...")
    return data


def restore_data(data):
    """Restore users (and their profiles) from a backup payload."""
    with app.app_context():
        users = User.restore(data.get('users', []))
        print(f"Restored {len(users)} users.")


@custom_cli.command('backup_data')
def backup_data():
    data = extract_data()
    save_data_to_json(data)
    backup_database(app.config['SQLALCHEMY_DATABASE_URI'], app.config['SQLALCHEMY_BACKUP_URI'])


@custom_cli.command('restore_data')
def restore_data_command():
    data = load_data_from_json()
    restore_data(data)


@custom_cli.command('make_admins')
def make_admins():
    """Make every existing account a Flyby Admin (console and app). New sign-ups stay regular users."""
    from model.roles import UserRole
    with app.app_context():
        for user in User.query.all():
            before = user.role
            if before != "Admin":
                user.role = "Admin"
                db.session.commit()
            UserRole.sync_from_user(user)
            print(f"{user.email}: {before} -> Admin")


# Register the custom command group with the Flask application
app.cli.add_command(custom_cli)


# Startup: make sure every table exists and the seed accounts are present, so a
# fresh checkout can be signed into immediately. Best-effort and idempotent —
# it never blocks startup and never overwrites existing data.
with app.app_context():
    try:
        db.create_all()
    except Exception as e:
        print(f"Database table init: {e}")
    try:
        ensurePreferenceColumns()
    except Exception as e:
        print(f"Preference column init: {e}")
    try:
        ensureProfileColumns()
    except Exception as e:
        print(f"Profile column init: {e}")
    try:
        ensureCompanyColumns()
    except Exception as e:
        print(f"Company column init: {e}")
    try:
        ensureSsoColumns()
    except Exception as e:
        print(f"Sign-in portal column init: {e}")
    try:
        ensureInternColumns()
    except Exception as e:
        print(f"Employee column init: {e}")
    try:
        initUsers()
        initCompanies()
        initRoles()
        initSecurity()
        initMFA()
    except Exception as e:
        print(f"Seed data init: {e}")


# this runs the flask application on the development server
if __name__ == "__main__":
    import socket

    # On bind, Werkzeug's dev server calls socket.getfqdn(host), which does a
    # reverse-DNS lookup. On guest/captive/offline networks that lookup can hang
    # for many seconds (or effectively forever), making startup look frozen —
    # the server has already printed its banner but never finishes binding.
    # A dev server has no need for the fully-qualified name, so we short-circuit
    # it to skip the network round-trip entirely and start instantly anywhere.
    socket.getfqdn = lambda name="": name or "localhost"

    host = os.environ.get("FLASK_HOST") or "0.0.0.0"
    port = int(os.environ.get("FLASK_PORT") or 8659)
    print(f"\n  Flyby AI backend  ->  http://localhost:{port}\n")
    app.run(debug=True, host=host, port=port)
