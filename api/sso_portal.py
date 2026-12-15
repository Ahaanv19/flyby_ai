"""
Flyby AI — the sign-in portal for @flybyai.net Google accounts (a SAML 2.0 IdP).

Google Workspace sends anyone in the SSO profile here instead of showing its own
password screen: they type their @flybyai.net email on Google's page, Google
redirects to ``/sso/saml`` with a SAML request, they sign in with their *portal*
ID and password (not their Flyby website password), and this hands Google a
signed SAML response that signs them in.

    GET/POST /sso/saml           sign-in page (Google's "Sign-in page URL")
    POST     /sso/saml/login     check portal credentials, answer Google
    GET/POST /sso/password       change the portal password ("Change password URL")
    GET/POST /sso/setup          choose a portal ID and password (the emailed link)
    GET/POST /sso/claim          an employee claims a portal login with their Flyby ID
    GET      /sso/logout         signed-out page ("Sign-out page URL")
    GET      /sso/metadata       IdP metadata (entity ID, sign-in URL, certificate)
    GET      /sso/certificate.pem  the certificate to upload to Google Admin

Credentials start in the user console (``/utable``): the admin enters someone's
@flybyai.net address, and Flyby emails the address on their Flyby account a
one-time link (72 hours) to choose their own portal ID and password. If that
email can't be sent, the console shows the admin the link to pass on instead.
``sso_admin.py link`` and the console's New password button still generate a
strong password, shown once. Passwords are stored only as a hash.

Configuration (.env):
    SSO_DOMAIN          the Workspace domain (default flybyai.net)
    SSO_ACS_URL         Google Admin → SSO profile → SP details → ACS URL
    SSO_SP_ENTITY_ID    Google Admin → SSO profile → SP details → Entity ID
    SSO_SIGNING_KEY / SSO_SIGNING_CERT   PEM text, optional; otherwise a key and
                        certificate are created once in instance/sso/ (never commit)
Google's legacy SSO profile (ACS https://www.google.com/a/<domain>/acs) works
without SSO_ACS_URL.

Safety: responses only go to Google's ACS URL for this domain, are signed with
RSA-SHA256, and are valid for five minutes. Five wrong passwords lock an
account for 15 minutes, and attempts are rate-limited per address.

Signing in once a day: a correct portal ID and password also leave a signed,
HttpOnly cookie (``flyby_portal``, path /sso) on that browser for 12 hours, so
Google and the console stop asking again in that time. It carries a fingerprint
of the password hash, so changing or resetting the password, or unlinking,
ends it everywhere. Google asking for a fresh sign-in (ForceAuthn), a locked
account, or signing out of Google (``/sso/logout``) always brings back the form.
Portal IDs and passwords themselves work exactly as before.

Employee portal logins: the console's Employees page emails each employee a
link (7 days) to claim a portal login with their Flyby ID, before they have
any Google or Flyby website account. Signing in with it (``/sso/console``)
opens only their company profile (``/me``), never the console. When an admin
links their @flybyai.net Google account on the Employees page, the same
portal ID and password sign them in to Google too. Admins' portal logins
work exactly as before.

The staff team: anyone who signs in through the portal (or with an
@flybyai.net Google account) joins the domain's company portal on Flyby as a
member, unless they're already in a company. See ``join_staff_team``.
"""

import base64
import hashlib
import os
import re
import secrets
import time
import zlib
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote, urlparse

from flask import Blueprint, Response, current_app, request, session
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from __init__ import db
from model.base import utcnow
from model.intern import Intern
from model.security import AuditLog
from model.sso import SsoAccount
from utils.security import limiter

sso_portal = Blueprint("sso_portal", __name__, url_prefix="/sso")

SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"
SAML = "urn:oasis:names:tc:SAML:2.0:assertion"
DS = "http://www.w3.org/2000/09/xmldsig#"
EMAIL_FORMAT = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"

REQUEST_MAX_BYTES = 32 * 1024
CONTEXT_MAX_AGE = 15 * 60          # seconds from Google's redirect to signing in
ASSERTION_MINUTES = 5
MAX_FAILURES = 5
LOCK_MINUTES = 15
MIN_PASSWORD = 12
SETUP_HOURS = 72                   # how long an emailed setup link works
CLAIM_DAYS = 7                     # how long an employee's emailed claim link works
EMPLOYEE_SESSION_KEY = "flyby_employee"
REMEMBER_HOURS = 12                # how long a browser stays signed in to the portal
REMEMBER_COOKIE = "flyby_portal"
_CHOSEN_ID = re.compile(r"^[A-Z0-9][A-Z0-9._\-]{3,31}$")
_ID = re.compile(r"^[A-Za-z_][\w.\-]{0,255}$")

# Portal IDs and passwords avoid characters people misread (0/O, 1/l/I).
_ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
_PASSWORD_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
# Checked when no account matches, so a wrong ID takes as long as a wrong password.
_DUMMY_HASH = generate_password_hash(secrets.token_urlsafe(24))


class PortalError(Exception):
    pass


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def domain():
    return (current_app.config.get("SSO_DOMAIN") or os.environ.get("SSO_DOMAIN") or "flybyai.net").strip().lower()


def _setting(name):
    return (current_app.config.get(name) or os.environ.get(name) or "").strip()


def idp_entity_id():
    return _setting("SSO_IDP_ENTITY_ID") or f"{_base_url()}/sso/metadata"


def _base_url():
    base = _setting("PUBLIC_BACKEND_URL") or request.url_root
    return base.rstrip("/")


def _audience_for(acs_url, issuer):
    """
    The Audience for a request to this ACS URL, or None if it isn't Google's
    for this domain. Responses never go anywhere else.
    """
    configured = _setting("SSO_ACS_URL")
    if configured and acs_url == configured:
        return _setting("SSO_SP_ENTITY_ID") or issuer or None
    legacy = {f"https://www.google.com/a/{domain()}/acs", f"https://accounts.google.com/a/{domain()}/acs"}
    if acs_url in legacy:
        allowed = {"google.com", f"google.com/a/{domain()}"}
        return issuer if issuer in allowed else "google.com"
    return None


# ---------------------------------------------------------------------------
# Signing key and certificate
# ---------------------------------------------------------------------------

_MATERIAL = {}


def _key_dir():
    return os.path.join(current_app.root_path, "instance", "sso")


def signing_material():
    """(private key PEM, certificate PEM). Created once if none is configured."""
    if _MATERIAL:
        return _MATERIAL["key"], _MATERIAL["cert"]
    key, cert = _setting("SSO_SIGNING_KEY"), _setting("SSO_SIGNING_CERT")
    if key and cert:
        key, cert = key.replace("\\n", "\n"), cert.replace("\\n", "\n")
    else:
        key_path, cert_path = os.path.join(_key_dir(), "idp-key.pem"), os.path.join(_key_dir(), "idp-cert.pem")
        if not (os.path.exists(key_path) and os.path.exists(cert_path)):
            _generate(key_path, cert_path)
        with open(key_path) as handle:
            key = handle.read()
        with open(cert_path) as handle:
            cert = handle.read()
    _MATERIAL.update(key=key, cert=cert)
    return key, cert


def _generate(key_path, cert_path):
    """A 2048-bit RSA key and a 10-year self-signed certificate for Google to trust."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    os.makedirs(os.path.dirname(key_path), mode=0o700, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Flyby AI sign-in portal ({domain()})"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Flyby AI")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
            .sign(key, hashes.SHA256()))
    descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    with open(cert_path, "wb") as handle:
        handle.write(cert.public_bytes(serialization.Encoding.PEM))


def _cert_body(cert_pem):
    return "".join(line for line in cert_pem.strip().splitlines() if "CERTIFICATE" not in line)


# ---------------------------------------------------------------------------
# Credentials (created from the admin console)
# ---------------------------------------------------------------------------

def _random(alphabet, length):
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _new_portal_id():
    for _ in range(20):
        candidate = f"FLY-{_random(_ID_ALPHABET, 4)}-{_random(_ID_ALPHABET, 4)}"
        if not SsoAccount.by_portal_id(candidate):
            return candidate
    raise PortalError("Couldn't generate a unique portal ID. Try again.")


def new_password():
    """20 random characters in four groups (about 115 bits), with every character class."""
    while True:
        raw = _random(_PASSWORD_ALPHABET, 20)
        if any(c.isupper() for c in raw) and any(c.islower() for c in raw) and any(c.isdigit() for c in raw):
            return "-".join(raw[i:i + 5] for i in range(0, 20, 5))


def valid_google_email(email):
    email = (email or "").strip().lower()
    return email if re.fullmatch(r"[a-z0-9._%+\-]+@" + re.escape(domain()), email) else None


# ---------------------------------------------------------------------------
# @flybyai.net addresses are admin-only
# ---------------------------------------------------------------------------
# Only a Flyby admin creates a Flyby account for an @flybyai.net address (the
# console's Add a teammate or Link, or sso_admin.py), and those addresses sign
# in only with "Flyby team? Sign in with your @flybyai.net account". The
# website's own sign-up, password sign-in, password reset, email change and the
# regular Google/Microsoft buttons all refuse them (api/auth.py,
# api/oauth_login.py). Accounts with any other address are unaffected.

def is_staff_address(email):
    """True for an address at the portal's Workspace domain (subdomains too)."""
    email = (email or "").strip().lower()
    host = email.rpartition("@")[2]
    return bool(host) and "@" in email and (host == domain() or host.endswith("." + domain()))


