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
    GET      /sso/logout         signed-out page ("Sign-out page URL")
    GET      /sso/metadata       IdP metadata (entity ID, sign-in URL, certificate)
    GET      /sso/certificate.pem  the certificate to upload to Google Admin

Credentials are created by an admin in the user console (``/utable``): the
admin enters someone's @flybyai.net address, and Flyby generates their portal ID
and a strong password, shown once and stored only as a hash.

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
"""

import base64
import os
import re
import secrets
import zlib
from datetime import datetime, timedelta, timezone
from html import escape

from flask import Blueprint, Response, current_app, request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from __init__ import db
from model.base import utcnow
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


def link_account(user, google_email, admin_uuid=None):
    """Link a Google account to a Flyby user and generate their portal credentials. Returns (account, password)."""
    email = valid_google_email(google_email)
    if not email:
        raise PortalError(f"Enter an @{domain()} Google account address.")
    if SsoAccount.for_user(user.uuid):
        raise PortalError("This account already has a portal login. Use New password, or Unlink it first.")
    taken = SsoAccount.by_google_email(email)
    if taken:
        raise PortalError(f"{email} is already linked to another Flyby account.")
    password = new_password()
    account = SsoAccount(_user_id=user.uuid, _google_email=email, _portal_id=_new_portal_id(),
                         _password_hash=generate_password_hash(password), _created_by=admin_uuid)
    db.session.add(account)
    db.session.commit()
    return account, password


def reset_password(account):
    password = new_password()
    account._password_hash = generate_password_hash(password)
    account._password_set_at = utcnow()
    account._failed_attempts = 0
    account._locked_until = None
    db.session.commit()
    return password


def unlink_account(account):
    db.session.delete(account)
    db.session.commit()


def linked_user(google_email):
    """The Flyby user an admin linked this @flybyai.net Google account to, if any."""
    from model.user import User
    account = SsoAccount.by_google_email(google_email)
    return User.by_uuid(account._user_id) if account else None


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
:root{--ink:#0A1222;--muted:#56637A;--line:#E3E8F0;--blue:#2A5FCC;--bg:#F6F8FB;--bad:#B42318}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);
font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:var(--ink)}
main{width:min(420px,calc(100vw - 32px));background:#fff;border:1px solid var(--line);border-radius:16px;padding:32px}
.brand{font-weight:700;color:var(--blue);letter-spacing:-.01em;margin:0 0 20px}
h1{font-size:22px;line-height:1.25;margin:0 0 8px;letter-spacing:-.02em}
p{color:var(--muted);font-size:14px;line-height:1.55;margin:0 0 18px}
label{display:block;font-size:13px;font-weight:600;margin:14px 0 6px}
input{width:100%;font:inherit;font-size:15px;padding:11px 12px;border:1px solid var(--line);border-radius:10px;color:var(--ink)}
input:focus{outline:2px solid var(--blue);outline-offset:1px;border-color:transparent}
button{width:100%;margin-top:20px;font:inherit;font-weight:600;font-size:15px;padding:12px;border:0;border-radius:10px;
background:var(--blue);color:#fff;cursor:pointer}button:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.err{background:#FEF3F2;border:1px solid #FECDCA;color:var(--bad);border-radius:10px;padding:10px 12px;font-size:14px;margin:0 0 14px}
.ok{background:#ECFDF3;border:1px solid #ABEFC6;color:#067647;border-radius:10px;padding:10px 12px;font-size:14px;margin:0 0 14px}
.small{font-size:12px;margin:18px 0 0}a{color:var(--blue)}
"""


def _page(title, body, nonce=None, status=200):
    script_src = f"'nonce-{nonce}'" if nonce else "'none'"
    html = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{escape(title)} · Flyby AI</title>'
            f'<style>{_STYLE}</style></head><body><main><p class="brand">Flyby AI</p>{body}</main></body></html>')
    response = Response(html, status=status, mimetype="text/html")
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
        f"script-src {script_src}; form-action 'self' https://accounts.google.com https://www.google.com; "
        "frame-ancestors 'none'; base-uri 'none'")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _login_page(context_token, error=None, status=200):
    error_html = f'<div class="err" role="alert">{escape(error)}</div>' if error else ""
    body = (f"<h1>Sign in to your @{escape(domain())} Google account</h1>"
            "<p>Use the portal ID and password your Flyby admin gave you. They're separate from "
            "your Flyby website password.</p>"
            f'{error_html}<form method="post" action="/sso/saml/login" autocomplete="on">'
            f'<input type="hidden" name="ctx" value="{escape(context_token, quote=True)}">'
            '<label for="portal_id">Portal ID</label>'
            '<input id="portal_id" name="portal_id" autocomplete="username" autocapitalize="characters" '
            'spellcheck="false" placeholder="FLY-XXXX-XXXX" required autofocus>'
            '<label for="password">Password</label>'
            '<input id="password" name="password" type="password" autocomplete="current-password" required>'
            '<button type="submit">Sign in</button></form>'
            '<p class="small"><a href="/sso/password">Change your portal password</a></p>')
    return _page("Sign in", body, status=status)


