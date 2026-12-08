"""
Flyby AI — Stripe, for invoicing companies (see ``api/company_billing.py``).

Only what invoicing needs: a customer per company, and an invoice per bill with
one line per booking, finalized and emailed by Stripe. Plain HTTPS calls (no
Stripe library to install), authenticated with a restricted key that can only
write Customers and Invoices.

Every create call carries an idempotency key built from Flyby's own ids, so a
retry after a timeout can never make a second customer, invoice or line.

Webhooks are verified the way Stripe documents: the ``Stripe-Signature`` header
holds a timestamp and an HMAC-SHA256 of ``"{timestamp}.{body}"`` made with the
endpoint's signing secret. Old or unsigned events are refused.
"""

import hashlib
import hmac
import json
import logging
import time

import requests
from flask import current_app

logger = logging.getLogger(__name__)

TIMEOUT = 30
SIGNATURE_TOLERANCE = 5 * 60   # seconds, as Stripe recommends


class StripeError(Exception):
    def __init__(self, message, status=None, code=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def is_configured():
    return bool(current_app.config.get("STRIPE_SECRET_KEY"))


def mode():
    """'live', 'test', or None when there's no key."""
    key = current_app.config.get("STRIPE_SECRET_KEY") or ""
    if not key:
        return None
    return "live" if "_live_" in key else "test"


def _form(data, prefix=""):
    """Stripe's form encoding: {"metadata": {"a": 1}} -> [("metadata[a]", "1")]."""
    pairs = []
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else key
        if value is None:
            continue
        if isinstance(value, dict):
            pairs += _form(value, name)
        elif isinstance(value, bool):
            pairs.append((name, "true" if value else "false"))
        else:
            pairs.append((name, str(value)))
    return pairs


def _call(method, path, data=None, idempotency_key=None):
    if not is_configured():
        raise StripeError("Stripe isn't set up on this server.", code="not_configured")
    headers = {"Authorization": f"Bearer {current_app.config['STRIPE_SECRET_KEY']}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    url = f"{current_app.config.get('STRIPE_API_URL', 'https://api.stripe.com')}{path}"
    try:
        response = requests.request(method, url, data=_form(data or {}), headers=headers, timeout=TIMEOUT)
    except requests.RequestException as error:
        logger.warning("Stripe %s %s unreachable: %s", method, path, error)
        raise StripeError("Couldn't reach Stripe. Try again in a minute.", code="network_error")
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 300:
        err = body.get("error") or {}
        message = err.get("message") or f"Stripe answered HTTP {response.status_code}."
        logger.warning("Stripe %s %s -> %s: %s", method, path, response.status_code, message)
        raise StripeError(message, status=response.status_code, code=err.get("code") or err.get("type"))
    return body


def ensure_customer(company, name, email, customer_id=None):
    """The company's Stripe customer id: the saved one (email kept current), or a new customer."""
    if customer_id:
        try:
            _call("POST", f"/v1/customers/{customer_id}", {"email": email, "name": name})
            return customer_id
        except StripeError as error:
            if error.status != 404 and error.code != "resource_missing":
                raise
            # Deleted in Stripe (or made in the other mode): make a new one.
    created = _call("POST", "/v1/customers", {
        "name": name, "email": email,
        "description": "Flyby AI company billing",
        "metadata": {"flyby_company_id": company.id},
    }, idempotency_key=f"flyby-customer-{company.id}-{hashlib.sha256((email or '').encode()).hexdigest()[:12]}")
    return created["id"]


def send_invoice(*, customer_id, invoice_row, lines, days_until_due, description):
    """
    Create, fill, finalize and email a Stripe invoice. ``lines`` is a list of
    ``{id, amount_cents, currency, description}``. Returns the finalized invoice.

    If anything fails after the draft exists, the draft is deleted so nothing
    half-made is left in Stripe, and the error is raised.
    """
    invoice = _call("POST", "/v1/invoices", {
        "customer": customer_id,
        "collection_method": "send_invoice",
        "days_until_due": days_until_due,
        "auto_advance": False,
        "pending_invoice_items_behavior": "exclude",
        "description": description,
        "metadata": {"flyby_invoice_id": invoice_row.id, "flyby_company_id": invoice_row._company_id},
    }, idempotency_key=f"flyby-invoice-{invoice_row.id}")
    try:
        for line in lines:
            _call("POST", "/v1/invoiceitems", {
                "customer": customer_id,
                "invoice": invoice["id"],
                "amount": line["amount_cents"],
                "currency": line["currency"].lower(),
                "description": line["description"][:500],
                "metadata": {"flyby_charge_id": line["id"]},
            }, idempotency_key=f"flyby-line-{invoice_row.id}-{line['id']}")
        finalized = _call("POST", f"/v1/invoices/{invoice['id']}/finalize", {"auto_advance": False},
                          idempotency_key=f"flyby-finalize-{invoice_row.id}")
    except StripeError:
        try:
            _call("DELETE", f"/v1/invoices/{invoice['id']}")
        except StripeError:
            logger.warning("Couldn't delete the unfinished Stripe draft %s", invoice["id"])
        raise
    # Emailing is the last step: the invoice is real even if this fails, and
    # the company can be sent it again from Stripe.
    try:
        finalized = _call("POST", f"/v1/invoices/{invoice['id']}/send",
                          idempotency_key=f"flyby-send-{invoice_row.id}")
    except StripeError as error:
        logger.warning("Stripe invoice %s finalized but not emailed: %s", invoice["id"], error.message)
        finalized["_send_error"] = error.message
    return finalized


def verify_webhook(payload, signature_header, secret, now=None):
    """The event from a genuine Stripe webhook, or raise StripeError."""
    if not secret:
        raise StripeError("Webhook secret isn't set.", code="not_configured")
    parts = {}
    for item in (signature_header or "").split(","):
        key, _, value = item.strip().partition("=")
        parts.setdefault(key, []).append(value)
    try:
        timestamp = int((parts.get("t") or [""])[0])
    except ValueError:
        raise StripeError("Bad signature header.", code="bad_signature")
    signed = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, given) for given in parts.get("v1") or []):
        raise StripeError("Signature doesn't match.", code="bad_signature")
    if abs((now or time.time()) - timestamp) > SIGNATURE_TOLERANCE:
        raise StripeError("Event is too old.", code="stale")
    try:
        return json.loads(payload)
    except ValueError:
        raise StripeError("Event isn't JSON.", code="bad_payload")