def team_sign_in_label():
    return f"“Flyby team? Sign in with your @{domain()} account”"


def staff_signup_message():
    return (f"Flyby accounts for @{domain()} addresses are created by a Flyby admin. If you've been added, use "
            f"{team_sign_in_label()} on the sign-in page. If not, ask your admin to add you.")


def staff_password_message():
    return (f"@{domain()} accounts don't sign in with a password here. Use {team_sign_in_label()} "
            "on the sign-in page.")


def _linkable_email(user, google_email):
    """The Google address to link to this Flyby user, or raise PortalError saying why not."""
    email = valid_google_email(google_email)
    if not email:
        raise PortalError(f"Enter an @{domain()} Google account address.")
    if SsoAccount.for_user(user.uuid):
        raise PortalError("This account already has a portal login. Use New password, or Unlink it first.")
    taken = SsoAccount.by_google_email(email)
    if taken:
        raise PortalError(f"{email} is already linked to another Flyby account.")
    return email


def link_account(user, google_email, admin_uuid=None):
    """Link a Google account to a Flyby user and generate their portal credentials. Returns (account, password)."""
    email = _linkable_email(user, google_email)
    password = new_password()
    account = SsoAccount(_user_id=user.uuid, _google_email=email, _portal_id=_new_portal_id(),
                         _password_hash=generate_password_hash(password), _created_by=admin_uuid)
    db.session.add(account)
    db.session.commit()
    return account, password


def invite_account(user, google_email, admin_uuid=None):
    """
    Link a Google account to a Flyby user and leave the portal ID and password
    for them to choose (``setup_link``). Until they do, the login has a random
    placeholder ID nobody is told and a password nothing matches.
    """
    email = _linkable_email(user, google_email)
    account = SsoAccount(_user_id=user.uuid, _google_email=email, _portal_id=_new_portal_id(),
                         _password_hash=_unusable_hash(), _created_by=admin_uuid,
                         _setup_pending=True, _setup_sent_at=utcnow())
    db.session.add(account)
    db.session.commit()
    return account


def renew_setup(account):
    """A fresh setup link for a login still waiting to be set up; earlier links stop working."""
    account._password_hash = _unusable_hash()
    account._setup_sent_at = utcnow()
    db.session.commit()


def reset_password(account):
    password = new_password()
    account._password_hash = generate_password_hash(password)
    account._password_set_at = utcnow()
    account._failed_attempts = 0
    account._locked_until = None
    # An admin handing out a password finishes any setup that was waiting.
    account._setup_pending = False
    db.session.commit()
    return password


# ---------------------------------------------------------------------------
# Setup links (the person chooses their own portal ID and password)
# ---------------------------------------------------------------------------
# A link carries the account and a fingerprint of its current password hash.
# Choosing a password, a new setup email, or an admin's New password all change
# the hash, so a link works once and only until it's replaced.

def _unusable_hash():
    return generate_password_hash(secrets.token_urlsafe(32))


def _fingerprint(account):
    return hashlib.sha256((account._password_hash or "").encode()).hexdigest()[:24]


def _setup_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="flyby-sso-setup")


def setup_link(account):
    token = _setup_serializer().dumps({"a": account.id, "h": _fingerprint(account)})
    return f"{_base_url()}/sso/setup?t={quote(token, safe='')}"


def _setup_account(token):
    """The login this setup link is for, or raise PortalError with what to tell the person."""
    try:
        data = _setup_serializer().loads(token or "", max_age=SETUP_HOURS * 3600)
    except BadSignature:
        raise PortalError("This setup link has expired or isn't complete. Ask your Flyby admin to send a new one.")
    account = db.session.get(SsoAccount, data.get("a")) if isinstance(data, dict) else None
    if account is None:
        raise PortalError("This setup link is for a portal login that no longer exists. Ask your Flyby admin.")
    if data.get("h") != _fingerprint(account):
        if account._setup_pending:
            raise PortalError("A newer setup email replaced this link. Use the link in the latest email.")
        raise PortalError("Your portal login is already set up, so this link no longer works.")
    if not account._setup_pending:
        raise PortalError("Your portal login is already set up, so this link no longer works.")
    return account


def _chosen_portal_id(value, account=None):
    """The portal ID someone chose, upper-cased, or raise PortalError. ``account`` is the
    login it's for (None for a login not made yet)."""
    portal_id = (value or "").strip().upper()
    if not _CHOSEN_ID.fullmatch(portal_id):
        raise PortalError("Choose a portal ID of 4 to 32 letters and numbers. Dots, dashes and underscores "
                          "are fine after the first character.")
    other = SsoAccount.by_portal_id(portal_id)
    if other is not None and (account is None or other.id != account.id):
        raise PortalError("That portal ID is taken. Choose another.")
    return portal_id


def _chosen_login(portal_id, password, confirm, account=None):
    """Check a chosen portal ID and password. Returns the portal ID as it will be saved."""
    portal_id = _chosen_portal_id(portal_id, account)
    if len(password or "") < MIN_PASSWORD:
        raise PortalError(f"Choose a password of at least {MIN_PASSWORD} characters.")
    if len(password) > 256:
        raise PortalError("Choose a password of at most 256 characters.")
    if password != confirm:
        raise PortalError("The passwords don't match.")
    if password.strip().upper() == portal_id:
        raise PortalError("Choose a password that isn't your portal ID.")
    return portal_id


def complete_setup(account, portal_id, password, confirm):
    """Save the portal ID and password the person chose. Returns the portal ID as saved."""
    portal_id = _chosen_login(portal_id, password, confirm, account)
    account._portal_id = portal_id
    account._password_hash = generate_password_hash(password)
    account._password_set_at = utcnow()
    account._failed_attempts = 0
    account._locked_until = None
    account._setup_pending = False
    db.session.commit()
    return portal_id


def unlink_account(account):
    db.session.delete(account)
    db.session.commit()


def linked_user(google_email):
    """The Flyby user an admin linked this @flybyai.net Google account to, if any.
    An employee's login has no website account, so this is None for theirs."""
    from model.user import User
    account = SsoAccount.by_google_email(google_email)
    return User.by_uuid(account._user_id) if account else None


# ---------------------------------------------------------------------------
# Employee portal logins (claimed with a Flyby ID; see the Employees page)
# ---------------------------------------------------------------------------
# The Employees page emails an employee a link carrying their row and a nonce
# saved on it. Each new email changes the nonce and claiming clears it, so only
# the latest link works, once. The page also asks for their Flyby ID (in the
# same email), the way a campus account is claimed with a UCPath ID.

def _claim_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="flyby-portal-claim")


def new_claim_link(employee):
    """A fresh claim link for this employee; earlier ones stop working. The caller commits."""
    employee._portal_invite_nonce = secrets.token_urlsafe(24)
    token = _claim_serializer().dumps({"e": employee.id, "n": employee._portal_invite_nonce})
    return f"{_base_url()}/sso/claim?t={quote(token, safe='')}"


class AlreadyClaimed(PortalError):
    pass