def _error_page(message, status=400):
    body = (f"<h1>Can't sign in here</h1><div class=\"err\" role=\"alert\">{escape(message)}</div>"
            "<p>Go back to Google and sign in with your email again. If this keeps happening, ask your Flyby admin.</p>")
    return _page("Can't sign in", body, status=status)


def _post_to_google(acs, saml_response, relay_state):
    nonce = secrets.token_urlsafe(16)
    relay = (f'<input type="hidden" name="RelayState" value="{escape(relay_state, quote=True)}">'
             if relay_state else "")
    body = ("<h1>Signing you in to Google…</h1><p>One moment.</p>"
            f'<form id="to-google" method="post" action="{escape(acs, quote=True)}">'
            f'<input type="hidden" name="SAMLResponse" value="{escape(saml_response, quote=True)}">{relay}'
            '<noscript><button type="submit">Continue to Google</button></noscript></form>'
            f'<script nonce="{nonce}">document.getElementById("to-google").submit();</script>')
    return _page("Signing in", body, nonce=nonce)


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
    token = _serializer().dumps({"rid": saml_request["id"], "acs": saml_request["acs"],
                                 "aud": audience, "rs": relay_state})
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
    try:
        account = _check_credentials(request.form.get("portal_id", ""), request.form.get("password", ""))
    except PortalError as error:
        return _login_page(token, str(error), status=401)

    from model.user import User
    user = User.by_uuid(account._user_id)
    if user is None:
        return _login_page(token, "This portal login isn't linked to a Flyby account anymore. Ask your admin.", 403)
    account._failed_attempts = 0
    account._locked_until = None
    account._last_login_at = utcnow()
    db.session.commit()
    saml_response = build_response(context, account._google_email)
    AuditLog.record(user.uuid, "sso_portal_sign_in", True, ip_address=_client_ip(),
                    google_email=account._google_email)
    return _post_to_google(context["acs"], saml_response, context.get("rs") or "")


@sso_portal.route("/password", methods=["GET", "POST"])
@limiter.limit("10 per minute; 60 per hour", methods=["POST"])
def change_password():
    """Google's Change password URL: set a new portal password with the current one."""
    if not _https_ok():
        return _error_page("This page only works over a secure (https) connection.")
    message, done = None, False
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
    notice = ('<div class="ok" role="status">Password changed. Use it the next time Google sends you here.</div>'
              if done else (f'<div class="err" role="alert">{escape(message)}</div>' if message else ""))
    body = ("<h1>Change your portal password</h1>"
            "<p>This is the password for signing in to your Google account through Flyby, not your Flyby website password.</p>"
            f'{notice}<form method="post" action="/sso/password">'
            '<label for="portal_id">Portal ID</label>'
            '<input id="portal_id" name="portal_id" autocomplete="username" spellcheck="false" required>'
            '<label for="password">Current password</label>'
            '<input id="password" name="password" type="password" autocomplete="current-password" required>'
            f'<label for="new_password">New password (at least {MIN_PASSWORD} characters)</label>'
            f'<input id="new_password" name="new_password" type="password" autocomplete="new-password" minlength="{MIN_PASSWORD}" required>'
            '<label for="confirm_password">New password again</label>'
            f'<input id="confirm_password" name="confirm_password" type="password" autocomplete="new-password" minlength="{MIN_PASSWORD}" required>'
            '<button type="submit">Change password</button></form>')
    return _page("Change password", body, status=200 if not message else 400)


@sso_portal.route("/logout", methods=["GET"])
def signed_out():
    """Google's Sign-out page URL."""
    return _page("Signed out", "<h1>You're signed out</h1><p>You've signed out of your Google account. "
                               "Sign in again from any Google page.</p>"
                               '<p><a href="https://accounts.google.com/">Go to Google sign-in</a></p>')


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
