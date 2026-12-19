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
from api.company_billing import billing_api, summary as billing_summary, year_totals as billing_year_totals
from model.billing import BillingCharge, BillingInvoice, ensureBillingColumns  # noqa: F401  (tables made by db.create_all)
from model.intern import (ADMIN_ROLE, DEFAULT_ROLE, MAX_WEEK, UNDATED_WEEKS, Intern, InternCertificate,
                          InternDocument, InternHours, ensureInternColumns, format_hours, new_flyby_id)
from model.timecard import Timecard
from model.people import (EVALUATION_AREAS, EVALUATION_KINDS, GOAL_STATUSES, HELP_TOPICS, NO_MENTOR, POLICY_AUDIENCES,
                          RATING_LABELS, TIME_OFF_KINDS, Announcement, AnnouncementRead, EmployeeDetails, Evaluation,
                          HelpRequest, LearningGoal, Policy, PolicyAck, TimeOff, accepted_versions, ensurePeopleColumns,
                          paragraphs, policies_due, text_blocks, unread_announcements)
from model.people import (FIRST_WEEK_DAYS, FIRST_WEEK_MAX, MENTOR_NOTE_MAX, REFLECTION_FIELDS, REFLECTION_MAX,
                          ClockPunch, FirstWeekPlan, MentorNote, PortalReminder, ReflectionReply, WeeklyReflection)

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
    """
    api.flybyai.net itself. Flyby admins signed in to the console: the console
    overview (live service status and system totals). Employees signed in to
    their company profile: straight to it. Everyone else: the FlybyPath front
    page, whose Sign in button opens the portal sign-in.
    """
    if getattr(current_user, "is_authenticated", False) and current_user.is_admin():
        return _console_overview()
    from api.sso_portal import employee_session
    _account, employee = employee_session()
    if employee is not None:
        return redirect('/me')
    # Signed in to the portal earlier today (its cookie only goes to /sso): Log in opens straight through.
    return _flybypath_page("flybypath/home.html", "home")


def _flybypath_page(template, active):
    """A public FlybyPath page (the front page and its New employees, Self-service and Help pages)."""
    from api import sso_portal
    from model.timecard import MAX_SHIFTS
    response = app.make_response(render_template(
        template, active=active, year=datetime.now().year, help_email=sso_portal._help_email(),
        supervisor_email=SUPERVISOR_EMAIL, min_password=sso_portal.MIN_PASSWORD, claim_days=sso_portal.CLAIM_DAYS,
        max_failures=sso_portal.MAX_FAILURES, lock_minutes=sso_portal.LOCK_MINUTES,
        remember_hours=sso_portal.REMEMBER_HOURS, max_shifts=MAX_SHIFTS))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/new-employees')
def flybypath_new_employees():
    return _flybypath_page("flybypath/new_employees.html", "new")


@app.route('/self-service')
def flybypath_self_service():
    return _flybypath_page("flybypath/self_service.html", "self")


@app.route('/help')
def flybypath_help():
    return _flybypath_page("flybypath/help.html", "help")


def _console_overview():
    """The console landing page: live service status and system totals (admins only)."""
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
        "fee_percent": app.config.get("FLYBY_FEE_PERCENT", 5.0),
        "this_year": billing_year_totals(),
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
SUPERVISOR_NAME = os.getenv("SUPERVISOR_NAME", "Ahaan Vaidyanathan")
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


def _store_employee_document(intern, title, filename, data, detail=None, added_by=None):
    """Keep a PDF in someone's Documents (instance/interns/<id>/documents/). Returns the record."""
    import uuid
    from werkzeug.utils import secure_filename
    if not data.startswith(b"%PDF"):
        raise ValueError("Documents must be PDFs")
    name = (secure_filename(filename or "") or "document.pdf")[:120]
    folder = os.path.join(app.instance_path, "interns", intern.id, "documents")
    path = _private_write(folder, f"{uuid.uuid4().hex}.pdf", data)
    document = InternDocument(_intern_id=intern.id, _title=title[:120], _detail=(detail or None),
                              _filename=name, _file_path=os.path.relpath(path, app.instance_path),
                              _added_by=added_by)
    db.session.add(document)
    db.session.commit()
    return document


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
                        "weekLabel": _week_label(intern, card._week), "approvedHours": weeks.get(card._week),
                        "reflection": bool(_reflection_pairs(intern.id, card._week))}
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
                           claim_days=CLAIM_DAYS, own_row_id=own.id if own else None, stats=_system_stats(),
                           counts=_console_counts())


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
    preferred = pronouns = None
    try:
        extra = EmployeeDetails.of(employee.id)
        preferred, pronouns = (extra._preferred_name, extra._pronouns) if extra else (None, None)
    except Exception as error:  # noqa: BLE001 — never let the new details keep a profile page from opening
        db.session.rollback()
        app.logger.warning("employee details unavailable: %s", error)
    return {"name": name, "firstName": name.split()[0] if name else "", "initials": initials, "role": employee.role,
            "flybyId": employee._flyby_id, "photo": photo, "hasOwnPhoto": has_photo,
            "isAdmin": is_admin, "portalId": account._portal_id if account else None,
            "preferredName": preferred, "pronouns": pronouns}


def _viewing_as(employee):
    """Whether this request is an admin acting on this employee's profile."""
    return employee is not None and request.environ.get(VIEW_AS_KEY) == employee.id


def _render_portal(template, account, employee, is_admin, **context):
    from api.sso_portal import domain as sso_domain
    viewing_as = {"viewer": current_user.name or current_user.uid} if _viewing_as(employee) else None
    nav = {"policiesDue": 0, "unread": 0}
    try:
        nav = {"policiesDue": len(policies_due(employee)), "unread": len(unread_announcements(employee.id))}
    except Exception as error:  # noqa: BLE001 — the tab counts are a nicety; the page opens without them
        db.session.rollback()
        app.logger.warning("profile tab counts unavailable: %s", error)
    page = render_template(template, person=_person_view(account, employee, is_admin), sso_domain=sso_domain(),
                           viewing_as=viewing_as, nav=nav, **context)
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
    documents = [{"title": document._title, "detail": document._detail or "PDF",
                  "url": url_for('employee_document', document_id=document.id)}
                 for document in InternDocument.query.filter_by(_intern_id=employee.id)
                 .order_by(InternDocument._added_at.desc()).all()]
    details = {
        "email": employee._email, "googleEmail": account._google_email if account else None,
        "processedOn": _local_date(employee._email_sent_at) if employee.processed else None,
        "startedOn": _local_date_of(employee._start_date), "addedOn": _local_date(employee._created_at),
        "hasLetter": bool(employee._letter_path), "isAdminRow": employee.is_admin_row,
        "lastLogin": _local_date(account._last_login_at) if account and account._last_login_at else None,
        "currentWeek": week_for(employee._start_date, _local_today(), MAX_WEEK),
    }
    return _render_portal("portal/profile.html", account, employee, is_admin, active="profile", details=details,
                          hours=_hours_summary(employee), certificates=certificates, documents=documents,
                          supervisor=_supervisor_for(account, employee), supervisor_email=SUPERVISOR_EMAIL,
                          admin_onboarding=ADMIN_ONBOARDING_LABEL, extras=_profile_extras(account, employee),
                          first_week=_first_week_view(employee))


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
        "timeOff": _time_off_marks(employee, dates),
    }
    locked = card["status"] == "pending" or bool(card["startsOn"]) or card["needsPhoto"]
    return _render_portal("portal/timecard.html", account, employee, is_admin, active="timecard", card=card,
                          weeks=list(states.values()), current_week=current, last_week=len(states), max_note=MAX_NOTE,
                          max_shifts=MAX_SHIFTS, start_date=_local_date_of(employee._start_date),
                          total=_hours_summary(employee)["total"], reflection=_reflection_for_page(employee, week),
                          reflection_fields=REFLECTION_FIELDS, reflection_max=REFLECTION_MAX,
                          clock=_clock_view(employee, week, current, locked))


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
                                          week_label=_week_label(employee, card._week),
                                          reflection=_reflection_pairs(employee.id, card._week))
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


@app.route('/me/documents/<document_id>')
def employee_document(document_id):
    """A PDF kept in the signed-in person's Documents (for example a copy of an offer email)."""
    _account, employee, _is_admin = _portal_person()
    if employee is None:
        return _portal_signed_out()
    document = db.session.get(InternDocument, document_id)
    if document is None or document._intern_id != employee.id:
        abort(404)
    return _send_private_pdf(document._file_path, document._filename)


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
    return forget(redirect('/'))


# ---------------------------------------------------------------------------
# Company profile, UCPath-style (model/people.py)
#
# Contact and emergency details, an onboarding checklist, time off, hours
# history with a printable statement, learning goals and evaluations, a
# mentor, questions for an admin, announcements and a policy library.
# Everything lives in NEW tables: nothing here changes an employee row, a
# portal login, a timecard or approved hours. Employees use these from
# /me/...; admins manage them from the console (/employees/...).
# ---------------------------------------------------------------------------

MENTOR_EMAIL = os.getenv("MENTOR_EMAIL", "julia@flybyai.net")   # employees' mentor unless an admin picks someone else
TIME_OFF_MAX_DAYS = 60          # the longest single request
TIME_OFF_PAST_DAYS = 60         # how far back a day off can still be logged
PROFILE_ACTION_LIMIT = "30 per minute; 300 per day"


class _Invalid(ValueError):
    """A value that can't be saved. The message is shown as is."""


def _json_body():
    return request.get_json(silent=True) if request.is_json else None


def _field(body, key, limit, label, required=False, multiline=False):
    """A text field from a JSON body, trimmed (and on one line unless multiline). Raises _Invalid."""
    raw = body.get(key)
    value = "" if raw is None else str(raw)
    value = value.replace("\r\n", "\n").strip()
    if not multiline:
        value = " ".join(value.split())
    if required and not value:
        raise _Invalid(f"Enter {label}.")
    if len(value) > limit:
        raise _Invalid(f"Keep {label} under {limit} characters.")
    return value or None


def _day_field(body, key, label):
    from datetime import date as _date
    text = str(body.get(key) or "").strip()
    if not text:
        raise _Invalid(f"Choose {label}.")
    try:
        value = _date.fromisoformat(text)
    except ValueError:
        raise _Invalid(f"Choose {label} as a date.") from None
    if not 2020 <= value.year <= 2100:
        raise _Invalid(f"Choose a real date for {label}.")
    return value


def _range_text(first, last):
    """'Mon, Mar 1, 2027', 'Mar 1 – Mar 5, 2027' or 'Dec 30, 2026 – Jan 2, 2027'."""
    if first == last:
        return f"{first:%a}, {first:%b} {first.day}, {first.year}"
    if first.year == last.year:
        return f"{first:%b} {first.day} – {last:%b} {last.day}, {last.year}"
    return f"{first:%b} {first.day}, {first.year} – {last:%b} {last.day}, {last.year}"


def _days_text(days):
    return f"{days} day" if days == 1 else f"{days} days"


def _portal_page():
    """((account, employee, is_admin), None) for a company-profile page, or (None, the response to send)."""
    account, employee, is_admin = _portal_person()
    if account is None and employee is None and not is_admin:
        return None, _portal_signed_out()
    if employee is None:
        return None, _no_profile_page()
    return (account, employee, is_admin), None