def _claim_employee(token):
    """The employee this claim link is for, or raise PortalError with what to tell them."""
    try:
        data = _claim_serializer().loads(token or "", max_age=CLAIM_DAYS * 86400)
    except BadSignature:  # includes expired
        raise PortalError("This link has expired or isn't complete. Ask your Flyby admin to send a new one.")
    employee = db.session.get(Intern, data.get("e")) if isinstance(data, dict) else None
    if employee is None:
        raise PortalError("This link is for an employee record that no longer exists. Ask your Flyby admin.")
    account = employee.portal_account()
    if account is not None and not account._setup_pending:
        raise AlreadyClaimed("Your portal login is already set up, so this link no longer works.")
    nonce = employee._portal_invite_nonce or ""
    if not nonce or not secrets.compare_digest(str(data.get("n") or ""), nonce):
        raise PortalError("A newer email from Flyby replaced this link. Use the link in the latest email.")
    return employee


def claim_portal_login(employee, flyby_id, portal_id, password, confirm):
    """
    Make the employee's portal login from what they chose. Returns the login.

    Someone whose portal login an admin made earlier but who never set it up
    (it's still waiting, with a placeholder ID and no usable password) finishes
    that same login instead: it keeps its website account and Google link, so
    an admin's login still opens the console afterwards.
    """
    from sqlalchemy.exc import IntegrityError
    typed = "".join(ch for ch in (flyby_id or "") if ch.isdigit())
    if not employee._flyby_id or not secrets.compare_digest(typed, employee._flyby_id):
        raise PortalError("That Flyby ID doesn't match this link. It's the 8-digit number in your email.")
    waiting = employee.portal_account()
    if waiting is not None and not waiting._setup_pending:
        raise AlreadyClaimed("Your portal login is already set up, so this link no longer works.")
    portal_id = _chosen_login(portal_id, password, confirm, waiting)
    now = utcnow()
    if waiting is not None:
        account = waiting
        account._portal_id = portal_id
        account._password_hash = generate_password_hash(password)
        account._password_set_at = now
        account._failed_attempts = 0
        account._locked_until = None
        account._setup_pending = False
    else:
        account = SsoAccount(_user_id=None, _google_email=None, _portal_id=portal_id,
                             _password_hash=generate_password_hash(password), _password_set_at=now,
                             _created_at=now, _setup_pending=False)
        db.session.add(account)
    try:
        db.session.flush()
        employee._portal_account_id = account.id
        employee._portal_claimed_at = now
        employee._portal_invite_nonce = None
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise PortalError("That portal ID is taken. Choose another.")
    return account


def link_google_account(account, google_email):
    """Link an @flybyai.net Google account to an employee's portal login. Returns the address."""
    email = valid_google_email(google_email)
    if not email:
        raise PortalError(f"Enter their @{domain()} Google account address.")
    if account._google_email:
        raise PortalError(f"This portal login is already linked to {account._google_email}.")
    taken = SsoAccount.by_google_email(email)
    if taken is not None and taken.id != account.id:
        raise PortalError(f"{email} is already linked to another portal login.")
    account._google_email = email
    db.session.commit()
    return email


def unlink_google_account(account):
    account._google_email = None
    db.session.commit()


def start_employee_session(account):
    """Sign this browser in to the employee's company profile (/me) for REMEMBER_HOURS."""
    session[EMPLOYEE_SESSION_KEY] = {"a": account.id, "h": _fingerprint(account), "t": int(time.time())}


def end_employee_session():
    session.pop(EMPLOYEE_SESSION_KEY, None)


def employee_session():
    """
    (portal login, employee) for the employee signed in on this browser, or
    (None, None). Ends after REMEMBER_HOURS, or early if the password changed,
    the account is locked, or the login is no longer theirs.
    """
    data = session.get(EMPLOYEE_SESSION_KEY)
    if not isinstance(data, dict):
        return None, None
    account = db.session.get(SsoAccount, data.get("a")) if data.get("a") else None
    fresh = time.time() - int(data.get("t") or 0) < REMEMBER_HOURS * 3600
    valid = (account is not None and fresh and not account._setup_pending
             and secrets.compare_digest(str(data.get("h") or ""), _fingerprint(account))
             and not (account._locked_until and account._locked_until > utcnow()))
    employee = Intern.for_portal_account(account.id) if valid else None
    if employee is None:
        end_employee_session()
        return None, None
    return account, employee


def _check_credentials(portal_id, password):
    """The account for these credentials, or raise PortalError with what to tell the person."""
    account = SsoAccount.by_portal_id(portal_id)
    if account is None:
        check_password_hash(_DUMMY_HASH, password or "")
        raise PortalError("That portal ID and password don't match.")
    now = utcnow()
    if account._locked_until and account._locked_until > now:
        raise PortalError("Too many wrong passwords. Try again in 15 minutes, or ask an admin for a new password.")
    if not check_password_hash(account._password_hash, password or ""):
        account._failed_attempts = (account._failed_attempts or 0) + 1
        if account._failed_attempts >= MAX_FAILURES:
            account._locked_until = now + timedelta(minutes=LOCK_MINUTES)
            account._failed_attempts = 0
        db.session.commit()
        AuditLog.record(account._user_id, "sso_portal_sign_in", False, ip_address=_client_ip())
        raise PortalError("That portal ID and password don't match.")
    return account


def _signed_in(account, user, *, remembered=False):
    """Record a successful portal sign-in, and put a staff account in the staff team."""
    if not remembered:
        account._failed_attempts = 0
        account._locked_until = None
    account._last_login_at = utcnow()
    db.session.commit()
    join_staff_team(user)


# ---------------------------------------------------------------------------
# Signing in once a day (the portal remembers this browser)
# ---------------------------------------------------------------------------

def _remember_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="flyby-sso-remember")


def _secure_cookie():
    """Mark the cookie Secure whenever the browser is on https (always, in production)."""
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        return True
    public = urlparse(_setting("PUBLIC_BACKEND_URL"))
    return public.scheme == "https" and bool(public.netloc) and request.host == public.netloc


def remember(response, account):
    """After a correct portal ID and password: this browser stays signed in for REMEMBER_HOURS."""
    token = _remember_serializer().dumps({"a": account.id, "h": _fingerprint(account)})
    response.set_cookie(REMEMBER_COOKIE, token, max_age=REMEMBER_HOURS * 3600, httponly=True,
                        secure=_secure_cookie(), samesite="Lax", path="/sso")
    return response


def forget(response):
    """Sign this browser out of the portal."""
    response.delete_cookie(REMEMBER_COOKIE, path="/sso", httponly=True, secure=_secure_cookie(), samesite="Lax")
    return response


def remembered_account():
    """
    The portal login this browser signed in with in the last REMEMBER_HOURS, or
    None. Ends early if the password changed (or was reset), the login was
    unlinked or is waiting for setup, or the account is locked.
    """
    token = request.cookies.get(REMEMBER_COOKIE)
    if not token:
        return None
    try:
        data = _remember_serializer().loads(token, max_age=REMEMBER_HOURS * 3600)
    except BadSignature:  # includes expired
        return None
    account = db.session.get(SsoAccount, data.get("a")) if isinstance(data, dict) else None
    if account is None or account._setup_pending:
        return None
    if not secrets.compare_digest(str(data.get("h") or ""), _fingerprint(account)):
        return None
    if account._locked_until and account._locked_until > utcnow():
        return None
    return account


# ---------------------------------------------------------------------------
# The staff team (the domain's company portal on Flyby)
# ---------------------------------------------------------------------------

def staff_team():
    """
    The company everyone with an @<domain> account belongs to: the one named in
    SSO_TEAM if set, else the active, verified company portal for the domain.
    """
    from model.company import Company
    query = Company.query.filter_by(_status="active")
    name = _setting("SSO_TEAM")
    if name:
        query = query.filter(db.func.lower(Company._name) == name.lower())
    else:
        # Verified portals have a join code; old auto-made domain workspaces don't.
        query = query.filter(db.func.lower(Company._domain) == domain(), Company._join_code.isnot(None))
    return query.order_by(Company._created_at).first()


def join_staff_team(user):
    """
    Put a Flyby staff account in the staff team as a member, the way joining
    with the code would. Someone already in a company (this one or another)
    is left exactly as they are, role included. Never stops a sign-in: returns
    the company joined, or None.
    """
    if user is None:
        return None
    try:
        company = staff_team()
        if company is None:
            return None
        profile = user.ensure_profile()
        if profile.company_id:
            return None
        from api.company_api import _set_membership
        from model.company import TravelPolicy
        _set_membership(profile, company, "member")
        db.session.commit()
        TravelPolicy.for_company(company.id)
        AuditLog.record(user.uuid, "company_joined", True, target_type="company", target_id=company.id,
                        method="staff_sign_in")
    except Exception as error:  # noqa: BLE001
        db.session.rollback()
        current_app.logger.warning("Couldn't add %s to the staff team: %s", getattr(user, "uuid", "?"), error)
        return None
    try:
        from api import notify
        notify.member_joined(company, user)
    except Exception:  # noqa: BLE001
        pass
    return company


# ---------------------------------------------------------------------------
# SAML
# ---------------------------------------------------------------------------

def _parser():
    from lxml import etree
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                           dtd_validation=False, huge_tree=False, remove_comments=True)


def parse_authn_request(encoded, deflated):
    """Google's AuthnRequest: its ID, where the answer goes, and who asked."""
    from lxml import etree
    if not encoded or len(encoded) > REQUEST_MAX_BYTES * 2:
        raise PortalError("This sign-in link is missing its request from Google.")
    try:
        raw = base64.b64decode(encoded)
        if deflated:
            inflater = zlib.decompressobj(-15)
            raw = inflater.decompress(raw, REQUEST_MAX_BYTES)
            if inflater.unconsumed_tail:
                raise PortalError("The request from Google was too large.")
        if b"<!DOCTYPE" in raw.upper():
            raise PortalError("The request from Google couldn't be read.")
        root = etree.fromstring(raw, _parser())
    except PortalError:
        raise
    except Exception:  # noqa: BLE001 — anything malformed is just unreadable
        raise PortalError("The request from Google couldn't be read.")
    if root.tag != f"{{{SAMLP}}}AuthnRequest":
        raise PortalError("The request from Google couldn't be read.")
    request_id = root.get("ID") or ""
    if not _ID.match(request_id):
        raise PortalError("The request from Google couldn't be read.")
    return {
        "id": request_id,
        "acs": (root.get("AssertionConsumerServiceURL") or "").strip(),
        "issuer": (root.findtext(f"{{{SAML}}}Issuer") or "").strip(),
        # Google wants the password typed again, whatever this browser remembers.
        "force": (root.get("ForceAuthn") or "").strip().lower() in ("true", "1"),
        # The account Google asked about, when it says.
        "subject": (root.findtext(f"{{{SAML}}}Subject/{{{SAML}}}NameID") or "").strip().lower(),
    }


def _instant(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def build_response(context, email, now=None):
    """A signed SAML Response (and signed Assertion) for this person, base64-encoded."""
    from lxml import etree
    from signxml import XMLSigner, XMLVerifier, methods

    key, cert = signing_material()
    now = now or datetime.now(timezone.utc)
    issuer = idp_entity_id()
    response_id, assertion_id = f"_{secrets.token_hex(20)}", f"_{secrets.token_hex(20)}"
    expires = _instant(now + timedelta(minutes=ASSERTION_MINUTES))
    nsmap = {"saml": SAML}

    assertion = etree.Element(f"{{{SAML}}}Assertion", nsmap=nsmap,
                              ID=assertion_id, Version="2.0", IssueInstant=_instant(now))
    etree.SubElement(assertion, f"{{{SAML}}}Issuer").text = issuer
    etree.SubElement(assertion, f"{{{DS}}}Signature", Id="placeholder", nsmap={"ds": DS})
    subject = etree.SubElement(assertion, f"{{{SAML}}}Subject")
    etree.SubElement(subject, f"{{{SAML}}}NameID", Format=EMAIL_FORMAT).text = email
    confirmation = etree.SubElement(subject, f"{{{SAML}}}SubjectConfirmation",
                                    Method="urn:oasis:names:tc:SAML:2.0:cm:bearer")
    etree.SubElement(confirmation, f"{{{SAML}}}SubjectConfirmationData",
                     InResponseTo=context["rid"], NotOnOrAfter=expires, Recipient=context["acs"])
    conditions = etree.SubElement(assertion, f"{{{SAML}}}Conditions",
                                  NotBefore=_instant(now - timedelta(minutes=1)), NotOnOrAfter=expires)
    restriction = etree.SubElement(conditions, f"{{{SAML}}}AudienceRestriction")
    etree.SubElement(restriction, f"{{{SAML}}}Audience").text = context["aud"]
    statement = etree.SubElement(assertion, f"{{{SAML}}}AuthnStatement",
                                 AuthnInstant=_instant(now), SessionIndex=assertion_id)
    authn_context = etree.SubElement(statement, f"{{{SAML}}}AuthnContext")
    etree.SubElement(authn_context, f"{{{SAML}}}AuthnContextClassRef").text = \
        "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"

    signer = XMLSigner(method=methods.enveloped, signature_algorithm="rsa-sha256", digest_algorithm="sha256",
                       c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#")
    signed_assertion = signer.sign(assertion, key=key, cert=cert, reference_uri=assertion_id)

    response = etree.Element(f"{{{SAMLP}}}Response", nsmap={"samlp": SAMLP, "saml": SAML},
                             ID=response_id, Version="2.0", IssueInstant=_instant(now),
                             Destination=context["acs"], InResponseTo=context["rid"])
    etree.SubElement(response, f"{{{SAML}}}Issuer").text = issuer
    etree.SubElement(response, f"{{{DS}}}Signature", Id="placeholder", nsmap={"ds": DS})
    status = etree.SubElement(response, f"{{{SAMLP}}}Status")
    etree.SubElement(status, f"{{{SAMLP}}}StatusCode", Value="urn:oasis:names:tc:SAML:2.0:status:Success")
    response.append(signed_assertion)
    signed_response = signer.sign(response, key=key, cert=cert, reference_uri=response_id)

    document = etree.tostring(signed_response)
    # Check our own work before Google does: both signatures must verify.
    XMLVerifier().verify(document, x509_cert=cert, expect_references=1)
    return base64.b64encode(document).decode()


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

_STYLE = """
:root{--navy:#141F38;--ink:#0F172A;--ink-2:#28354B;--muted:#6B7280;--line:#E3E8F0;--edge:#CBD3DF;
--cta:#5B8BD9;--cta-hover:#4A7BCB;--link:#2A5FCC;--bad:#DC2626;--bad-soft:#FEF2F2;--page:#EEF2F8}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;padding:40px 12px;background:var(--page);color:var(--ink);
font-family:"Plus Jakarta Sans",system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{width:min(540px,100%);margin:0 auto;background:#fff;border:1px solid var(--line);border-radius:16px;
overflow:hidden;box-shadow:0 18px 40px -24px rgba(15,23,42,.35)}
.bar{height:8px;background:linear-gradient(90deg,var(--navy),var(--cta))}
.body{padding:40px 54px 24px}
.logo{width:min(230px,62vw);margin:0 0 26px}
.logo img{display:block;width:100%;height:auto}
.inner{padding:0 0 0 6px}
.service{margin:0 0 26px;font-size:clamp(22px,6vw,28px);line-height:1.25;font-weight:500;color:var(--ink-2);letter-spacing:-.01em}
.service b{font-weight:800;color:var(--cta)}
h2{margin:0 0 10px;font-size:19px;font-weight:700;color:var(--ink)}
p{margin:0 0 16px;font-size:15px;line-height:1.55;color:var(--muted)}
.field{margin:0 0 16px}
input{display:block;width:100%;height:50px;padding:0 16px;font:inherit;font-size:17px;color:var(--ink);
background:#fff;border:1px solid var(--edge);border-radius:12px;transition:border-color .15s,box-shadow .15s}
input::placeholder{color:#7A8496}
input:focus{outline:none;border-color:var(--cta);box-shadow:0 0 0 3px rgba(91,139,217,.25)}
input.invalid,input:user-invalid{border-color:var(--bad)}
input.invalid::placeholder,input:user-invalid::placeholder{color:var(--bad)}
input.invalid:focus,input:user-invalid:focus{box-shadow:0 0 0 3px rgba(220,38,38,.18)}
.field-msg{display:none;margin:8px 0 0 16px;font-size:14px;color:var(--bad)}
.field-msg.show,input:user-invalid+.field-msg{display:block}
.actions{display:flex;align-items:center;gap:24px;margin:26px 0 0}
button{padding:13px 22px;font:inherit;font-size:15px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;
color:#fff;background:var(--cta);border:0;border-radius:12px;cursor:pointer;transition:background .15s}
button:hover{background:var(--cta-hover)}button:focus-visible{outline:3px solid var(--navy);outline-offset:2px}
a{color:var(--link)}a:focus-visible{outline:2px solid var(--cta);outline-offset:2px;border-radius:3px}
.help{font-size:14px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;text-underline-offset:3px}
.links{margin:32px 0 0;display:grid;gap:10px}
.links a{font-size:13px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;text-underline-offset:3px}
.linkbtn{justify-self:start;padding:0;font-size:13px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;
color:var(--link);background:none;border-radius:3px;text-decoration:underline;text-underline-offset:3px}
.linkbtn:hover{background:none;color:var(--link)}
.hint-below{margin:18px 0 0;font-size:13px}
.copy{margin:30px 0 0;padding-top:16px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
.err{margin:0 0 18px;padding:11px 14px;font-size:14px;color:var(--bad);background:var(--bad-soft);border:1px solid #FECACA;border-radius:10px}
.ok{margin:0 0 18px;padding:11px 14px;font-size:14px;color:#166534;background:#F0FDF4;border:1px solid #BBF7D0;border-radius:10px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.hint{margin:-6px 0 16px 16px;font-size:13px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink);letter-spacing:.02em}
@media (max-width:520px){body{padding:16px 10px}.body{padding:30px 22px 20px}.inner{padding:0}}
"""


def _page(title, body, nonce=None, status=200):
    script_src = f"'nonce-{nonce}'" if nonce else "'none'"
    year = datetime.now(timezone.utc).year
    html = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{escape(title)} · Flyby AI</title>'
            f'<link rel="icon" type="image/png" href="/static/assets/flyby-icon.png">'
            f'<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
            f'<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;700;800&display=swap">'
            f'<style>{_STYLE}</style></head><body><main><div class="bar"></div><div class="body">'
            f'<div class="logo"><img src="/static/assets/flyby-logo.png?v=3" alt="Flyby"></div><div class="inner">'
            f'<h1 class="service"><b>Flyby</b> Authentication Service</h1>{body}'
            f'<p class="copy">Copyright © {year} Flyby AI. All rights reserved.</p>'
            f'</div></div></main></body></html>')
    response = Response(html, status=status, mimetype="text/html")
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; img-src 'self' data:; "
        f"script-src {script_src}; form-action 'self' https://accounts.google.com https://www.google.com; "
        "frame-ancestors 'none'; base-uri 'none'")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _help_email():
    """Where HELP and FORGOT go: SSO_HELP_EMAIL, else the address Flyby sends mail from."""
    return _setting("SSO_HELP_EMAIL") or (current_app.config.get("MAIL_FROM") or "").strip()