def _profile_post():
    """A company-profile action: ((account, employee, is_admin), JSON body, None), or (None, None, error response)."""
    person, error = _portal_post_guard()
    if error:
        return None, None, error
    body = _json_body()
    if body is None:
        return None, None, (jsonify({'error': 'Request refused.'}), 403)
    return person, body, None


def _console_post():
    """The JSON body of a console action: (body, None), or (None, error response) if cross-site or not JSON."""
    if not _same_origin():
        return None, (jsonify({'error': 'Request refused.'}), 403)
    body = _json_body()
    if body is None:
        return None, (jsonify({'error': 'Request refused.'}), 403)
    return body, None


def _actor_name():
    """The signed-in admin's name as employees know it (their Employees-page row, if they have one)."""
    own = _own_employee_row()
    return (own._name if own else None) or current_user.name or current_user.uid


def _send_people_email(to, built, kind, reply_to=INTERN_REPLY_TO):
    """Send one of the company-profile emails now. Returns (ok, problem or None)."""
    from api import mailer
    subject, text, html = built
    ok, problem = mailer.send_now(to, subject, text, html, kind=kind, reply_to=reply_to)
    return ok, (None if ok else (problem or "The email couldn't be sent.")[:255])


def _site(path):
    from api.sso_portal import _base_url
    return f"{_base_url()}{path}"


# --- mentor ------------------------------------------------------------------------

def _row_addresses(row):
    account = row.portal_account()
    return {address.strip().lower() for address in (row._email, account._google_email if account else None) if address}


def _admin_rows():
    return [row for row in Intern.query.order_by(Intern._name).all() if row.is_admin_row]


def _mentor_for(employee, details=None):
    """Who mentors this person: the admin chosen on their record; otherwise, for employees (not admins),
    the admin whose address is MENTOR_EMAIL."""
    choice = details._mentor_id if details else None
    if choice == NO_MENTOR:
        return None
    if choice:
        row = db.session.get(Intern, choice)
        return row if row is not None and row.id != employee.id and row.is_admin_row else None
    if employee.is_admin_row or not MENTOR_EMAIL.strip():
        return None
    wanted = MENTOR_EMAIL.strip().lower()
    return next((row for row in _admin_rows() if row.id != employee.id and wanted in _row_addresses(row)), None)


def _mentor_view(row):
    if row is None:
        return None
    account = row.portal_account()
    return {"name": row._name, "email": account._google_email if account and account._google_email else row._email}


# --- views ---------------------------------------------------------------------------

def _announcement_view(item, unread=False):
    return {"id": item.id, "title": item._title, "paragraphs": paragraphs(item._body), "author": item._author_name,
            "postedOn": _local_date(item._created_at), "unread": unread}


def _time_off_view(item, employee=None):
    today = _local_today()
    view = {"id": item.id, "range": _range_text(item._first_day, item._last_day), "days": item.days,
            "daysText": _days_text(item.days), "kind": item._kind, "note": item._note, "status": item._status,
            "requestedOn": _local_date(item._created_at),
            "decidedOn": _local_date(item._decided_at) if item._decided_at else None,
            "decidedBy": item._decided_by_name, "decisionNote": item._decision_note, "notifyError": item._notify_error,
            "cancellable": item._status == TimeOff.PENDING or (item._status == TimeOff.APPROVED
                                                               and item._last_day >= today)}
    if employee is not None:
        view.update({"employee": employee._name, "employeeId": employee.id, "email": employee._email})
    return view


def _question_view(item, employee=None):
    view = {"id": item.id, "topic": item._topic, "subject": item._subject, "paragraphs": paragraphs(item._message),
            "status": item._status, "askedOn": _local_date(item._created_at), "notifyError": item._notify_error,
            "answer": paragraphs(item._answer), "answerText": item._answer or "", "answeredBy": item._answered_by_name,
            "answeredOn": _local_date(item._answered_at) if item._answered_at else None,
            "answerEmailError": item._answer_email_error}
    if employee is not None:
        view.update({"employee": employee._name, "employeeId": employee.id, "email": employee._email})
    return view


def _evaluation_view(item, employee):
    ratings = item.ratings
    return {
        "id": item.id, "kind": item._kind, "label": item.kind_label, "period": item._period or "",
        "ratings": [{"key": key, "area": area, "value": ratings.get(key), "text": RATING_LABELS.get(ratings.get(key))}
                    for key, area in EVALUATION_AREAS],
        "rated": bool(ratings), "strengths": paragraphs(item._strengths), "growth": paragraphs(item._growth),
        "comments": paragraphs(item._comments),
        "raw": {"strengths": item._strengths or "", "growth": item._growth or "", "comments": item._comments or ""},
        "evaluator": item._evaluator_name, "writtenOn": _local_date(item._created_at),
        "updatedOn": _local_date(item._updated_at), "sharedOn": _local_date(item._shared_at) if item._shared_at else None,
        "employee": employee._name, "role": employee.role, "flybyId": employee._flyby_id, "emailError": item._email_error,
    }


def _goal_views(employee):
    return [goal.read() for goal in LearningGoal.query.filter_by(_intern_id=employee.id)
            .order_by(LearningGoal._created_at).all()]


def _shared_evaluations(employee):
    return (Evaluation.query.filter(Evaluation._intern_id == employee.id, Evaluation._shared_at.isnot(None))
            .order_by(Evaluation._shared_at.desc()).all())


def _onboarding_steps(account, employee, details, due):
    """The checklist on the profile, each step ticked from what's actually on file."""
    steps = [
        {"label": "Set up your portal login", "done": bool(account and not account._setup_pending)},
        {"label": "Upload your profile photo", "done": _has_photo(employee), "photo": True},
        {"label": "Add your phone number and mailing address", "done": bool(details and details.has_contact),
         "href": "/me/details"},
        {"label": "Add an emergency contact", "done": bool(details and details.has_emergency), "href": "/me/details"},
        {"label": "Flyby Google account linked", "done": bool(account and account._google_email),
         "hint": "Your admin links it once it's made. You'll get an email."},
    ]
    if Policy.active_for(employee):
        steps.append({"label": "Read and accept company policies", "done": not due, "href": "/me/policies"})
    return steps


def _profile_extras(account, employee):
    """The new cards on the profile page, or None if they can't be read: the profile still opens as before."""
    try:
        details = EmployeeDetails.of(employee.id)
        due = policies_due(employee)
        unread = {item.id for item in unread_announcements(employee.id)}
        latest = Announcement.query.order_by(Announcement._created_at.desc()).limit(3).all()
        steps = _onboarding_steps(account, employee, details, due)
        upcoming = (TimeOff.query.filter(TimeOff._intern_id == employee.id, TimeOff._last_day >= _local_today(),
                                         TimeOff._status.in_((TimeOff.PENDING, TimeOff.APPROVED)))
                    .order_by(TimeOff._first_day).limit(3).all())
        return {
            "contact": details.read() if details else None,
            "mentor": _mentor_view(_mentor_for(employee, details)),
            "steps": steps, "stepsDone": sum(1 for step in steps if step["done"]),
            "announcements": [_announcement_view(item, item.id in unread) for item in latest],
            "unreadCount": len(unread), "policiesDue": len(due),
            "evaluations": [{"id": item.id, "label": item.kind_label, "period": item._period,
                             "sharedOn": _local_date(item._shared_at)} for item in _shared_evaluations(employee)],
            "timeOff": [_time_off_view(item) for item in upcoming],
        }
    except Exception as error:  # noqa: BLE001
        db.session.rollback()
        app.logger.warning("profile extras unavailable: %s", error)
        return None


def _time_off_marks(employee, dates):
    """For each day of a timecard week: 'Time off', 'Time off requested' or None."""
    if not dates:
        return [None] * 7
    try:
        items = TimeOff.query.filter(TimeOff._intern_id == employee.id,
                                     TimeOff._status.in_((TimeOff.PENDING, TimeOff.APPROVED)),
                                     TimeOff._first_day <= dates[-1], TimeOff._last_day >= dates[0]).all()
    except Exception as error:  # noqa: BLE001 — the timecard works without the marks
        db.session.rollback()
        app.logger.warning("time off marks unavailable: %s", error)
        return [None] * len(dates)
    marks = []
    for day in dates:
        hits = [item for item in items if item.covers(day)]
        if any(item._status == TimeOff.APPROVED for item in hits):
            marks.append("Time off")
        else:
            marks.append("Time off requested" if hits else None)
    return marks


# --- contact and emergency details -------------------------------------------------------

DETAIL_FIELDS = (("preferredName", "_preferred_name", 80, "your preferred name"),
                 ("pronouns", "_pronouns", 40, "your pronouns"),
                 ("phone", "_phone", 40, "your phone number"),
                 ("address", "_address", 300, "your mailing address"),
                 ("emergencyName", "_emergency_name", 120, "your emergency contact's name"),
                 ("emergencyRelationship", "_emergency_relationship", 60, "their relationship to you"),
                 ("emergencyPhone", "_emergency_phone", 40, "your emergency contact's phone number"),
                 ("emergencyEmail", "_emergency_email", 255, "your emergency contact's email"))


def _phone_ok(value):
    import re as _re
    return value is None or bool(_re.fullmatch(r"[0-9+().\- xXext#]{7,40}", value)
                                 and 7 <= sum(ch.isdigit() for ch in value) <= 20)


@app.route('/me/details')
def employee_details_page():
    """Edit contact information and the emergency contact."""
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    details = EmployeeDetails.of(employee.id)
    return _render_portal("portal/details.html", account, employee, is_admin, active="profile",
                          contact=(details or EmployeeDetails()).read())


@app.route('/me/details', methods=['POST'])
@limiter.limit(PROFILE_ACTION_LIMIT)
def employee_save_details():
    import re as _re
    from model.base import utcnow
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    try:
        values = {attr: _field(body, key, limit, label, multiline=(key == "address"))
                  for key, attr, limit, label in DETAIL_FIELDS}
        if not _phone_ok(values["_phone"]):
            raise _Invalid("Enter your phone number with its area code, like (555) 123-4567.")
        if not _phone_ok(values["_emergency_phone"]):
            raise _Invalid("Enter your emergency contact's phone number with its area code.")
        email = values["_emergency_email"]
        if email and not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise _Invalid("Enter a valid email for your emergency contact, or leave it blank.")
        if not values["_emergency_name"] and any(values[attr] for attr in
                                                 ("_emergency_relationship", "_emergency_phone", "_emergency_email")):
            raise _Invalid("Enter your emergency contact's name.")
        if values["_emergency_name"] and not values["_emergency_phone"]:
            raise _Invalid("Enter a phone number for your emergency contact.")
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    row = EmployeeDetails.get_or_new(employee.id)
    for attr, value in values.items():
        setattr(row, attr, value)
    row._updated_at = utcnow()
    db.session.commit()
    return jsonify({'message': 'Your details are saved.'}), 200


# --- time off ----------------------------------------------------------------------