def _field(name, placeholder, message, *, kind="text", autocomplete="", value="", invalid=False, extra=""):
    """One input in the portal's style, with the red "required" message under it."""
    label = placeholder.rstrip(":*")
    # Built outside the f-strings so this also runs on Python before 3.12.
    aria = ' aria-invalid="true"' if invalid else ""
    css = "invalid" if invalid else ""
    show = " show" if invalid else ""
    return (f'<div class="field"><label class="sr" for="{name}">{escape(label)}</label>'
            f'<input id="{name}" name="{name}" type="{kind}" placeholder="{escape(placeholder, quote=True)}" '
            f'autocomplete="{autocomplete}" value="{escape(value, quote=True)}" required '
            f'aria-describedby="{name}-msg"{aria} class="{css}" {extra}>'
            f'<div class="field-msg{show}" id="{name}-msg">{escape(message)}</div></div>')


def _back_to_saml(token):
    """This Google sign-in page again, for the same request from Google."""
    return "/sso/saml/resume?ctx=" + quote(token, safe="")


def _back_to_console(next_page=""):
    return "/sso/console" + (f"?next={quote(next_page, safe='/')}" if next_page else "")


def _safe_back(value):
    """Where "Back to sign in" may go: one of the portal's own sign-in pages, never anywhere else."""
    value = (value or "").strip()
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or "\\" in value:
        return ""
    if parsed.path == "/sso/console" or (parsed.path == "/sso/saml/resume" and parsed.query.startswith("ctx=")):
        return value
    return ""


def _login_page(context_token, error=None, status=200, missing=(), portal_id="",
                action="/sso/saml/login", intro=None, back=None):
    error_html = f'<div class="err" role="alert">{escape(error)}</div>' if error else ""
    # "Manage my portal password" remembers this page, so its "Back to sign in" returns here.
    if back is None and action == "/sso/saml/login":
        back = _back_to_saml(context_token)
    manage = "/sso/password" + (f"?back={quote(back, safe='')}" if back else "")
    intro_html = f"<p>{escape(intro)}</p>" if intro else ""
    help_email = _help_email()
    help_link = (f'<a class="help" href="mailto:{escape(help_email, quote=True)}?subject=Flyby%20sign-in%20portal">Help</a>'
                 if help_email else "")
    forgot = (f'<a href="mailto:{escape(help_email, quote=True)}?subject=Forgot%20my%20Flyby%20portal%20ID%20or%20password">'
              'Forgot portal ID or password?</a>' if help_email else "")
    body = (f'{intro_html}{error_html}<form method="post" action="{escape(action, quote=True)}" autocomplete="on" novalidate>'
            f'<input type="hidden" name="ctx" value="{escape(context_token, quote=True)}">'
            + _field("portal_id", "Portal ID:*", "Portal ID is a required field.", autocomplete="username",
                     value=portal_id, invalid="portal_id" in missing,
                     extra='autocapitalize="characters" spellcheck="false" autofocus')
            + _field("password", "Password:*", "Password is a required field.", kind="password",
                     autocomplete="current-password", invalid="password" in missing)
            + f'<div class="actions"><button type="submit">Sign in</button>{help_link}</div></form>'
            f'<div class="links">{forgot}<a href="{escape(manage, quote=True)}">Manage my portal password</a></div>')
    return _page("Sign in", body, status=status)


def _error_page(message, status=400):
    body = (f"<h2>Can't sign in here</h2><div class=\"err\" role=\"alert\">{escape(message)}</div>"
            "<p>Go back to Google and sign in with your email again. If this keeps happening, ask your Flyby admin.</p>")
    return _page("Can't sign in", body, status=status)


def _post_to_google(acs, saml_response, relay_state, as_email=None):
    nonce = secrets.token_urlsafe(16)
    relay = (f'<input type="hidden" name="RelayState" value="{escape(relay_state, quote=True)}">'
             if relay_state else "")
    who = f"<p>You're already signed in to the portal as <strong>{escape(as_email)}</strong>.</p>" if as_email else ""
    body = (f"<h2>Signing you in to Google…</h2>{who}<p>One moment.</p>"
            f'<form id="to-google" method="post" action="{escape(acs, quote=True)}">'
            f'<input type="hidden" name="SAMLResponse" value="{escape(saml_response, quote=True)}">{relay}'
            '<noscript><div class="actions"><button type="submit">Continue to Google</button></div></noscript></form>'
            f'<script nonce="{nonce}">document.getElementById("to-google").submit();</script>')
    return _page("Signing in", body, nonce=nonce)


def _remembered_user(account):
    """
    ``(ready, user)`` for a remembered login: whether it can answer Google (it
    has a Google account linked and still belongs to someone), and its website
    account. An employee's login has no website account (``user`` is None);
    it's theirs through the Employees page.
    """
    from model.user import User
    if not account._google_email:
        return False, None
    user = User.by_uuid(account._user_id) if account._user_id else None
    return (user is not None or Intern.for_portal_account(account.id) is not None), user


def _send_remembered(context, account, user):
    """Answer Google for the login this browser remembers."""
    _signed_in(account, user, remembered=True)
    saml_response = build_response(context, account._google_email)
    AuditLog.record(user.uuid if user else None, "sso_portal_sign_in", True, ip_address=_client_ip(),
                    google_email=account._google_email, remembered=True, portal_id=account._portal_id)
    return _post_to_google(context["acs"], saml_response, context.get("rs") or "", as_email=account._google_email)


def _choose_page(context_token, account):
    """This browser is signed in to the portal already: continue as that login, or use a different one."""
    body = ("<h2>Continue to Google?</h2>"
            "<p>This browser is signed in to the portal as "
            f'<strong class="mono">{escape(account._portal_id)}</strong> '
            f"({escape(account._google_email)}).</p>"
            '<form method="post" action="/sso/saml/continue">'
            f'<input type="hidden" name="ctx" value="{escape(context_token, quote=True)}">'
            '<div class="actions"><button type="submit" name="choice" value="continue" autofocus>Continue</button></div>'
            '<div class="links"><button type="submit" name="choice" value="other" class="linkbtn">'
            "Use a different login</button></div></form>"
            "<p class=\"hint-below\">Not you? Choose “Use a different login”, and this browser forgets that sign-in.</p>")
    return _page("Continue to Google", body)


def _serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="flyby-sso-portal")


def _client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() if forwarded else (request.remote_addr or "unknown")


def _https_ok():
    """Credentials only over HTTPS, except on this machine during development."""
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https":
        return True
    # Behind nginx, Flask sees plain http even though the browser used https.
    # A request for the public https address came through nginx, so it's fine.
    from urllib.parse import urlparse
    public = urlparse(_setting("PUBLIC_BACKEND_URL"))
    if public.scheme == "https" and public.netloc and request.host == public.netloc:
        return True
    return (request.host or "").split(":")[0] in ("localhost", "127.0.0.1")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@sso_portal.route("/saml", methods=["GET", "POST"])
def saml_sign_in():
    """Google's Sign-in page URL: read its request, then ask for portal credentials."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    values = request.values
    deflated = request.method == "GET"  # HTTP-Redirect binding deflates; HTTP-POST doesn't
    try:
        saml_request = parse_authn_request(values.get("SAMLRequest", ""), deflated)
    except PortalError as error:
        return _error_page(str(error))
    audience = _audience_for(saml_request["acs"], saml_request["issuer"])
    if not audience:
        current_app.logger.warning("SSO request for an ACS URL that isn't configured: %s", saml_request["acs"][:120])
        return _error_page("This sign-in request isn't from Google for "
                           f"{domain()}, or the portal isn't set up for it yet.")
    relay_state = (values.get("RelayState") or "")[:1024]
    context = {"rid": saml_request["id"], "acs": saml_request["acs"], "aud": audience, "rs": relay_state}
    token = _serializer().dumps(context)

    # Signed in on this browser in the last 12 hours. Google's request doesn't
    # say which account the person typed, so the remembered login never answers
    # by itself: they choose "Continue" or "Use a different login". (On a shared
    # computer, the next person would otherwise be sent to Google as the last.)
    account = None if saml_request["force"] else remembered_account()
    if account and saml_request["subject"] and saml_request["subject"] != (account._google_email or "").lower():
        account = None  # Google is asking about a different person
    if account:
        ready, user = _remembered_user(account)
        if ready:
            if saml_request["subject"]:
                # Google named this very person, so there's nothing to choose.
                return _send_remembered(context, account, user)
            return _choose_page(token, account)
    return _login_page(token)


@sso_portal.route("/saml/continue", methods=["POST"])
@limiter.limit("30 per minute; 200 per hour")
def saml_continue():
    """The choice on "Continue to Google?": go on as the remembered login, or sign in as someone else."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    token = request.form.get("ctx", "")
    try:
        context = _serializer().loads(token, max_age=CONTEXT_MAX_AGE)
    except BadSignature:
        return _error_page("This sign-in page expired. Go back to Google and sign in again.")
    if not _audience_for(context.get("acs", ""), context.get("aud", "")):
        return _error_page("This sign-in request isn't from Google for this domain.")
    if request.form.get("choice") == "continue":
        account = remembered_account()
        if account is not None:
            ready, user = _remembered_user(account)
            if ready:
                return _send_remembered(context, account, user)
        # The remembered sign-in ended meanwhile (expired, password changed): sign in as usual.
        return _login_page(token)
    # "Use a different login": this browser forgets the last one, and the form opens.
    return forget(_login_page(token))


@sso_portal.route("/saml/resume", methods=["GET"])
def saml_resume():
    """Back to the Google sign-in page (from "Manage my portal password"), for the same request from Google."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    token = request.args.get("ctx", "")
    try:
        context = _serializer().loads(token, max_age=CONTEXT_MAX_AGE)
    except BadSignature:
        return _error_page("This sign-in page expired. Go back to Google and sign in again.")
    if not _audience_for(context.get("acs", ""), context.get("aud", "")):
        return _error_page("This sign-in request isn't from Google for this domain.")
    return _login_page(token)


@sso_portal.route("/saml/login", methods=["POST"])
@limiter.limit("10 per minute; 60 per hour")
def saml_login():
    """Check portal credentials and send the person back to Google signed in."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    token = request.form.get("ctx", "")
    try:
        context = _serializer().loads(token, max_age=CONTEXT_MAX_AGE)
    except BadSignature:
        return _error_page("This sign-in page expired. Go back to Google and sign in again.")
    if not _audience_for(context.get("acs", ""), context.get("aud", "")):
        return _error_page("This sign-in request isn't from Google for this domain.")
    portal_id, password = request.form.get("portal_id", ""), request.form.get("password", "")
    missing = [name for name, value in (("portal_id", portal_id), ("password", password)) if not value.strip()]
    if missing:
        return _login_page(token, status=400, missing=missing, portal_id=portal_id.strip())
    try:
        account = _check_credentials(portal_id, password)
    except PortalError as error:
        return _login_page(token, str(error), status=401, portal_id=portal_id.strip())

    from model.user import User
    user = User.by_uuid(account._user_id)
    if user is None and Intern.for_portal_account(account.id) is None:
        return _login_page(token, "This portal login isn't linked to a Flyby account anymore. Ask your admin.", 403)
    if not account._google_email:
        return _login_page(token, "Your Flyby Google account isn't linked to this portal login yet. Your Flyby "
                                  "admin will email you when it's ready.", 403, portal_id=portal_id.strip())
    _signed_in(account, user)
    saml_response = build_response(context, account._google_email)
    AuditLog.record(user.uuid if user else None, "sso_portal_sign_in", True, ip_address=_client_ip(),
                    google_email=account._google_email, portal_id=account._portal_id)
    return remember(_post_to_google(context["acs"], saml_response, context.get("rs") or ""), account)


# ---------------------------------------------------------------------------
# The same portal login for the operations console (/users/table and the rest)
# ---------------------------------------------------------------------------
# The only way into the console. The portal ID and password sign in the Flyby
# account they're linked to, with the same lockout and rate limits as Google
# sign-in, and only if that account is a Flyby admin. Email + password and
# Google/Microsoft no longer open the console (see main.login and
# api/oauth_login.authorize). A first admin login, or one after a lockout, is
# made on the server with `python sso_admin.py link ...`.
#
# The same page signs employees in to their company profile (/me): a portal
# login on the Employees page that isn't a Flyby admin's goes there, and never
# to the console.

_CONSOLE_INTRO = ("Sign in with your portal ID and password. Employees go to their company profile; "
                  "Flyby admins go to the console.")
EMPLOYEE_HOME = "/me"


def _employee_home(account, user, *, remembered=False):
    """Sign an employee in to their company profile. Returns the redirect, or None if this
    login isn't on the Employees page."""
    from flask import redirect
    employee = Intern.for_portal_account(account.id)
    if employee is None:
        return None
    _signed_in(account, user, remembered=remembered)
    start_employee_session(account)
    AuditLog.record(user.uuid if user else None, "employee_portal_sign_in", True, ip_address=_client_ip(),
                    target_type="intern", target_id=employee.id, remembered=remembered)
    return redirect(EMPLOYEE_HOME)


def _console_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="flyby-sso-console")


def _safe_next(target):
    """A console page to return to: a path on this server only, never another site."""
    target = (target or "").strip()
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return ""


def _console_page(error=None, status=200, missing=(), portal_id="", next_page=""):
    next_page = _safe_next(next_page)
    token = _console_serializer().dumps({"n": next_page})
    return _login_page(token, error, status, missing, portal_id, action="/sso/console/login", intro=_CONSOLE_INTRO,
                       back=_back_to_console(next_page))