@app.route('/me/time-off')
def employee_time_off():
    """Ask for days off and see every request and its answer."""
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    items = TimeOff.query.filter_by(_intern_id=employee.id).order_by(TimeOff._first_day.desc()).all()
    year = _local_today().year
    return _render_portal("portal/time_off.html", account, employee, is_admin, active="timeoff",
                          requests=[_time_off_view(item) for item in items], kinds=TIME_OFF_KINDS,
                          today=_local_today().isoformat(), max_days=TIME_OFF_MAX_DAYS,
                          approved_days=sum(item.days for item in items
                                            if item._status == TimeOff.APPROVED and item._first_day.year == year),
                          pending_count=sum(1 for item in items if item._status == TimeOff.PENDING), year=year)


@app.route('/me/time-off', methods=['POST'])
@limiter.limit("20 per hour; 60 per day")
def employee_request_time_off():
    from datetime import timedelta
    from api.email_templates import time_off_requested
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    try:
        first = _day_field(body, "firstDay", "the first day")
        last = _day_field(body, "lastDay", "the last day") if str(body.get("lastDay") or "").strip() else first
        kind = body.get("kind")
        if kind not in TIME_OFF_KINDS:
            raise _Invalid("Choose the type of time off.")
        note = _field(body, "note", 500, "the note", multiline=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    today = _local_today()
    if last < first:
        return jsonify({'error': "The last day can't be before the first day."}), 400
    if (last - first).days + 1 > TIME_OFF_MAX_DAYS:
        return jsonify({'error': f'Ask for at most {TIME_OFF_MAX_DAYS} days at a time.'}), 400
    if first < today - timedelta(days=TIME_OFF_PAST_DAYS):
        return jsonify({'error': f'Time off can be logged up to {TIME_OFF_PAST_DAYS} days back.'}), 400
    if last > today + timedelta(days=366):
        return jsonify({'error': 'Ask for time off within the next year.'}), 400
    clash = TimeOff.query.filter(TimeOff._intern_id == employee.id,
                                 TimeOff._status.in_((TimeOff.PENDING, TimeOff.APPROVED)),
                                 TimeOff._first_day <= last, TimeOff._last_day >= first).first()
    if clash is not None:
        return jsonify({'error': f'You already asked for time off on some of these days '
                                 f'({_range_text(clash._first_day, clash._last_day)}). Cancel that request to change it.'}), 409
    item = TimeOff(_intern_id=employee.id, _first_day=first, _last_day=last, _kind=kind, _note=note,
                   _status=TimeOff.PENDING)
    db.session.add(item)
    db.session.commit()
    ok, problem = _send_people_email(
        HOURS_APPROVER_EMAIL, time_off_requested(employee._name, _range_text(first, last), item.days, kind, note,
                                                 _site("/employees/requests")),
        "time_off_requested", reply_to=employee._email)
    item._notify_error = problem
    db.session.commit()
    return jsonify({'message': f'Time off requested: {_range_text(first, last)}. You\'ll get an email once '
                               'it\'s reviewed.', 'id': item.id}), 201


@app.route('/me/time-off/<request_id>/cancel', methods=['POST'])
@limiter.limit(PROFILE_ACTION_LIMIT)
def employee_cancel_time_off(request_id):
    person, _body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    item = db.session.get(TimeOff, request_id)
    if item is None or item._intern_id != employee.id:
        return jsonify({'error': 'No such request.'}), 404
    if not _time_off_view(item)["cancellable"]:
        return jsonify({'error': "That request can't be cancelled any more."}), 409
    item._status = TimeOff.CANCELLED
    db.session.commit()
    return jsonify({'message': f'Request for {_range_text(item._first_day, item._last_day)} cancelled.'}), 200


# --- hours history and statement --------------------------------------------------------

def _hours_weeks(employee):
    """Every week on their timecard, oldest first, with approved and waiting hours as numbers."""
    weeks = []
    for state in _week_states(employee).values():
        approved = float(state["certified"]) if state["certified"] else 0.0
        waiting = float(state["hours"]) if state["status"] == Timecard.PENDING and state["hours"] else 0.0
        weeks.append({**state, "approved": approved, "waiting": waiting})
    return weeks


def _hours_chart(weeks):
    """Bars for the last 52 weeks (approved hours, or hours waiting for approval), or None with no hours yet."""
    import math
    shown = weeks[-52:]
    top = max([week["approved"] or week["waiting"] for week in shown] or [0])
    if top <= 0:
        return None
    step = next((s for s in (1, 2, 5, 10, 20, 25, 50, 100) if top / s <= 5), 200)
    ceiling = step * math.ceil(top / step)
    width, height, left, right, top_pad, bottom = 720, 230, 40, 8, 12, 28
    plot_w, plot_h = width - left - right, height - top_pad - bottom
    slot = plot_w / len(shown)
    bar = max(3.0, min(30.0, slot * 0.62))
    every = 1 if len(shown) <= 20 else (2 if len(shown) <= 40 else 4)
    bars = []
    for index, week in enumerate(shown):
        value = week["approved"] or week["waiting"]
        kind = "approved" if week["approved"] else ("waiting" if week["waiting"] else None)
        h = plot_h * value / ceiling
        x = left + index * slot + (slot - bar) / 2
        bars.append({"x": round(x, 1), "y": round(top_pad + plot_h - h, 1), "w": round(bar, 1), "h": round(h, 1),
                     "cx": round(x + bar / 2, 1), "kind": kind, "week": week["week"], "range": week["range"],
                     "value": format_hours(round(value * 100)), "label": index % every == 0})
    ticks = [{"y": round(top_pad + plot_h - plot_h * value / ceiling, 1), "value": value}
             for value in range(0, ceiling + 1, step)]
    return {"width": width, "height": height, "left": left, "right": width - right, "base": top_pad + plot_h,
            "bars": bars, "ticks": ticks, "first": shown[0]["week"], "last": shown[-1]["week"],
            "trimmed": len(weeks) > len(shown)}


@app.route('/me/hours')
def employee_hours():
    """Week-by-week hours: a chart, every week's status, and the statement to print."""
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    weeks = _hours_weeks(employee)
    return _render_portal("portal/hours.html", account, employee, is_admin, active="hours", weeks=list(reversed(weeks)),
                          chart=_hours_chart(weeks), summary=_hours_summary(employee),
                          start_date=_local_date_of(employee._start_date))


@app.route('/me/hours/statement')
def employee_hours_statement():
    """A printable statement of every approved week (not a signed certification letter)."""
    from model.timecard import week_dates
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    rows = []
    for entry in employee.hours():
        dates = week_dates(employee._start_date, entry._week)
        rows.append({"week": entry._week, "hours": format_hours(entry._centihours),
                     "range": _range_text(dates[0], dates[-1]) if dates else "",
                     "approvedOn": _local_date(entry._certified_at)})
    return _render_portal("portal/hours_statement.html", account, employee, is_admin, active="hours", rows=rows,
                          total=format_hours(employee.total_centihours()), generated=_local_date_of(_local_today()),
                          start_date=_local_date_of(employee._start_date),
                          supervisor=_supervisor_for(account, employee))


# --- learning goals and evaluations ----------------------------------------------------

@app.route('/me/goals')
def employee_goals():
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    evaluations = [_evaluation_view(item, employee) for item in _shared_evaluations(employee)]
    try:
        notes = _mentor_note_views(employee.id, MentorNote.EMPLOYEE, employee.id)
    except Exception as error:  # noqa: BLE001 — the page opens without the 1:1 notes
        db.session.rollback()
        app.logger.warning("1:1 notes unavailable: %s", error)
        notes = None
    return _render_portal("portal/goals.html", account, employee, is_admin, active="goals",
                          goals=_goal_views(employee), evaluations=evaluations,
                          mentor=_mentor_view(_mentor_for(employee, EmployeeDetails.of(employee.id))),
                          supervisor=_supervisor_for(account, employee), notes=notes, note_max=MENTOR_NOTE_MAX,
                          today=_local_today().isoformat())


@app.route('/me/evaluations/<evaluation_id>')
def employee_evaluation(evaluation_id):
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    item = db.session.get(Evaluation, evaluation_id)
    if item is None or item._intern_id != employee.id or item._shared_at is None:
        abort(404)
    return _render_portal("portal/evaluation.html", account, employee, is_admin, active="goals",
                          evaluation=_evaluation_view(item, employee))


# --- policies ----------------------------------------------------------------------------

def _policy_views(employee):
    accepted = accepted_versions(employee.id)
    acked_at = {(ack._policy_id, ack._version): ack._acked_at
                for ack in PolicyAck.query.filter_by(_intern_id=employee.id).all()}
    views = []
    for policy in Policy.active_for(employee):
        current = accepted.get(policy.id, 0) >= policy._version
        letter = not current and policy.covered_by_letter(employee)
        views.append({"id": policy.id, "title": policy._title, "version": policy._version,
                      "accepted": current or letter, "letter": letter,
                      "acceptedOn": _local_date(acked_at[(policy.id, policy._version)]) if current else None,
                      "changed": not letter and 0 < accepted.get(policy.id, 0) < policy._version,
                      "updatedOn": _local_date(policy._updated_at)})
    return views


@app.route('/me/policies')
def employee_policies():
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    return _render_portal("portal/policies.html", account, employee, is_admin, active="policies",
                          policies=_policy_views(employee))


@app.route('/me/policies/<policy_id>')
def employee_policy(policy_id):
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    policy = db.session.get(Policy, policy_id)
    if policy is None or not policy._active or not policy.applies_to(employee):
        abort(404)
    view = next(item for item in _policy_views(employee) if item["id"] == policy.id)
    return _render_portal("portal/policy.html", account, employee, is_admin, active="policies",
                          policy={**view, "blocks": text_blocks(policy._body)})


@app.route('/me/policies/<policy_id>/accept', methods=['POST'])
@limiter.limit(PROFILE_ACTION_LIMIT)
def employee_accept_policy(policy_id):
    """Accept the current version of a policy. Only the person themselves: not an admin who opened their profile."""
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    if _viewing_as(employee):
        first = (employee._name.split() or ["they"])[0]
        return jsonify({'error': f'Only {first} can accept a policy, signed in as themselves.'}), 403
    policy = db.session.get(Policy, policy_id)
    if policy is None or not policy._active or not policy.applies_to(employee):
        return jsonify({'error': 'That policy isn\'t posted any more.'}), 404
    if policy.covered_by_letter(employee):
        return jsonify({'message': 'No need to accept this one: you signed your onboarding letter.'}), 200
    if str(body.get("version")) != str(policy._version):
        return jsonify({'error': 'This policy was updated while you had it open. Reload the page, read the new '
                                 'version and accept it again.'}), 409
    if body.get("agree") is not True:
        return jsonify({'error': 'Tick the box to confirm you read it.'}), 400
    if PolicyAck.query.filter_by(_policy_id=policy.id, _intern_id=employee.id, _version=policy._version).first():
        return jsonify({'message': 'You already accepted this policy.'}), 200
    db.session.add(PolicyAck(_policy_id=policy.id, _intern_id=employee.id, _version=policy._version,
                             _ip=(request.remote_addr or "")[:64] or None))
    db.session.commit()
    return jsonify({'message': f'Accepted: {policy._title}.'}), 200


# --- questions ----------------------------------------------------------------------------

@app.route('/me/help')
def employee_help():
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    items = HelpRequest.query.filter_by(_intern_id=employee.id).order_by(HelpRequest._created_at.desc()).all()
    return _render_portal("portal/help.html", account, employee, is_admin, active="help", topics=HELP_TOPICS,
                          questions=[_question_view(item) for item in items], supervisor_name=SUPERVISOR_NAME)


@app.route('/me/help', methods=['POST'])
@limiter.limit("10 per hour; 40 per day")
def employee_ask():
    from api.email_templates import question_received
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    try:
        topic = body.get("topic")
        if topic not in HELP_TOPICS:
            raise _Invalid("Choose what your question is about.")
        subject = _field(body, "subject", 120, "a subject", required=True)
        message = _field(body, "message", 3000, "your question", required=True, multiline=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    item = HelpRequest(_intern_id=employee.id, _topic=topic, _subject=subject, _message=message)
    db.session.add(item)
    db.session.commit()
    ok, problem = _send_people_email(
        SUPERVISOR_EMAIL, question_received(employee._name, employee._email, topic, subject, message,
                                            _site("/employees/requests")),
        "question_received", reply_to=employee._email)
    item._notify_error = problem
    db.session.commit()
    return jsonify({'message': 'Question sent. You\'ll get an email when it\'s answered, and the answer shows here.',
                    'id': item.id}), 201


# --- announcements --------------------------------------------------------------------------

@app.route('/me/announcements')
def employee_announcements():
    """Every announcement, newest first. Opening the page marks them read (not when an admin opened the profile)."""
    from model.base import utcnow
    person, response = _portal_page()
    if response:
        return response
    account, employee, is_admin = person
    unread = {item.id for item in unread_announcements(employee.id)}
    items = Announcement.query.order_by(Announcement._created_at.desc()).all()
    if unread and not _viewing_as(employee):
        for announcement_id in unread:
            db.session.add(AnnouncementRead(_announcement_id=announcement_id, _intern_id=employee.id, _read_at=utcnow()))
        try:
            db.session.commit()
        except Exception:  # noqa: BLE001 — opened twice at once: already marked
            db.session.rollback()
    return _render_portal("portal/announcements.html", account, employee, is_admin, active="profile",
                          announcements=[_announcement_view(item, item.id in unread) for item in items])


# --- console: one person's record ------------------------------------------------------------

def _console_counts():
    try:
        return {"timeOff": TimeOff.query.filter_by(_status=TimeOff.PENDING).count(),
                "questions": HelpRequest.query.filter_by(_status=HelpRequest.OPEN).count()}
    except Exception as error:  # noqa: BLE001 — the Employees page opens without the counts
        db.session.rollback()
        app.logger.warning("request counts unavailable: %s", error)
        return {"timeOff": 0, "questions": 0}


def _people_admin_page(template, **context):
    page = render_template(template, counts=_console_counts(), **context)
    response = app.make_response(page)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/employees/<intern_id>/manage')
@login_required
@admin_required
@ip_allowlist()
def employees_manage(intern_id):
    """One person's record: contact and emergency details, mentor, goals, evaluations, time off, questions
    and which policies they accepted."""
    intern = _intern_or_404(intern_id)
    if intern is None:
        abort(404)
    details = EmployeeDetails.of(intern.id)
    accepted = accepted_versions(intern.id)
    acked_at = {(ack._policy_id, ack._version): ack._acked_at
                for ack in PolicyAck.query.filter_by(_intern_id=intern.id).all()}
    policies = [{"title": policy._title, "version": policy._version,
                 "letter": accepted.get(policy.id, 0) < policy._version and policy.covered_by_letter(intern),
                 "accepted": accepted.get(policy.id, 0) >= policy._version,
                 "acceptedOn": (_local_date(acked_at[(policy.id, policy._version)])
                                if accepted.get(policy.id, 0) >= policy._version else None)}
                for policy in Policy.active_for(intern)]
    evaluations = (Evaluation.query.filter_by(_intern_id=intern.id).order_by(Evaluation._created_at.desc()).all())
    time_off = TimeOff.query.filter_by(_intern_id=intern.id).order_by(TimeOff._first_day.desc()).all()
    questions = HelpRequest.query.filter_by(_intern_id=intern.id).order_by(HelpRequest._created_at.desc()).all()
    default_mentor = None if intern.is_admin_row else _mentor_for(intern, None)
    return _people_admin_page(
        "employees/manage.html", e=intern.read(), started_on=_local_date_of(intern._start_date),
        contact=details.read() if details else None, mentor=_mentor_view(_mentor_for(intern, details)),
        mentor_choice=(details._mentor_id if details and details._mentor_id else ""),
        default_mentor=_mentor_view(default_mentor), no_mentor=NO_MENTOR,
        admins=[{"id": row.id, "name": row._name} for row in _admin_rows() if row.id != intern.id],
        goals=_goal_views(intern), goal_statuses=GOAL_STATUSES,
        evaluations=[_evaluation_view(item, intern) for item in evaluations],
        time_off=[_time_off_view(item, intern) for item in time_off],
        questions=[_question_view(item, intern) for item in questions], policies=policies,
        hours=_hours_summary(intern), documents=_console_documents(intern), first_week=_first_week_editor(intern),
        reflections=[_reflection_view(item, intern) for item in WeeklyReflection.query.filter_by(_intern_id=intern.id)
                     .order_by(WeeklyReflection._week.desc()).all() if not item.is_empty],
        notes=_mentor_note_views(intern.id, MentorNote.ADMIN, current_user.uuid, can_delete_any=True),
        note_max=MENTOR_NOTE_MAX, today=_local_today().isoformat())


@app.route('/employees/<intern_id>/mentor', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_set_mentor(intern_id):
    body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    choice = str(body.get("mentor") or "")
    if choice not in ("", NO_MENTOR):
        row = db.session.get(Intern, choice)
        if row is None or not row.is_admin_row or row.id == intern.id:
            return jsonify({'error': 'Choose one of the admins as their mentor.'}), 400
    details = EmployeeDetails.get_or_new(intern.id)
    details._mentor_id = choice or None
    db.session.commit()
    AuditLog.record(current_user.uuid, "employee_mentor_set", True, target_type="intern", target_id=intern.id)
    mentor = _mentor_view(_mentor_for(intern, details))
    return jsonify({'message': f"{intern._name}'s mentor is {mentor['name']}." if mentor
                    else f"{intern._name} has no mentor."}), 200


def _goal_input(body, partial=False):
    title = _field(body, "title", 160, "the goal", required=not partial or "title" in body)
    detail = _field(body, "detail", 1000, "the details", multiline=True)
    status = body.get("status", None if partial else "not_started")
    if status is not None and status not in GOAL_STATUSES:
        raise _Invalid("Choose the goal's status.")
    return title, detail, status


@app.route('/employees/<intern_id>/goals', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_add_goal(intern_id):
    body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    try:
        title, detail, status = _goal_input(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    db.session.add(LearningGoal(_intern_id=intern.id, _title=title, _detail=detail, _status=status,
                                _created_by=current_user.uuid))
    db.session.commit()
    return jsonify({'message': 'Goal added.'}), 201


def _goal_or_none(intern_id, goal_id):
    goal = db.session.get(LearningGoal, goal_id)
    return goal if goal is not None and goal._intern_id == intern_id else None


@app.route('/employees/<intern_id>/goals/<goal_id>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_update_goal(intern_id, goal_id):
    from model.base import utcnow
    body, error = _console_post()
    if error:
        return error
    goal = _goal_or_none(intern_id, goal_id)
    if goal is None:
        return jsonify({'error': 'No such goal.'}), 404
    try:
        title, detail, status = _goal_input(body, partial=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    if "title" in body:
        goal._title = title
    if "detail" in body:
        goal._detail = detail
    if status is not None:
        goal._status = status
    goal._updated_at = utcnow()
    db.session.commit()
    return jsonify({'message': 'Goal updated.', 'status': goal._status,
                    'statusLabel': GOAL_STATUSES[goal._status]}), 200


@app.route('/employees/<intern_id>/goals/<goal_id>/delete', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_delete_goal(intern_id, goal_id):
    _body, error = _console_post()
    if error:
        return error
    goal = _goal_or_none(intern_id, goal_id)
    if goal is None:
        return jsonify({'error': 'No such goal.'}), 404
    db.session.delete(goal)
    db.session.commit()
    return jsonify({'message': 'Goal removed.'}), 200


def _evaluation_input(body):
    kind = body.get("kind")
    if kind not in EVALUATION_KINDS:
        raise _Invalid("Choose the kind of evaluation.")
    period = _field(body, "period", 80, "the period")
    given = body.get("ratings") or {}
    if not isinstance(given, dict):
        raise _Invalid("The ratings didn't come through. Reload the page and try again.")
    ratings = {}
    for key, area in EVALUATION_AREAS:
        raw = given.get(key)
        if raw in (None, "", 0, "0"):
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise _Invalid(f"Rate {area.lower()} from 1 to 5.") from None
        if not 1 <= value <= 5:
            raise _Invalid(f"Rate {area.lower()} from 1 to 5.")
        ratings[key] = value
    strengths = _field(body, "strengths", 5000, "strengths", multiline=True)
    growth = _field(body, "growth", 5000, "areas to grow", multiline=True)
    comments = _field(body, "comments", 5000, "the comments", multiline=True)
    if not (ratings or strengths or growth or comments):
        raise _Invalid("Rate at least one area or write something before saving.")
    return kind, period, ratings, strengths, growth, comments


def _evaluation_or_none(intern_id, evaluation_id):
    item = db.session.get(Evaluation, evaluation_id)
    return item if item is not None and item._intern_id == intern_id else None


@app.route('/employees/<intern_id>/evaluations/new')
@login_required
@admin_required
@ip_allowlist()
def employees_new_evaluation(intern_id):
    intern = _intern_or_404(intern_id)
    if intern is None:
        abort(404)
    return _people_admin_page("employees/evaluation_form.html", e=intern.read(), evaluation=None,
                              kinds=EVALUATION_KINDS, areas=EVALUATION_AREAS, rating_labels=RATING_LABELS,
                              goals=_goal_views(intern))


@app.route('/employees/<intern_id>/evaluations/<evaluation_id>/edit')
@login_required
@admin_required
@ip_allowlist()
def employees_edit_evaluation(intern_id, evaluation_id):
    intern = _intern_or_404(intern_id)
    item = _evaluation_or_none(intern_id, evaluation_id) if intern else None
    if item is None:
        abort(404)
    return _people_admin_page("employees/evaluation_form.html", e=intern.read(),
                              evaluation=_evaluation_view(item, intern), kinds=EVALUATION_KINDS,
                              areas=EVALUATION_AREAS, rating_labels=RATING_LABELS, goals=_goal_views(intern))


@app.route('/employees/<intern_id>/evaluations/<evaluation_id>/preview')
@login_required
@admin_required
@ip_allowlist()
def employees_preview_evaluation(intern_id, evaluation_id):
    """The evaluation exactly as the employee sees it once shared, ready to print."""
    intern = _intern_or_404(intern_id)
    item = _evaluation_or_none(intern_id, evaluation_id) if intern else None
    if item is None:
        abort(404)
    return _people_admin_page("employees/evaluation_preview.html", e=intern.read(),
                              evaluation=_evaluation_view(item, intern))


@app.route('/employees/<intern_id>/evaluations', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_create_evaluation(intern_id):
    import json
    body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    try:
        kind, period, ratings, strengths, growth, comments = _evaluation_input(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    item = Evaluation(_intern_id=intern.id, _kind=kind, _period=period, _ratings=json.dumps(ratings),
                      _strengths=strengths, _growth=growth, _comments=comments, _evaluator_name=_actor_name(),
                      _created_by=current_user.uuid)
    db.session.add(item)
    db.session.commit()
    AuditLog.record(current_user.uuid, "evaluation_written", True, target_type="intern", target_id=intern.id)
    return jsonify({'message': f'Saved as a draft. {intern._name.split()[0]} can\'t see it until you share it.',
                    'id': item.id, 'url': url_for('employees_edit_evaluation', intern_id=intern.id,
                                                  evaluation_id=item.id)}), 201


@app.route('/employees/<intern_id>/evaluations/<evaluation_id>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_update_evaluation(intern_id, evaluation_id):
    import json
    from model.base import utcnow
    body, error = _console_post()
    if error:
        return error
    item = _evaluation_or_none(intern_id, evaluation_id)
    if item is None:
        return jsonify({'error': 'No such evaluation.'}), 404
    try:
        kind, period, ratings, strengths, growth, comments = _evaluation_input(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    item._kind, item._period, item._ratings = kind, period, json.dumps(ratings)
    item._strengths, item._growth, item._comments = strengths, growth, comments
    item._updated_at = utcnow()
    db.session.commit()
    shared = item._shared_at is not None
    return jsonify({'message': 'Saved. The shared copy on their profile shows this now.' if shared else 'Draft saved.',
                    'id': item.id}), 200


@app.route('/employees/<intern_id>/evaluations/<evaluation_id>/share', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_share_evaluation(intern_id, evaluation_id):
    from api.email_templates import evaluation_shared
    from model.base import utcnow
    _body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    item = _evaluation_or_none(intern_id, evaluation_id) if intern else None
    if item is None:
        return jsonify({'error': 'No such evaluation.'}), 404
    if item._shared_at is not None:
        return jsonify({'error': f'Already shared on {_local_date(item._shared_at)}.'}), 409
    item._shared_at = utcnow()
    db.session.commit()
    ok, problem = _send_people_email(
        intern._email, evaluation_shared(intern._name, item.kind_label, item._evaluator_name,
                                         _site(f"/me/evaluations/{item.id}")), "evaluation_shared")
    item._email_error = problem
    db.session.commit()
    AuditLog.record(current_user.uuid, "evaluation_shared", True, target_type="intern", target_id=intern.id)
    first = intern._name.split()[0]
    return jsonify({'message': f'Shared. {first} can see it on their profile now and was emailed.' if ok
                    else f'Shared: it\'s on {first}\'s profile, but the email didn\'t send: {problem}',
                    'emailed': ok}), 200


@app.route('/employees/<intern_id>/evaluations/<evaluation_id>/delete', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_delete_evaluation(intern_id, evaluation_id):
    _body, error = _console_post()
    if error:
        return error
    item = _evaluation_or_none(intern_id, evaluation_id)
    if item is None:
        return jsonify({'error': 'No such evaluation.'}), 404
    db.session.delete(item)
    db.session.commit()
    AuditLog.record(current_user.uuid, "evaluation_deleted", True, target_type="intern", target_id=intern_id)
    return jsonify({'message': 'Evaluation deleted.'}), 200


# --- console: requests (time off and questions) ------------------------------------------

@app.route('/employees/requests')
@login_required
@admin_required
@ip_allowlist()
def employees_requests():
    """Time off waiting for a decision and questions waiting for an answer, from everyone, with recent history."""
    people = {row.id: row for row in Intern.query.all()}

    def with_person(items, view):
        return [view(item, people[item._intern_id]) for item in items if item._intern_id in people]

    pending = TimeOff.query.filter_by(_status=TimeOff.PENDING).order_by(TimeOff._first_day).all()
    decided = (TimeOff.query.filter(TimeOff._status != TimeOff.PENDING).order_by(TimeOff._created_at.desc())
               .limit(30).all())
    open_questions = HelpRequest.query.filter_by(_status=HelpRequest.OPEN).order_by(HelpRequest._created_at).all()
    answered = (HelpRequest.query.filter_by(_status=HelpRequest.ANSWERED).order_by(HelpRequest._answered_at.desc())
                .limit(30).all())
    return _people_admin_page("employees/requests.html", pending=with_person(pending, _time_off_view),
                              decided=with_person(decided, _time_off_view),
                              open_questions=with_person(open_questions, _question_view),
                              answered=with_person(answered, _question_view))


@app.route('/employees/time-off/<request_id>/decide', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_decide_time_off(request_id):
    from api.email_templates import time_off_decided
    from model.base import utcnow
    body, error = _console_post()
    if error:
        return error
    item = db.session.get(TimeOff, request_id)
    intern = _intern_or_404(item._intern_id) if item else None
    if item is None or intern is None:
        return jsonify({'error': 'No such request.'}), 404
    decision = body.get("decision")
    if decision not in ("approve", "deny"):
        return jsonify({'error': 'Request refused.'}), 400
    if item._status != TimeOff.PENDING:
        return jsonify({'error': f'That request is already {item._status}.'}), 409
    try:
        note = _field(body, "note", 500, "the note", multiline=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    approved = decision == "approve"
    item._status = TimeOff.APPROVED if approved else TimeOff.DENIED
    item._decided_by, item._decided_by_name, item._decided_at = current_user.uuid, _actor_name(), utcnow()
    item._decision_note = note
    db.session.commit()
    span = _range_text(item._first_day, item._last_day)
    ok, problem = _send_people_email(
        intern._email, time_off_decided(intern._name, approved, span, item.days, item._kind, note,
                                        item._decided_by_name, _site("/me/time-off")), "time_off_decided")
    item._notify_error = problem
    db.session.commit()
    AuditLog.record(current_user.uuid, "time_off_" + ("approved" if approved else "denied"), True,
                    target_type="intern", target_id=intern.id)
    what = "approved" if approved else "denied"
    return jsonify({'message': f'{intern._name}\'s time off ({span}) {what}. ' +
                    ('They were emailed.' if ok else f'The email didn\'t send: {problem}'), 'emailed': ok}), 200


@app.route('/employees/questions/<question_id>/answer', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_answer_question(question_id):
    from api.email_templates import question_answered
    from model.base import utcnow
    body, error = _console_post()
    if error:
        return error
    item = db.session.get(HelpRequest, question_id)
    intern = _intern_or_404(item._intern_id) if item else None
    if item is None or intern is None:
        return jsonify({'error': 'No such question.'}), 404
    try:
        answer = _field(body, "answer", 5000, "your answer", required=True, multiline=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    again = item._status == HelpRequest.ANSWERED
    item._answer, item._status = answer, HelpRequest.ANSWERED
    item._answered_by, item._answered_by_name, item._answered_at = current_user.uuid, _actor_name(), utcnow()
    db.session.commit()
    ok, problem = _send_people_email(
        intern._email, question_answered(intern._name, item._subject, answer, item._answered_by_name,
                                         _site("/me/help"), updated=again), "question_answered")
    item._answer_email_error = problem
    db.session.commit()
    AuditLog.record(current_user.uuid, "question_answered", True, target_type="intern", target_id=intern.id)
    return jsonify({'message': f'Answer sent to {intern._name}.' if ok
                    else f'Answer saved on their profile, but the email didn\'t send: {problem}', 'emailed': ok}), 200


# --- console: announcements -----------------------------------------------------------------

def _everyone_but_me():
    """Everyone on the Employees list except the signed-in admin's own row (they wrote it)."""
    own = _own_employee_row()
    return [row for row in Intern.query.order_by(Intern._name).all() if not own or row.id != own.id]


@app.route('/employees/announcements')
@login_required
@admin_required
@ip_allowlist()
def employees_announcements():
    people = Intern.query.count()
    reads = {}
    for row in AnnouncementRead.query.all():
        reads[row._announcement_id] = reads.get(row._announcement_id, 0) + 1
    items = [{**_announcement_view(item), "reads": reads.get(item.id, 0), "emailed": item._emailed,
              "failures": item._email_failures}
             for item in Announcement.query.order_by(Announcement._created_at.desc()).all()]
    return _people_admin_page("employees/announcements.html", announcements=items, people=people,
                              recipients=len(_everyone_but_me()))


@app.route('/employees/announcements', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_post_announcement():
    from api.email_templates import announcement_posted
    body, error = _console_post()
    if error:
        return error
    try:
        title = _field(body, "title", 120, "a title", required=True)
        text = _field(body, "body", 5000, "the announcement", required=True, multiline=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    item = Announcement(_title=title, _body=text, _created_by=current_user.uuid, _author_name=_actor_name())
    db.session.add(item)
    db.session.commit()
    sent = failed = 0
    if body.get("email") is True:
        for row in _everyone_but_me():
            ok, _problem = _send_people_email(row._email, announcement_posted(row._name, title, text, item._author_name,
                                                                              _site("/me/announcements")),
                                              "announcement")
            sent, failed = sent + (1 if ok else 0), failed + (0 if ok else 1)
        item._emailed, item._email_failures = sent, failed
        db.session.commit()
    AuditLog.record(current_user.uuid, "announcement_posted", True, target_type="announcement", target_id=item.id)
    message = 'Posted. It shows on everyone\'s profile.'
    if body.get("email") is True:
        message += f' Emailed {sent} {"person" if sent == 1 else "people"}' + (f', {failed} didn\'t send.' if failed else '.')
    return jsonify({'message': message, 'emailed': sent, 'failed': failed}), 201


@app.route('/employees/announcements/<announcement_id>/delete', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_delete_announcement(announcement_id):
    _body, error = _console_post()
    if error:
        return error
    item = db.session.get(Announcement, announcement_id)
    if item is None:
        return jsonify({'error': 'No such announcement.'}), 404
    AnnouncementRead.query.filter_by(_announcement_id=item.id).delete()
    db.session.delete(item)
    db.session.commit()
    AuditLog.record(current_user.uuid, "announcement_deleted", True, target_type="announcement", target_id=announcement_id)
    return jsonify({'message': 'Announcement removed from everyone\'s profile.'}), 200


# --- console: policies -------------------------------------------------------------------------

@app.route('/employees/policies')
@login_required
@admin_required
@ip_allowlist()
def employees_policies():
    people = Intern.query.order_by(Intern._name).all()
    acks = PolicyAck.query.all()
    items = []
    for policy in Policy.query.order_by(Policy._active.desc(), Policy._created_at).all():
        current = {ack._intern_id for ack in acks if ack._policy_id == policy.id and ack._version == policy._version}
        audience = [row for row in people if policy.applies_to(row)]
        letter = {row.id for row in audience if row.id not in current and policy.covered_by_letter(row)}
        items.append({"id": policy.id, "title": policy._title, "body": policy._body, "version": policy._version,
                      "active": policy._active, "updatedOn": _local_date(policy._updated_at),
                      "audience": policy.audience, "audienceLabel": policy.audience_label, "people": len(audience),
                      "letterCovers": bool(policy._letter_covers),
                      "accepted": [row._name + (" (signed letter)" if row.id in letter else "") for row in audience
                                   if row.id in current or row.id in letter],
                      "waiting": [row._name for row in audience if row.id not in current and row.id not in letter]})
    others = _everyone_but_me()
    return _people_admin_page("employees/policies.html", policies=items, audiences=POLICY_AUDIENCES,
                              recipients={"everyone": len(others),
                                          "interns": len([row for row in others if not row.is_admin_row])})


def _policy_audience(body, current="everyone"):
    """The "audience" field: everyone (the default) or interns only."""
    audience = body.get("audience", current)
    if audience not in POLICY_AUDIENCES:
        raise _Invalid("Choose who the policy is for: everyone or interns only.")
    return audience


def _for_whom(audience):
    return "Everyone sees it" if audience == "everyone" else "Interns see it (admins don't)"


def _email_policy(policy, updated):
    from api.email_templates import policy_posted
    sent = failed = 0
    for row in _everyone_but_me():
        if not policy.applies_to(row) or policy.covered_by_letter(row):
            continue
        ok, _problem = _send_people_email(row._email, policy_posted(row._name, policy._title,
                                                                    _site(f"/me/policies/{policy.id}"), updated=updated),
                                          "policy_posted")
        sent, failed = sent + (1 if ok else 0), failed + (0 if ok else 1)
    return sent, failed


@app.route('/employees/policies', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_add_policy():
    body, error = _console_post()
    if error:
        return error
    try:
        title = _field(body, "title", 160, "the policy's title", required=True)
        text = _field(body, "body", 20000, "the policy text", required=True, multiline=True)
        audience = _policy_audience(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    policy = Policy(_title=title, _body=text, _version=1, _active=True, _audience=audience,
                    _letter_covers=body.get("letter") is True, _created_by=current_user.uuid)
    db.session.add(policy)
    db.session.commit()
    AuditLog.record(current_user.uuid, "policy_posted", True, target_type="policy", target_id=policy.id,
                    audience=audience, letter_covers=policy._letter_covers)
    message = f'Policy posted. {_for_whom(audience)} on their profile to read and accept.'
    if policy._letter_covers:
        message += ' Anyone with a signed onboarding letter on file counts as accepted.'
    if body.get("email") is True:
        sent, failed = _email_policy(policy, updated=False)
        message += f' Emailed {sent} {"person" if sent == 1 else "people"}' + (f', {failed} didn\'t send.' if failed else '.')
    return jsonify({'message': message}), 201


@app.route('/employees/policies/<policy_id>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_update_policy(policy_id):
    """Change a policy. A change to its text makes a new version everyone accepts again; earlier acceptances stay on record."""
    from model.base import utcnow
    body, error = _console_post()
    if error:
        return error
    policy = db.session.get(Policy, policy_id)
    if policy is None:
        return jsonify({'error': 'No such policy.'}), 404
    action = body.get("action", "edit")
    if action in ("retire", "restore"):
        policy._active = action == "restore"
        policy._updated_at = utcnow()
        db.session.commit()
        AuditLog.record(current_user.uuid, f"policy_{action}d", True, target_type="policy", target_id=policy.id)
        return jsonify({'message': 'Policy taken down. Earlier acceptances stay on record.' if action == "retire"
                        else 'Policy posted again.'}), 200
    if action != "edit":
        return jsonify({'error': 'Request refused.'}), 400
    try:
        title = _field(body, "title", 160, "the policy's title", required=True)
        text = _field(body, "body", 20000, "the policy text", required=True, multiline=True)
        audience = _policy_audience(body, policy.audience)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    letter = body.get("letter", bool(policy._letter_covers)) is True
    changed_text = text != policy._body
    changed_audience = audience != policy.audience
    changed_letter = letter != bool(policy._letter_covers)
    if not changed_text and not changed_audience and not changed_letter and title == policy._title:
        return jsonify({'message': 'No changes to save.'}), 200
    policy._title = title
    policy._audience = audience
    policy._letter_covers = letter
    if changed_text:
        policy._body = text
        policy._version += 1
    policy._updated_at = utcnow()
    db.session.commit()
    AuditLog.record(current_user.uuid, "policy_updated", True, target_type="policy", target_id=policy.id,
                    version=policy._version, audience=audience, letter_covers=letter)
    if changed_text:
        message = (f'Saved as version {policy._version}. '
                   f'{"Everyone accepts" if audience == "everyone" else "Interns accept"} it again.')
    elif changed_audience:
        message = f'Saved. {_for_whom(audience)} now. Acceptances still count (the text didn\'t change).'
    elif changed_letter:
        message = ('Saved. Anyone with a signed onboarding letter on file counts as accepted.' if letter
                   else 'Saved. People with a signed letter now accept it themselves.')
    else:
        message = 'Title updated. Acceptances still count (the text didn\'t change).'
    if changed_text and body.get("email") is True:
        sent, failed = _email_policy(policy, updated=True)
        message += f' Emailed {sent} {"person" if sent == 1 else "people"}' + (f', {failed} didn\'t send.' if failed else '.')
    return jsonify({'message': message, 'version': policy._version}), 200


# ---------------------------------------------------------------------------
# FlybyPath: documents from the console, weekly reflections, a first-week
# plan, clocking in from the timecard, 1:1 notes and scheduled reminders.
# All in NEW tables (model/people.py). A clock-out adds a shift to the week's
# timecard draft exactly as typing it would; nothing else here touches a
# timecard, approved hours, an employee row or a login.
# ---------------------------------------------------------------------------

def _local_now():
    """(Flyby's local date, the local time as "HH:MM")."""
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from model.base import utcnow
    now = utcnow().replace(tzinfo=timezone.utc)
    try:
        now = now.astimezone(ZoneInfo(CERT_TIMEZONE))
    except Exception:  # noqa: BLE001
        pass
    return now.date(), f"{now:%H:%M}"


def _time_text(value):
    """"13:05" → "1:05 PM"."""
    hours = int(value[:2])
    return f"{hours % 12 or 12}:{value[3:]} {'AM' if hours < 12 else 'PM'}"


def _short_day(day):
    return f"{day:%a}, {day:%b} {day.day}"


# --- documents (console) ------------------------------------------------------------

def _console_documents(intern):
    return [{"id": item.id, "title": item._title, "detail": item._detail or "", "filename": item._filename,
             "addedOn": _local_date(item._added_at),
             "url": url_for('employees_document_file', intern_id=intern.id, document_id=item.id)}
            for item in InternDocument.query.filter_by(_intern_id=intern.id)
            .order_by(InternDocument._added_at.desc()).all()]


def _document_or_none(intern_id, document_id):
    item = db.session.get(InternDocument, document_id)
    return item if item is not None and item._intern_id == intern_id else None


@app.route('/employees/<intern_id>/documents/<document_id>')
@login_required
@admin_required
@ip_allowlist()
def employees_document_file(intern_id, document_id):
    item = _document_or_none(intern_id, document_id)
    if item is None:
        abort(404)
    return _send_private_pdf(item._file_path, item._filename)


@app.route('/employees/<intern_id>/documents', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_add_document(intern_id):
    """Add a PDF to someone's Documents and, if asked, email them that it's there."""
    from api.email_templates import document_added
    if not _same_origin():
        return jsonify({'error': 'Request refused.'}), 403
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return jsonify({'error': 'Choose a PDF to add.'}), 400
    try:
        title = _field(request.form, "title", 120, "a title", required=True)
        detail = _field(request.form, "detail", 160, "the description")
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    data = upload.read(INTERN_LETTER_MAX_BYTES + 1)
    if len(data) > INTERN_LETTER_MAX_BYTES:
        return jsonify({'error': 'That file is over 10 MB.'}), 400
    if not data.startswith(b"%PDF"):
        return jsonify({'error': "That file isn't a PDF. Save it as a PDF and add it again."}), 400
    item = _store_employee_document(intern, title, upload.filename, data, detail=detail, added_by=current_user.uuid)
    AuditLog.record(current_user.uuid, "employee_document_added", True, target_type="intern", target_id=intern.id,
                    document_id=item.id)
    message, emailed = f"Added “{title}” to {intern._name}'s Documents.", None
    if request.form.get("email") == "yes":
        emailed, problem = _send_people_email(intern._email, document_added(intern._name, title, _site('/me')),
                                              kind="document_added")
        message += f" Emailed {intern._email}." if emailed else f" The email didn't send: {problem}"
    return jsonify({'message': message, 'emailed': emailed}), 201


@app.route('/employees/<intern_id>/documents/<document_id>/delete', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_delete_document(intern_id, document_id):
    """Take a PDF out of someone's Documents (the file is deleted too)."""
    _body, error = _console_post()
    if error:
        return error
    item = _document_or_none(intern_id, document_id)
    if item is None:
        return jsonify({'error': 'No such document.'}), 404
    relative, title = item._file_path, item._title
    path = os.path.realpath(os.path.join(app.instance_path, relative or ""))
    root = os.path.realpath(os.path.join(app.instance_path, "interns"))
    db.session.delete(item)
    db.session.commit()
    if relative and path.startswith(root + os.sep) and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError as problem:
            app.logger.warning("document file not removed: %s", problem)
    AuditLog.record(current_user.uuid, "employee_document_removed", True, target_type="intern", target_id=intern_id,
                    document_id=document_id)
    return jsonify({'message': f"Removed “{title}”."}), 200


# --- weekly reflections ---------------------------------------------------------------

def _reflection_pairs(intern_id, week):
    """[(question, answer), ...] they answered for a week, for the approver's email."""
    try:
        item = WeeklyReflection.of(intern_id, week)
    except Exception as error:  # noqa: BLE001 — the timecard email goes out without it
        db.session.rollback()
        app.logger.warning("reflection unavailable: %s", error)
        return []
    if item is None:
        return []
    return [(label, getattr(item, column).strip()) for _key, column, label in REFLECTION_FIELDS
            if (getattr(item, column) or "").strip()]


def _reflection_view(item, intern=None):
    replies = (ReflectionReply.query.filter_by(_reflection_id=item.id).order_by(ReflectionReply._created_at).all())
    view = {"id": item.id, "week": item._week, "text": item.read(), "updatedOn": _local_date(item._updated_at),
            "answers": [{"label": label, "paragraphs": paragraphs(getattr(item, column))}
                        for _key, column, label in REFLECTION_FIELDS if (getattr(item, column) or "").strip()],
            "replies": [{"by": reply._author_name, "on": _local_date(reply._created_at),
                         "paragraphs": paragraphs(reply._body), "emailError": reply._email_error} for reply in replies]}
    if intern is not None:
        view["weekLabel"] = _week_label(intern, item._week)
    return view


def _reflection_for_page(employee, week):
    """The reflection shown on the timecard for one week, or None if there's none yet."""
    try:
        item = WeeklyReflection.of(employee.id, week)
        return _reflection_view(item) if item is not None else None
    except Exception as error:  # noqa: BLE001 — the timecard opens without it
        db.session.rollback()
        app.logger.warning("reflection unavailable: %s", error)
        return None


@app.route('/me/reflection', methods=['POST'])
@limiter.limit(PROFILE_ACTION_LIMIT)
def employee_save_reflection():
    """Save the three short answers for a week: worked on, learned, blocking. All optional."""
    from sqlalchemy.exc import IntegrityError
    from model.base import utcnow
    from model.timecard import week_dates
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    try:
        week = int(body.get('week'))
    except (TypeError, ValueError):
        week = 0
    if not 1 <= week <= MAX_WEEK:
        return jsonify({'error': f'Choose a week from 1 to {MAX_WEEK}.'}), 400
    dates = week_dates(employee._start_date, week)
    if dates and dates[0] > _local_today():
        return jsonify({'error': f'Week {week} starts {_local_date_of(dates[0])}. Write about it once it has started.'}), 400
    try:
        values = {column: _field(body, key, REFLECTION_MAX, f"“{label}”", multiline=True)
                  for key, column, label in REFLECTION_FIELDS}
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    item = WeeklyReflection.of(employee.id, week)
    if item is None and not any(values.values()):
        return jsonify({'message': 'Nothing to save yet.'}), 200
    if item is None:
        item = WeeklyReflection(_intern_id=employee.id, _week=week)
        db.session.add(item)
    for column, value in values.items():
        setattr(item, column, value)
    item._updated_at = utcnow()
    if item.is_empty and item.id and not ReflectionReply.query.filter_by(_reflection_id=item.id).count():
        db.session.delete(item)
        db.session.commit()
        return jsonify({'message': f'Week {week} reflection cleared.'}), 200
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': 'It was just saved somewhere else. Reload the page and try again.'}), 409
    return jsonify({'message': f'Week {week} reflection saved.'}), 200


@app.route('/employees/<intern_id>/reflections/<reflection_id>/reply', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_reply_reflection(intern_id, reflection_id):
    """Reply to someone's weekly reflection. They get the reply by email and see it on their timecard."""
    from api.email_templates import reflection_replied
    body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    item = db.session.get(WeeklyReflection, reflection_id)
    if intern is None or item is None or item._intern_id != intern.id:
        return jsonify({'error': 'No such reflection.'}), 404
    try:
        text = _field(body, "body", 2000, "your reply", required=True, multiline=True)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    reply = ReflectionReply(_reflection_id=item.id, _author_id=current_user.uuid, _author_name=_actor_name(), _body=text)
    db.session.add(reply)
    db.session.commit()
    ok, problem = _send_people_email(intern._email, reflection_replied(
        intern._name, _week_label(intern, item._week), reply._author_name, text,
        _site(f"/me/timecard?week={item._week}#reflection")), kind="reflection_reply")
    reply._email_error = problem
    db.session.commit()
    AuditLog.record(current_user.uuid, "reflection_replied", True, target_type="intern", target_id=intern.id,
                    week=item._week, emailed=bool(ok))
    sent = f" Emailed {intern._email}." if ok else f" The email didn't send: {problem}"
    return jsonify({'message': f"Reply saved.{sent}", 'emailed': ok}), 201


# --- first-week plan --------------------------------------------------------------------

def _first_week_view(employee, today=None):
    """The "Your first week" card on the profile, or None (no plan, or week 1 is over)."""
    from model.timecard import week_dates
    try:
        plan = FirstWeekPlan.of(employee.id)
    except Exception as error:  # noqa: BLE001 — the profile opens without it
        db.session.rollback()
        app.logger.warning("first-week plan unavailable: %s", error)
        return None
    if plan is None or not plan.has_any:
        return None
    dates, today = week_dates(employee._start_date, 1), today or _local_today()
    if dates and today > dates[-1]:
        return None
    days = [{"label": _short_day(dates[index]) if dates else f"Day {index + 1}", "day": index + 1,
             "lines": [line for line in text.splitlines() if line.strip()],
             "today": bool(dates and dates[index] == today)}
            for index, text in enumerate(plan.days) if text.strip()]
    if not dates:
        countdown = None
    elif today < dates[0]:
        left = (dates[0] - today).days
        countdown = "Starts tomorrow" if left == 1 else f"Starts in {left} days"
    elif today == dates[0]:
        countdown = "Today's your first day"
    else:
        countdown = f"Day {(today - dates[0]).days + 1} of 7"
    return {"days": days, "countdown": countdown, "startsOn": _local_date_of(dates[0]) if dates else None}


def _first_week_editor(intern):
    """The console's first-week editor for someone, or None when it's no longer useful (week 1 is over)."""
    from model.timecard import week_dates
    if intern.is_admin_row:
        return None
    dates, today = week_dates(intern._start_date, 1), _local_today()
    if dates and today > dates[-1]:
        return None
    plan = FirstWeekPlan.of(intern.id)
    texts = plan.days if plan else [""] * FIRST_WEEK_DAYS
    return {"days": [{"label": _short_day(dates[index]) if dates else f"Day {index + 1}", "text": texts[index]}
                     for index in range(FIRST_WEEK_DAYS)],
            "filled": sum(1 for text in texts if text.strip()), "dated": bool(dates), "max": FIRST_WEEK_MAX,
            "updatedOn": _local_date(plan._updated_at) if plan and plan.has_any else None}


@app.route('/employees/<intern_id>/first-week', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_save_first_week(intern_id):
    from model.base import utcnow
    body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    raw = body.get("days")
    if not isinstance(raw, list) or len(raw) != FIRST_WEEK_DAYS:
        return jsonify({'error': 'Request refused.'}), 400
    texts = []
    for index, value in enumerate(raw):
        text = str(value or "").replace("\r\n", "\n").strip()
        if len(text) > FIRST_WEEK_MAX:
            return jsonify({'error': f'Keep day {index + 1} under {FIRST_WEEK_MAX} characters.'}), 400
        texts.append(text)
    plan = FirstWeekPlan.of(intern.id)
    if plan is None and not any(texts):
        return jsonify({'message': 'Nothing to save yet.'}), 200
    if plan is None:
        plan = FirstWeekPlan(_intern_id=intern.id)
        db.session.add(plan)
    plan.set_days(texts)
    plan._updated_by = current_user.uuid
    plan._updated_at = utcnow()
    db.session.commit()
    AuditLog.record(current_user.uuid, "first_week_saved", True, target_type="intern", target_id=intern.id)
    first = intern._name.split()[0]
    if not any(texts):
        return jsonify({'message': f"First-week plan cleared. It's gone from {first}'s profile."}), 200
    return jsonify({'message': f"First-week plan saved. It's on {first}'s profile until their first week ends."}), 200


# --- clock in / clock out ------------------------------------------------------------------

def _clock_view(employee, week, current_week, locked):
    """The Clock in / Clock out line on the timecard: only on this week's card, and not while it's locked."""
    if current_week is None or week != current_week or locked:
        return None
    try:
        punch = db.session.get(ClockPunch, employee.id)
    except Exception as error:  # noqa: BLE001 — the timecard works without it
        db.session.rollback()
        app.logger.warning("clock punch unavailable: %s", error)
        return None
    today, _now = _local_now()
    if punch is None:
        return {"state": "out"}
    if punch._day == today:
        return {"state": "in", "at": _time_text(punch._clock_in), "since": punch._clock_in}
    return {"state": "stale", "day": _short_day(punch._day), "at": _time_text(punch._clock_in)}


@app.route('/me/timecard/clock', methods=['POST'])
@limiter.limit("30 per minute; 300 per day")
def employee_clock():
    """Clock in now, clock out now (adds the shift to this week's draft), or clear a forgotten clock-in."""
    from sqlalchemy.exc import IntegrityError
    from model.base import utcnow
    from model.timecard import TimecardError, parse_entries, week_dates, week_for
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    action = body.get('action')
    if action not in ('in', 'out', 'clear'):
        return jsonify({'error': 'Request refused.'}), 400
    punch = db.session.get(ClockPunch, employee.id)
    if action == 'clear':
        if punch is not None:
            db.session.delete(punch)
            db.session.commit()
        return jsonify({'message': 'Clock-in cleared.'}), 200
    if not _has_photo(employee):
        return jsonify({'error': 'Upload your profile photo first. Your timecard unlocks once your photo is '
                                 'on your profile.'}), 409
    today, now = _local_now()
    week = week_for(employee._start_date, today, MAX_WEEK)
    if week is None:
        if employee._start_date:
            return jsonify({'error': f'Your first week starts {_local_date_of(employee._start_date)}. '
                                     'Clock in once it has started.'}), 409
        return jsonify({'error': "Your start date isn't set yet, so there's no week to clock in to. "
                                 "Type your shifts on the timecard instead."}), 409
    card = Timecard.open_for(employee.id, week)
    if card is not None and card._status == Timecard.PENDING:
        return jsonify({'error': f'Week {week} is waiting for approval. Withdraw it to clock in or out.'}), 409

    if action == 'in':
        if punch is not None and punch._day == today:
            return jsonify({'error': f"You're already clocked in (since {_time_text(punch._clock_in)})."}), 409
        if punch is not None:
            db.session.delete(punch)
            db.session.flush()
        db.session.add(ClockPunch(_intern_id=employee.id, _day=today, _clock_in=now))
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify({'error': "You're already clocked in. Reload the page."}), 409
        return jsonify({'message': f'Clocked in at {_time_text(now)}. Clock out when you stop.'}), 200

    if punch is None:
        return jsonify({'error': "You're not clocked in."}), 409
    if punch._day != today:
        return jsonify({'error': f"You clocked in on {_short_day(punch._day)} at {_time_text(punch._clock_in)} "
                                 "and didn't clock out. Type that shift on the timecard, then clear the clock-in."}), 409
    if now <= punch._clock_in:
        return jsonify({'error': 'You clocked in less than a minute ago. Clock out a little later.'}), 409
    dates = week_dates(employee._start_date, week)
    base = card or Timecard.last_reviewed(employee.id, week)
    entries = {key: [list(shift) for shift in shifts] for key, shifts in (base.entries if base else {}).items()}
    entries.setdefault(str((today - dates[0]).days), []).append([punch._clock_in, now])
    try:
        entries, minutes = parse_entries(entries, dates, today)
    except TimecardError as problem:
        return jsonify({'error': f"{problem} You're still clocked in: fix the timecard first, or clear the "
                                 "clock-in and type the shift."}), 409
    if card is None:
        card = Timecard(_intern_id=employee.id, _week=week, _status=Timecard.DRAFT, _note=base._note if base else None)
        db.session.add(card)
    card.set_entries(entries, minutes)
    card._updated_at = utcnow()
    shift = f"{_time_text(punch._clock_in)}–{_time_text(now)}"
    db.session.delete(punch)
    db.session.commit()
    return jsonify({'message': f'Clocked out. {shift} is on your Week {week} timecard ({card.hours} hours this '
                               'week). Submit the week when it\'s done.', 'hours': card.hours}), 200


@app.route('/me/manifest.webmanifest')
def employee_manifest():
    """Lets a phone add FlybyPath to its home screen, opening on the timecard."""
    manifest = {
        "name": "FlybyPath", "short_name": "FlybyPath", "start_url": "/me/timecard", "scope": "/",
        "display": "standalone", "background_color": "#F2F3F5", "theme_color": "#13213F",
        "icons": [{"src": "/static/assets/flybypath-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/static/assets/flybypath-512.png", "sizes": "512x512", "type": "image/png"}],
    }
    response = app.response_class(json.dumps(manifest), mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


# --- 1:1 notes ------------------------------------------------------------------------------

def _mentor_note_views(intern_id, viewer_kind, viewer_id, can_delete_any=False):
    views = []
    for item in (MentorNote.query.filter_by(_intern_id=intern_id)
                 .order_by(MentorNote._met_on.desc(), MentorNote._created_at.desc()).all()):
        mine = item._author_kind == viewer_kind and item._author_id == viewer_id
        views.append({"id": item.id, "metOn": _local_date_of(item._met_on), "metOnIso": item._met_on.isoformat(),
                      "notes": paragraphs(item._notes), "nextSteps": paragraphs(item._next_steps),
                      "raw": {"notes": item._notes, "nextSteps": item._next_steps or ""}, "by": item._author_name,
                      "mine": mine, "canDelete": mine or can_delete_any})
    return views


def _mentor_note_input(body):
    met_on = _day_field(body, "metOn", "the day you met")
    if met_on > _local_today():
        raise _Invalid("Choose the day you met, not a future date.")
    notes = _field(body, "notes", MENTOR_NOTE_MAX, "what you talked about", required=True, multiline=True)
    next_steps = _field(body, "nextSteps", MENTOR_NOTE_MAX, "the next steps", multiline=True)
    return met_on, notes, next_steps


def _change_mentor_note(item, body, may_edit, may_delete):
    """Edit or delete one note (body action: edit | delete). Returns the response."""
    from model.base import utcnow
    action = body.get("action", "edit")
    if action == "delete":
        if not may_delete:
            return jsonify({'error': 'Only whoever wrote these notes can delete them.'}), 403
        db.session.delete(item)
        db.session.commit()
        return jsonify({'message': '1:1 notes deleted.'}), 200
    if action != "edit":
        return jsonify({'error': 'Request refused.'}), 400
    if not may_edit:
        return jsonify({'error': 'Only whoever wrote these notes can change them.'}), 403
    try:
        item._met_on, item._notes, item._next_steps = _mentor_note_input(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    item._updated_at = utcnow()
    db.session.commit()
    return jsonify({'message': '1:1 notes saved.'}), 200


@app.route('/me/one-on-ones', methods=['POST'])
@limiter.limit(PROFILE_ACTION_LIMIT)
def employee_add_mentor_note():
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    try:
        met_on, notes, next_steps = _mentor_note_input(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    db.session.add(MentorNote(_intern_id=employee.id, _met_on=met_on, _notes=notes, _next_steps=next_steps,
                              _author_kind=MentorNote.EMPLOYEE, _author_id=employee.id, _author_name=employee._name))
    db.session.commit()
    return jsonify({'message': '1:1 notes added.'}), 201


@app.route('/me/one-on-ones/<note_id>', methods=['POST'])
@limiter.limit(PROFILE_ACTION_LIMIT)
def employee_change_mentor_note(note_id):
    person, body, error = _profile_post()
    if error:
        return error
    _account, employee, _is_admin = person
    item = db.session.get(MentorNote, note_id)
    if item is None or item._intern_id != employee.id:
        return jsonify({'error': 'No such notes.'}), 404
    mine = item._author_kind == MentorNote.EMPLOYEE and item._author_id == employee.id
    return _change_mentor_note(item, body, may_edit=mine, may_delete=mine)


@app.route('/employees/<intern_id>/one-on-ones', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_add_mentor_note(intern_id):
    body, error = _console_post()
    if error:
        return error
    intern = _intern_or_404(intern_id)
    if intern is None:
        return jsonify({'error': 'No such employee.'}), 404
    try:
        met_on, notes, next_steps = _mentor_note_input(body)
    except _Invalid as problem:
        return jsonify({'error': str(problem)}), 400
    db.session.add(MentorNote(_intern_id=intern.id, _met_on=met_on, _notes=notes, _next_steps=next_steps,
                              _author_kind=MentorNote.ADMIN, _author_id=current_user.uuid, _author_name=_actor_name()))
    db.session.commit()
    return jsonify({'message': f"1:1 notes added. {intern._name.split()[0]} can read them on their Goals page."}), 201


@app.route('/employees/<intern_id>/one-on-ones/<note_id>', methods=['POST'])
@login_required
@admin_required
@ip_allowlist()
def employees_change_mentor_note(intern_id, note_id):
    body, error = _console_post()
    if error:
        return error
    item = db.session.get(MentorNote, note_id)
    if item is None or item._intern_id != intern_id:
        return jsonify({'error': 'No such notes.'}), 404
    mine = item._author_kind == MentorNote.ADMIN and item._author_id == current_user.uuid
    return _change_mentor_note(item, body, may_edit=mine, may_delete=True)


# --- reminders (the scheduler runs these every 15 minutes) -------------------------------

REMINDERS_EVERY = 15 * 60
PHOTO_REMINDER_DAYS = 7          # the photo reminder goes this many days (or fewer) before a start date
FRIDAY_REMINDER_HOUR = 15        # 3 PM Friday, Flyby time
DIGEST_HOUR = 8                  # 8 AM Monday, Flyby time
DAYTIME = (9, 21)                # the photo reminder only goes out between 9 AM and 9 PM


def _claim_reminder(kind, key, intern_id=None):
    """Claim a reminder before sending it, so no process sends it twice. The row, or None if it's taken."""
    from sqlalchemy.exc import IntegrityError
    if PortalReminder.query.filter_by(_kind=kind, _key=key).first() is not None:
        return None
    row = PortalReminder(_kind=kind, _key=key, _intern_id=intern_id)
    db.session.add(row)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None
    return row


def _finish_reminder(row, ok, problem=None, result=None):
    from model.base import utcnow
    row._sent_at = utcnow() if ok else None
    row._result = (result or (None if ok else (problem or "The email couldn't be sent.")) or "")[:255] or None
    db.session.commit()


def _reminder_people():
    """Everyone on the list who isn't an admin and has set up their portal login."""
    people = []
    for row in Intern.query.order_by(Intern._created_at).all():
        account = row.portal_account()
        if not row.is_admin_row and account is not None and not account._setup_pending:
            people.append(row)
    return people


def _off_today(employee, today):
    return TimeOff.query.filter(TimeOff._intern_id == employee.id, TimeOff._status == TimeOff.APPROVED,
                                TimeOff._first_day <= today, TimeOff._last_day >= today).first() is not None


def _send_timecard_reminders(today):
    """Friday: anyone whose timecard for this week isn't submitted (or approved) gets a nudge, once a week."""
    from api.email_templates import timecard_reminder
    from model.timecard import week_for
    sent = 0
    for row in _reminder_people():
        week = week_for(row._start_date, today, MAX_WEEK)
        if week is None:
            continue
        card = Timecard.open_for(row.id, week)
        if card is not None and card._status == Timecard.PENDING:
            continue
        if InternHours.query.filter_by(_intern_id=row.id, _week=week).first() is not None or _off_today(row, today):
            continue
        claim = _claim_reminder("timecard_friday", f"{row.id}:{week}", row.id)
        if claim is None:
            continue
        ok, problem = _send_people_email(row._email, timecard_reminder(
            row._name, _week_label(row, week), card is not None, _site(f"/me/timecard?week={week}")),
            kind="timecard_reminder")
        _finish_reminder(claim, ok, problem)
        sent += 1 if ok else 0
    return sent


def _digest_sections(today):
    """What's waiting for an admin: [(title, [(who, what), ...]), ...]."""
    from datetime import timedelta
    from model.base import utcnow
    people = {row.id: row for row in Intern.query.all()}
    name = lambda intern_id: people[intern_id]._name if intern_id in people else "Someone"  # noqa: E731
    timecards = [(name(card._intern_id), f"{_week_label(people[card._intern_id], card._week)} · "
                                         f"{format_hours(card._centihours)} hours")
                 for card in Timecard.query.filter_by(_status=Timecard.PENDING).order_by(Timecard._submitted_at).all()
                 if card._intern_id in people]
    time_off = [(name(item._intern_id), f"{_range_text(item._first_day, item._last_day)} · {item._kind}")
                for item in TimeOff.query.filter_by(_status=TimeOff.PENDING).order_by(TimeOff._first_day).all()]
    questions = [(name(item._intern_id), item._subject)
                 for item in HelpRequest.query.filter_by(_status=HelpRequest.OPEN).order_by(HelpRequest._created_at).all()]
    replied = {reply._reflection_id for reply in ReflectionReply.query.all()}
    recent = utcnow() - timedelta(days=21)
    reflections = [(name(item._intern_id), _week_label(people[item._intern_id], item._week))
                   for item in WeeklyReflection.query.filter(WeeklyReflection._updated_at >= recent)
                   .order_by(WeeklyReflection._updated_at).all()
                   if item.id not in replied and not item.is_empty and item._intern_id in people]
    return [("Timecards to approve", timecards), ("Time off to decide", time_off),
            ("Questions to answer", questions), ("Reflections without a reply", reflections)]


def _send_monday_digest(today):
    """Monday morning: one email to the approver with everything waiting (none when nothing is)."""
    from api.email_templates import admin_digest
    claim = _claim_reminder("monday_digest", today.isoformat())
    if claim is None:
        return 0
    sections = _digest_sections(today)
    if not any(lines for _title, lines in sections):
        _finish_reminder(claim, False, result="Nothing waiting")
        return 0
    ok, problem = _send_people_email(HOURS_APPROVER_EMAIL, admin_digest(sections, _site("/employees")),
                                     kind="admin_digest")
    _finish_reminder(claim, ok, problem)
    return 1 if ok else 0


def _send_photo_reminders(today):
    """A week or less before someone starts, if they still have no profile photo: one email."""
    from api.email_templates import photo_reminder
    sent = 0
    for row in _reminder_people():
        if not row._start_date or _has_photo(row):
            continue
        days_left = (row._start_date - today).days
        if not 0 <= days_left <= PHOTO_REMINDER_DAYS:
            continue
        claim = _claim_reminder("photo_before_start", row.id, row.id)
        if claim is None:
            continue
        ok, problem = _send_people_email(row._email, photo_reminder(
            row._name, _local_date_of(row._start_date), days_left, _site("/me")), kind="photo_reminder")
        _finish_reminder(claim, ok, problem)
        sent += 1 if ok else 0
    return sent


def run_portal_reminders(now=None):
    """The scheduler's entry point. ``now`` (a local datetime) is for tests. The dev server (debug mode)
    never sends these unless PORTAL_REMINDERS=1, so a local copy of the data can't email anyone."""
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from model.base import utcnow
    if now is None and app.debug and os.getenv("PORTAL_REMINDERS", "").lower() not in ("1", "true", "yes"):
        return 0
    if now is None:
        now = utcnow().replace(tzinfo=timezone.utc)
        try:
            now = now.astimezone(ZoneInfo(CERT_TIMEZONE))
        except Exception:  # noqa: BLE001
            pass
    today, sent = now.date(), 0
    if now.weekday() == 4 and now.hour >= FRIDAY_REMINDER_HOUR:
        sent += _send_timecard_reminders(today)
    if now.weekday() == 0 and now.hour >= DIGEST_HOUR:
        sent += _send_monday_digest(today)
    if DAYTIME[0] <= now.hour < DAYTIME[1]:
        sent += _send_photo_reminders(today)
    return sent


background_jobs.add_job("portal_reminders", REMINDERS_EVERY, run_portal_reminders)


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
        ensurePeopleColumns()
    except Exception as e:
        print(f"Company profile column init: {e}")
    try:
        ensureBillingColumns()
    except Exception as e:
        print(f"Billing column init: {e}")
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