@sso_portal.route("/console", methods=["GET"])
def console_sign_in():
    """The portal sign-in page, for the operations console."""
    from flask import redirect, url_for
    from flask_login import login_user

    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    next_page = _safe_next(request.args.get("next", ""))
    # Signed in to the portal on this browser today: no second password.
    account = remembered_account()
    if account:
        from model.user import User
        user = User.by_uuid(account._user_id)
        if user is not None and user.is_admin():
            _signed_in(account, user, remembered=True)
            login_user(user)
            user.touch_login()
            AuditLog.record(user.uuid, "console_login", True, ip_address=_client_ip(), method="sso_portal",
                            remembered=True)
            return redirect(next_page or url_for("index"))
        home = _employee_home(account, user, remembered=True)
        if home is not None:
            return home
    return _console_page(next_page=next_page)


@sso_portal.route("/console/login", methods=["POST"])
@limiter.limit("10 per minute; 60 per hour")
def console_login():
    """Check portal credentials and sign the linked Flyby account in to the console."""
    from flask import redirect, url_for
    from flask_login import login_user

    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    try:
        context = _console_serializer().loads(request.form.get("ctx", ""), max_age=CONTEXT_MAX_AGE)
    except BadSignature:
        return _console_page("This sign-in page expired. Sign in again.", status=400)
    next_page = _safe_next(context.get("n"))
    portal_id, password = request.form.get("portal_id", ""), request.form.get("password", "")
    missing = [name for name, value in (("portal_id", portal_id), ("password", password)) if not value.strip()]
    if missing:
        return _console_page(status=400, missing=missing, portal_id=portal_id.strip(), next_page=next_page)
    try:
        account = _check_credentials(portal_id, password)
    except PortalError as error:
        return _console_page(str(error), status=401, portal_id=portal_id.strip(), next_page=next_page)

    from model.user import User
    user = User.by_uuid(account._user_id)
    if user is None or not user.is_admin():
        home = _employee_home(account, user)
        if home is not None:
            return remember(home, account)
    if user is None:
        return _console_page("This portal login isn't linked to a Flyby account anymore. Ask your admin.", 403,
                             next_page=next_page)
    if not user.is_admin():
        AuditLog.record(user.uuid, "console_login", False, ip_address=_client_ip(), method="sso_portal",
                        reason="not_admin")
        return _console_page("Only Flyby admins can open the console. Your portal login still works for Google.",
                             403, next_page=next_page)
    _signed_in(account, user)
    login_user(user)
    user.touch_login()
    AuditLog.record(user.uuid, "console_login", True, ip_address=_client_ip(), method="sso_portal")
    return remember(redirect(next_page or url_for("index")), account)


@sso_portal.route("/password", methods=["GET", "POST"])
@limiter.limit("10 per minute; 60 per hour", methods=["POST"])
def change_password():
    """Google's Change password URL: set a new portal password with the current one."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    message, done = None, False
    # The sign-in page this was opened from; with none, the console sign-in.
    back = _safe_back(request.values.get("back")) or _back_to_console()
    if request.method == "POST":
        new, confirm = request.form.get("new_password", ""), request.form.get("confirm_password", "")
        try:
            account = _check_credentials(request.form.get("portal_id", ""), request.form.get("password", ""))
            if len(new) < MIN_PASSWORD:
                raise PortalError(f"Choose a new password of at least {MIN_PASSWORD} characters.")
            if new != confirm:
                raise PortalError("The new passwords don't match.")
            if check_password_hash(account._password_hash, new):
                raise PortalError("Choose a password different from the current one.")
            account._password_hash = generate_password_hash(new)
            account._password_set_at = utcnow()
            db.session.commit()
            AuditLog.record(account._user_id, "sso_portal_password_changed", True, ip_address=_client_ip())
            done = True
        except PortalError as error:
            message = str(error)
    notice = ('<div class="ok" role="status">Password changed. Use it the next time you sign in.</div>'
              if done else (f'<div class="err" role="alert">{escape(message)}</div>' if message else ""))
    body = ("<h2>Manage my portal password</h2>"
            "<p>This is your portal password, for signing in to Google, your company profile and the Flyby "
            "console. It's not your Flyby website password.</p>"
            f'{notice}<form method="post" action="/sso/password">'
            f'<input type="hidden" name="back" value="{escape(back, quote=True)}">'
            + _field("portal_id", "Portal ID:*", "Portal ID is a required field.", autocomplete="username",
                     extra='autocapitalize="characters" spellcheck="false"')
            + _field("password", "Current password:*", "Current password is a required field.", kind="password",
                     autocomplete="current-password")
            + _field("new_password", f"New password ({MIN_PASSWORD}+ characters):*",
                     f"Use at least {MIN_PASSWORD} characters.", kind="password", autocomplete="new-password",
                     extra=f'minlength="{MIN_PASSWORD}"')
            + _field("confirm_password", "New password again:*", "Type the new password again.", kind="password",
                     autocomplete="new-password", extra=f'minlength="{MIN_PASSWORD}"')
            + '<div class="actions"><button type="submit">Change password</button></div></form>'
            f'<div class="links"><a href="{escape(back, quote=True)}">Back to sign in</a></div>')
    return _page("Change password", body, status=200 if not message else 400)


def _setup_form(token, google_email, console, error=None, missing=(), portal_id="", status=200):
    error_html = f'<div class="err" role="alert">{escape(error)}</div>' if error else ""
    where = "Google and the Flyby console" if console else "Google"
    body = ("<h2>Choose your portal login</h2>"
            f"<p>For <strong>{escape(google_email)}</strong>. You'll use this portal ID and password whenever you "
            f"sign in to {where} with that address. It's separate from your Flyby website password.</p>"
            f'{error_html}<form method="post" action="/sso/setup" novalidate>'
            f'<input type="hidden" name="t" value="{escape(token, quote=True)}">'
            + _field("portal_id", "Portal ID:*", "Choose a portal ID.", autocomplete="username",
                     value=portal_id, invalid="portal_id" in missing,
                     extra='autocapitalize="characters" spellcheck="false" autofocus minlength="4" maxlength="32"')
            + '<p class="hint">4 to 32 letters and numbers; dots, dashes and underscores are fine. '
              'Capitals don\'t matter.</p>'
            + _field("new_password", f"Password ({MIN_PASSWORD}+ characters):*",
                     f"Use at least {MIN_PASSWORD} characters.", kind="password", autocomplete="new-password",
                     invalid="new_password" in missing, extra=f'minlength="{MIN_PASSWORD}"')
            + _field("confirm_password", "Password again:*", "Type the password again.", kind="password",
                     autocomplete="new-password", invalid="confirm_password" in missing,
                     extra=f'minlength="{MIN_PASSWORD}"')
            + '<div class="actions"><button type="submit">Save</button></div></form>')
    return _page("Set up your portal login", body, status=status)


@sso_portal.route("/setup", methods=["GET", "POST"])
@limiter.limit("10 per minute; 60 per hour", methods=["POST"])
def setup_login():
    """The emailed link: the person chooses their own portal ID and password, once."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    token = request.values.get("t", "")
    try:
        account = _setup_account(token)
    except PortalError as error:
        body = (f"<h2>This link doesn't work anymore</h2><div class=\"err\" role=\"alert\">{escape(str(error))}</div>"
                "<p>If your portal login is already set up, sign in to Google with your work email as usual. "
                "You can change the password from <a href=\"/sso/password\">Manage my portal password</a>.</p>")
        return _page("Setup link", body, status=400)

    from model.user import User
    user = User.by_uuid(account._user_id)
    console = bool(user and user.is_admin())
    if request.method == "GET":
        return _setup_form(token, account._google_email, console)

    portal_id = request.form.get("portal_id", "")
    password, confirm = request.form.get("new_password", ""), request.form.get("confirm_password", "")
    missing = [name for name, value in (("portal_id", portal_id), ("new_password", password),
                                        ("confirm_password", confirm)) if not value.strip()]
    if missing:
        return _setup_form(token, account._google_email, console, missing=missing,
                           portal_id=portal_id.strip(), status=400)
    try:
        saved_id = complete_setup(account, portal_id, password, confirm)
    except PortalError as error:
        return _setup_form(token, account._google_email, console, str(error), portal_id=portal_id.strip(),
                           status=400)
    AuditLog.record(account._user_id, "sso_portal_setup_completed", True, ip_address=_client_ip(),
                    google_email=account._google_email)
    console_link = '<a href="/sso/console">Open the Flyby console</a>' if console else ""
    body = ("<h2>You're all set</h2>"
            '<div class="ok" role="status">Your portal login is ready.</div>'
            f'<p>Your portal ID is <strong class="mono">{escape(saved_id)}</strong>.</p>'
            f"<p>Next time you sign in to Google with {escape(account._google_email)}, Google brings you to the "
            "Flyby page: enter this portal ID and the password you just chose.</p>"
            f'<div class="links"><a href="https://accounts.google.com/">Go to Google sign-in</a>{console_link}</div>')
    return _page("Portal login ready", body)


def _claim_form(token, employee, error=None, missing=(), flyby_id="", portal_id="", status=200):
    error_html = f'<div class="err" role="alert">{escape(error)}</div>' if error else ""
    waiting = employee.portal_account()
    if waiting is not None and waiting._google_email:
        opens = (f"They open the console and your company profile, and sign you in to "
                 f"{escape(waiting._google_email)}." if waiting._user_id else
                 f"They open your company profile and sign you in to {escape(waiting._google_email)}.")
    else:
        opens = ("They open your company profile now, and your "
                 f"@{escape(domain())} Google account once Flyby sets it up.")
    body = ("<h2>Claim your portal login</h2>"
            f"<p>For <strong>{escape(employee._name)}</strong>. Enter the Flyby ID from your email, then choose "
            f"the portal ID and password you'll sign in with. {opens}</p>"
            f'{error_html}<form method="post" action="/sso/claim" novalidate>'
            f'<input type="hidden" name="t" value="{escape(token, quote=True)}">'
            + _field("flyby_id", "Flyby ID:*", "Enter your Flyby ID.", autocomplete="off", value=flyby_id,
                     invalid="flyby_id" in missing,
                     extra='inputmode="numeric" spellcheck="false" autofocus maxlength="12"')
            + '<p class="hint">The 8-digit number in your email from Flyby.</p>'
            + _field("portal_id", "Choose a portal ID:*", "Choose a portal ID.", autocomplete="username",
                     value=portal_id, invalid="portal_id" in missing,
                     extra='autocapitalize="characters" spellcheck="false" minlength="4" maxlength="32"')
            + '<p class="hint">4 to 32 letters and numbers; dots, dashes and underscores are fine. '
              'Capitals don\'t matter.</p>'
            + _field("new_password", f"Password ({MIN_PASSWORD}+ characters):*",
                     f"Use at least {MIN_PASSWORD} characters.", kind="password", autocomplete="new-password",
                     invalid="new_password" in missing, extra=f'minlength="{MIN_PASSWORD}"')
            + _field("confirm_password", "Password again:*", "Type the password again.", kind="password",
                     autocomplete="new-password", invalid="confirm_password" in missing,
                     extra=f'minlength="{MIN_PASSWORD}"')
            + '<div class="actions"><button type="submit">Claim</button></div></form>')
    return _page("Claim your portal login", body, status=status)


@sso_portal.route("/claim", methods=["GET", "POST"])
@limiter.limit("10 per minute; 60 per hour", methods=["POST"])
def claim_login():
    """The link the Employees page emails: claim a portal login with your Flyby ID, once."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    token = request.values.get("t", "")
    try:
        employee = _claim_employee(token)
    except AlreadyClaimed as error:
        body = (f"<h2>You're already set up</h2><div class=\"ok\" role=\"status\">{escape(str(error))}</div>"
                "<p>Sign in with your portal ID and password to open your company profile.</p>"
                '<div class="links"><a href="/sso/console">Sign in</a>'
                '<a href="/sso/password">Manage my portal password</a></div>')
        return _page("Already set up", body)
    except PortalError as error:
        body = (f"<h2>This link doesn't work anymore</h2><div class=\"err\" role=\"alert\">{escape(str(error))}</div>"
                "<p>Flyby links for claiming a portal login work for 7 days, and only the newest one works.</p>")
        return _page("Claim link", body, status=400)
    if request.method == "GET":
        return _claim_form(token, employee)

    flyby_id, portal_id = request.form.get("flyby_id", ""), request.form.get("portal_id", "")
    password, confirm = request.form.get("new_password", ""), request.form.get("confirm_password", "")
    missing = [name for name, value in (("flyby_id", flyby_id), ("portal_id", portal_id),
                                        ("new_password", password), ("confirm_password", confirm))
               if not value.strip()]
    if missing:
        return _claim_form(token, employee, missing=missing, flyby_id=flyby_id.strip(),
                           portal_id=portal_id.strip(), status=400)
    try:
        account = claim_portal_login(employee, flyby_id, portal_id, password, confirm)
    except PortalError as error:
        AuditLog.record(None, "employee_portal_claimed", False, ip_address=_client_ip(), target_type="intern",
                        target_id=employee.id, reason=str(error)[:120])
        return _claim_form(token, employee, str(error), flyby_id=flyby_id.strip(), portal_id=portal_id.strip(),
                           status=400)
    AuditLog.record(None, "employee_portal_claimed", True, ip_address=_client_ip(), target_type="intern",
                    target_id=employee.id, portal_id=account._portal_id)
    from model.user import User
    user = User.by_uuid(account._user_id) if account._user_id else None
    sign_in = f"{_base_url()}/sso/console"
    if user is not None:
        # An admin's login made earlier and finished here: it opens the console, as it always would have.
        _signed_in(account, user)
        google = (f"<p>Your Flyby Google account, <strong>{escape(account._google_email)}</strong>, is linked to it: "
                  "sign in to Google with this same portal ID and password.</p>") if account._google_email else ""
        body = ("<h2>You're all set</h2>"
                '<div class="ok" role="status">Your portal login is ready.</div>'
                f'<p>Your portal ID is <strong class="mono">{escape(account._portal_id)}</strong>. Sign in any time '
                f'at <a href="/sso/console">{escape(sign_in)}</a> with it and your password to open the console '
                "and your company profile.</p>" + google
                + '<div class="actions"><a class="help" href="/sso/console">Open the console</a></div>')
        return remember(_page("Portal login ready", body), account)
    _signed_in(account, None)
    start_employee_session(account)
    body = ("<h2>You're all set</h2>"
            '<div class="ok" role="status">Your portal login is ready.</div>'
            f'<p>Your portal ID is <strong class="mono">{escape(account._portal_id)}</strong>. Sign in any time '
            f'at <a href="/sso/console">{escape(sign_in)}</a> with it and your password to open your company '
            "profile: your information, your documents and your timesheet.</p>"
            f"<p>When your @{escape(domain())} Google account is ready, Flyby will email {escape(employee._email)}. "
            "You'll sign in to it with this same portal ID and password.</p>"
            f'<div class="actions"><a class="help" href="{EMPLOYEE_HOME}">Open my company profile</a></div>')
    return remember(_page("Portal login ready", body), account)


@sso_portal.route("/logout", methods=["GET"])
def signed_out():
    """Google's Sign-out page URL. Also signs this browser out of the portal."""
    return forget(_page("Signed out", "<h2>You're signed out</h2><p>You've signed out of your Google account "
                                      "and the Flyby portal on this browser. Sign in again from any Google page.</p>"
                                      '<div class="links"><a href="https://accounts.google.com/">'
                                      'Go to Google sign-in</a></div>'))


@sso_portal.route("/metadata", methods=["GET"])
def metadata():
    """IdP metadata for Google Admin (or anyone setting this up)."""
    _, cert = signing_material()
    sign_in = f"{_base_url()}/sso/saml"
    xml = (f'<?xml version="1.0" encoding="UTF-8"?>'
           f'<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID="{escape(idp_entity_id(), quote=True)}">'
           f'<md:IDPSSODescriptor WantAuthnRequestsSigned="false" protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">'
           f'<md:KeyDescriptor use="signing"><ds:KeyInfo xmlns:ds="{DS}"><ds:X509Data><ds:X509Certificate>'
           f'{_cert_body(cert)}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>'
           f'<md:NameIDFormat>{EMAIL_FORMAT}</md:NameIDFormat>'
           f'<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" Location="{escape(sign_in, quote=True)}"/>'
           f'<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" Location="{escape(sign_in, quote=True)}"/>'
           f'</md:IDPSSODescriptor></md:EntityDescriptor>')
    return Response(xml, mimetype="application/samlmetadata+xml")


@sso_portal.route("/certificate.pem", methods=["GET"])
def certificate():
    """The public certificate to upload in Google Admin. Public by design."""
    _, cert = signing_material()
    return Response(cert, mimetype="application/x-pem-file",
                    headers={"Content-Disposition": "attachment; filename=flyby-sso-certificate.pem"})
