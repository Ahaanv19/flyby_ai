"""
Flyby AI — company billing: book without a card, bill the company monthly.

For a company Flyby invoices, its travelers book Duffel flights without a card:

1. Duffel takes the fare from **Flyby's Duffel balance** (money Flyby tops up
   by bank transfer in the Duffel dashboard).
2. The booking is recorded here as a charge against the company
   (``model.billing.BillingCharge``).
3. Charges become a **Stripe invoice** sent to the company's billing email:
   monthly on the 1st (``BILLING_AUTO_INVOICE``) or when a Flyby admin clicks
   Invoice now in the console. The company pays Stripe, and Stripe pays Flyby.
4. Stripe's webhook (``POST /api/billing/stripe/webhook``) marks invoices paid,
   failed, overdue or voided. A voided invoice's charges go back to unbilled.

Guard rails:
* Off unless ``COMPANY_BILLING_ENABLED`` is set AND a Flyby admin switched it on
  for that company in the console. Everyone else pays by card, as before.
* Only active, verified company portals, and only their members.
* A monthly limit per company (optional), checked before the airline is asked,
  on top of the per-booking cap (``DUFFEL_MAX_BOOKING_USD``).
* A booking can never be billed twice (unique supplier order id), and every
  Stripe call is idempotent.

Duffel flights only: hotels and United/Emirates are paid on RouteStack's
checkout, so they never touch the balance.
"""

import logging
from datetime import date, datetime, timedelta

from flask import Blueprint, current_app, g, jsonify, request

from __init__ import db
from api import stripe_billing
from api.jwt_authorize import token_required
from model.base import utcnow
from model.billing import BillingCharge, BillingInvoice, to_cents
from model.company import Company
from model.security import AuditLog

logger = logging.getLogger(__name__)

billing_api = Blueprint('billing_api', __name__, url_prefix='/api/billing')

DEFAULT_TERMS_DAYS = 15
OPEN_STATUSES = ("sending", "open", "paid", "payment_failed", "past_due", "uncollectible")
STUCK_SENDING = timedelta(minutes=15)


class BillingRefused(Exception):
    def __init__(self, message, code, status=402):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


# ---------------------------------------------------------------------------
# Settings (stored on the company, set by Flyby admins in the console)
# ---------------------------------------------------------------------------

def feature_on():
    return bool(current_app.config.get("COMPANY_BILLING_ENABLED"))


def billing_settings(company):
    raw = ((company._settings or {}).get("billing") or {}) if company else {}
    return {
        "enabled": bool(raw.get("enabled")),
        "email": raw.get("email") or "",
        "limitUsd": raw.get("limitUsd"),
        "termsDays": int(raw.get("termsDays") or DEFAULT_TERMS_DAYS),
        "stripeCustomerIds": dict(raw.get("stripeCustomerIds") or {}),
        "updatedAt": raw.get("updatedAt"),
        "updatedBy": raw.get("updatedBy"),
    }


def _store(company, billing):
    settings = dict(company._settings or {})
    settings["billing"] = billing
    company._settings = settings   # a new dict, so the JSON column is saved


def save_billing_settings(company, data, admin_uuid):
    """Validate and save what an admin entered. Returns an error message, or None."""
    import re
    current = billing_settings(company)
    enabled = bool(data.get("enabled"))
    email = (data.get("email") or "").strip().lower()
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return "Enter a valid billing email."
    if enabled and not email:
        return "Add the billing email the invoices go to before turning billing on."
    if enabled and company._status != "active":
        return "Only a verified, active company can be billed."
    limit = data.get("limitUsd")
    if limit in ("", None):
        limit = None
    else:
        try:
            limit = round(float(limit), 2)
        except (TypeError, ValueError):
            return "The monthly limit must be a number of dollars."
        if limit <= 0:
            return "The monthly limit must be more than $0, or blank for no limit."
    try:
        terms = int(data.get("termsDays") or DEFAULT_TERMS_DAYS)
    except (TypeError, ValueError):
        return "Days to pay must be a whole number."
    if not 1 <= terms <= 90:
        return "Days to pay must be between 1 and 90."
    _store(company, {
        **current, "enabled": enabled, "email": email, "limitUsd": limit, "termsDays": terms,
        "updatedAt": utcnow().isoformat() + "Z", "updatedBy": admin_uuid,
    })
    db.session.commit()
    return None


# ---------------------------------------------------------------------------
# Who books without a card
# ---------------------------------------------------------------------------

def billing_company(user):
    """The company this traveler's flights are billed to, or None (they pay by card)."""
    if not feature_on() or user is None:
        return None
    from api.company_api import _membership
    try:
        _, company, role = _membership(user)
    except Exception:  # noqa: BLE001 — never let billing break the booking page
        return None
    if company is None or not role or not billing_settings(company)["enabled"]:
        return None
    return company


def plan_for(user):
    """How this traveler pays for a Duffel flight, for the booking screen."""
    company = billing_company(user)
    if company is not None:
        settings = billing_settings(company)
        remaining = None
        if settings["limitUsd"]:
            remaining = max(0.0, round(settings["limitUsd"] - month_spend_cents(company.id) / 100, 2))
        return {"method": "company_billing", "company": company._name, "remainingUsd": remaining,
                "limitUsd": settings["limitUsd"]}
    if not current_app.config.get("DUFFEL_LIVE") and current_app.config.get("DUFFEL_PAYMENT_TYPE") == "balance":
        return {"method": "test_balance"}
    return {"method": "card"}


def month_spend_cents(company_id, now=None):
    """Everything billed to the company this calendar month (UTC), invoiced or not."""
    now = now or utcnow()
    start = datetime(now.year, now.month, 1)
    total = (db.session.query(db.func.coalesce(db.func.sum(BillingCharge._amount_cents), 0))
             .filter(BillingCharge._company_id == company_id, BillingCharge._status != "void",
                     BillingCharge._created_at >= start).scalar())
    return int(total or 0)


def check_limit(company, amount_cents):
    """Refuse a booking that would take the company past its monthly limit."""
    limit = billing_settings(company)["limitUsd"]
    if not limit or amount_cents is None:
        return
    spent = month_spend_cents(company.id)
    if spent + amount_cents > round(limit * 100):
        left = max(0, round(limit * 100) - spent) / 100
        raise BillingRefused(
            f"This flight is over {company._name}'s monthly travel limit: ${left:,.2f} of "
            f"${limit:,.0f} is left this month. Ask your company admin, or pick a cheaper flight.",
            "over_company_limit")


# ---------------------------------------------------------------------------
# Recording a booking
# ---------------------------------------------------------------------------

def _describe(order):
    """'American Airlines AA4 · LAX → JFK · Jan 5 → Jan 9' from a Duffel order."""
    slices = order.get("slices") or []
    parts = []
    try:
        first = (slices[0].get("segments") or [{}])[0]
        carrier = (first.get("marketing_carrier") or {})
        number = first.get("marketing_carrier_flight_number") or ""
        code = carrier.get("iata_code") or ""
        name = carrier.get("name") or (order.get("owner") or {}).get("name") or "Flight"
        parts.append(f"{name} {code}{number}".strip())
        route = [slices[0]["origin"]["iata_code"], slices[0]["destination"]["iata_code"]]
        parts.append(" → ".join(route) + (" (round trip)" if len(slices) > 1 else ""))
        dates = [s.get("segments", [{}])[0].get("departing_at", "")[:10] for s in slices]
        parts.append(" → ".join(d for d in dates if d))
    except (IndexError, KeyError, TypeError, AttributeError):
        parts = [(order.get("owner") or {}).get("name") or "Flight"]
    return " · ".join(p for p in parts if p)[:255]


def record_charge(company, user, order):
    """File a balance-paid booking against the company. Never raises: the ticket already exists."""
    try:
        order_id = order.get("id")
        if not order_id:
            raise ValueError("order has no id")
        existing = BillingCharge.query.filter_by(_provider_ref=order_id).first()
        if existing:
            return existing
        passengers = order.get("passengers") or []
        traveler = ", ".join(f"{p.get('given_name', '')} {p.get('family_name', '')}".strip() for p in passengers)
        slices = order.get("slices") or []
        travel_date = None
        try:
            travel_date = slices[0]["segments"][0]["departing_at"][:10]
        except (IndexError, KeyError, TypeError):
            pass
        charge = BillingCharge(
            _company_id=company.id, _user_id=user.uuid, _kind="flight", _description=_describe(order),
            _traveler=traveler[:255] or None, _travel_date=travel_date, _provider="duffel",
            _provider_ref=order_id, _booking_reference=order.get("booking_reference"),
            _amount_cents=to_cents(order.get("total_amount")) or 0,
            _currency=(order.get("total_currency") or "USD").upper()[:3])
        db.session.add(charge)
        db.session.commit()
        AuditLog.record(user.uuid, "company_billing_charge", True, target_type="company", target_id=company.id,
                        order_id=order_id, amount=charge._amount_cents, currency=charge._currency)
        return charge
    except Exception as error:  # noqa: BLE001
        db.session.rollback()
        # The ticket is issued and paid from the balance; losing the record would
        # mean never billing it. Shout, and keep enough in the audit log to add it.
        logger.error("COMPANY BILLING: couldn't record order %s for company %s: %s",
                     order.get("id"), getattr(company, "id", "?"), error)
        AuditLog.record(getattr(user, "uuid", None), "company_billing_charge", False,
                        target_type="company", target_id=getattr(company, "id", None),
                        order_id=order.get("id"), amount=order.get("total_amount"),
                        currency=order.get("total_currency"), error=str(error)[:200])
        return None


def remove_charge(company, charge_id, admin_uuid, note=""):
    """A Flyby admin takes an unbilled charge off the company's bill. Returns an error or None."""
    charge = BillingCharge.query.filter_by(id=charge_id, _company_id=company.id).first()
    if charge is None:
        return "No such charge."
    if charge._status != "unbilled":
        return "Only charges that aren't on an invoice yet can be removed. Void the invoice in Stripe first."
    charge._status = "void"
    charge._note = (note or "Removed by a Flyby admin")[:255]
    db.session.commit()
    AuditLog.record(admin_uuid, "company_billing_charge_removed", True, target_type="company",
                    target_id=company.id, charge_id=charge.id, amount=charge._amount_cents)
    return None


# ---------------------------------------------------------------------------
# Invoicing
# ---------------------------------------------------------------------------

def _period_label(period):
    try:
        if len(period) == 7:
            return datetime.strptime(period, "%Y-%m").strftime("%B %Y")
        return "through " + datetime.strptime(period, "%Y-%m-%d").strftime("%b %-d, %Y")
    except ValueError:
        return period


def _send(company, row, charges):
    """Send one invoice row to Stripe. Updates the row; returns an error message or None."""
    settings = billing_settings(company)
    stripe_mode = stripe_billing.mode()
    try:
        customer_id = stripe_billing.ensure_customer(
            company, company._name, settings["email"], settings["stripeCustomerIds"].get(stripe_mode))
        if settings["stripeCustomerIds"].get(stripe_mode) != customer_id:
            ids = {**settings["stripeCustomerIds"], stripe_mode: customer_id}
            _store(company, {**((company._settings or {}).get("billing") or {}), "stripeCustomerIds": ids})
            db.session.commit()
        lines = [{
            "id": c.id, "amount_cents": c._amount_cents, "currency": c._currency,
            "description": " · ".join(x for x in [c._description, c._traveler,
                                                   f"Ref {c._booking_reference}" if c._booking_reference else ""] if x),
        } for c in charges]
        invoice = stripe_billing.send_invoice(
            customer_id=customer_id, invoice_row=row, lines=lines, days_until_due=settings["termsDays"],
            description=f"Flyby travel for {company._name}, {_period_label(row._period)}")
    except stripe_billing.StripeError as error:
        row._status = "failed"
        row._error = error.message[:255]
        for charge in charges:          # back on the bill, to be sent again
            charge._status, charge._invoice_id = "unbilled", None
        db.session.commit()
        return error.message
    row._status = "open" if invoice.get("status") != "paid" else "paid"
    row._stripe_invoice_id = invoice.get("id")
    row._number = invoice.get("number")
    row._hosted_url = invoice.get("hosted_invoice_url")
    row._pdf_url = invoice.get("invoice_pdf")
    if invoice.get("due_date"):
        row._due_date = date.fromtimestamp(int(invoice["due_date"])).isoformat()
    row._error = (f"Created, but Stripe didn't email it: {invoice['_send_error']}"[:255]
                  if invoice.get("_send_error") else None)
    db.session.commit()
    return None


def invoice_company(company, period, before=None, admin_uuid=None):
    """
    Bill the company's unbilled charges (made before ``before``, if given): one
    invoice per currency. Returns ``(invoices, errors)``.
    """
    if not stripe_billing.is_configured():
        return [], ["Stripe isn't set up on this server yet (STRIPE_SECRET_KEY)."]
    if not billing_settings(company)["email"]:
        return [], [f"{company._name} has no billing email."]
    errors, rows = [], []

    # An invoice left half-sent (the server stopped mid-way) is finished first;
    # Stripe's idempotency keys make the retry safe.
    for stuck in BillingInvoice.query.filter_by(_company_id=company.id, _status="sending").all():
        if utcnow() - stuck._created_at >= STUCK_SENDING:
            charges = BillingCharge.query.filter_by(_invoice_id=stuck.id).all()
            problem = _send(company, stuck, charges)
            (errors.append(problem) if problem else rows.append(stuck))

    query = BillingCharge.query.filter_by(_company_id=company.id, _status="unbilled")
    if before is not None:
        query = query.filter(BillingCharge._created_at < before)
    charges = query.order_by(BillingCharge._created_at).all()
    by_currency = {}
    for charge in charges:
        by_currency.setdefault(charge._currency, []).append(charge)
    for currency, group in by_currency.items():
        row = BillingInvoice(_company_id=company.id, _period=period, _currency=currency,
                             _amount_cents=sum(c._amount_cents for c in group), _charge_count=len(group),
                             _status="sending", _created_by=admin_uuid)
        db.session.add(row)
        db.session.flush()
        for charge in group:   # claimed by this invoice before Stripe hears of it
            charge._status, charge._invoice_id = "invoiced", row.id
        db.session.commit()
        problem = _send(company, row, group)
        if problem:
            errors.append(problem)
        else:
            rows.append(row)
        AuditLog.record(admin_uuid or "system", "company_invoice_sent", problem is None, target_type="company",
                        target_id=company.id, invoice_id=row.id, amount=row._amount_cents, error=problem)
    return rows, errors


def run_monthly_invoicing(today=None):
    """On and after the 1st: send each billed company last month's invoice, once."""
    if not (feature_on() and current_app.config.get("BILLING_AUTO_INVOICE") and stripe_billing.is_configured()):
        return 0
    today = today or utcnow().date()
    this_month = datetime(today.year, today.month, 1)
    last = this_month - timedelta(days=1)
    period = f"{last.year}-{last.month:02d}"
    sent = 0
    for company in Company.query.filter_by(_status="active").all():
        if not billing_settings(company)["enabled"]:
            continue
        done = BillingInvoice.query.filter(BillingInvoice._company_id == company.id,
                                           BillingInvoice._period == period,
                                           BillingInvoice._status.in_(OPEN_STATUSES)).first()
        if done:
            continue
        rows, errors = invoice_company(company, period, before=this_month)
        sent += len(rows)
        for problem in errors:
            logger.warning("Monthly invoice for %s failed: %s", company._name, problem)
    return sent


# ---------------------------------------------------------------------------
# Summaries (console and the company's own admins)
# ---------------------------------------------------------------------------

def summary(company, charge_limit=25, invoice_limit=12):
    settings = billing_settings(company)
    unbilled = BillingCharge.query.filter_by(_company_id=company.id, _status="unbilled").all()
    recent = (BillingCharge.query.filter(BillingCharge._company_id == company.id, BillingCharge._status != "void")
              .order_by(BillingCharge._created_at.desc()).limit(charge_limit).all())
    invoices = (BillingInvoice.query.filter_by(_company_id=company.id)
                .order_by(BillingInvoice._created_at.desc()).limit(invoice_limit).all())
    outstanding = sum(i._amount_cents for i in BillingInvoice.query.filter(
        BillingInvoice._company_id == company.id,
        BillingInvoice._status.in_(("open", "payment_failed", "past_due"))).all())
    return {
        "available": feature_on(),
        "enabled": feature_on() and settings["enabled"],
        "switchedOn": settings["enabled"],
        "email": settings["email"],
        "limitUsd": settings["limitUsd"],
        "termsDays": settings["termsDays"],
        "monthSpend": month_spend_cents(company.id) / 100,
        "unbilled": {"amount": sum(c._amount_cents for c in unbilled) / 100, "count": len(unbilled),
                     "charges": [c.read() for c in sorted(unbilled, key=lambda c: c._created_at)]},
        "outstanding": outstanding / 100,
        "recentCharges": [c.read() for c in recent],
        "invoices": [i.read() for i in invoices],
        "stripe": stripe_billing.mode(),
        "autoInvoice": bool(current_app.config.get("BILLING_AUTO_INVOICE")),
    }


@billing_api.route('/company', methods=['GET'])
@token_required()
def company_billing():
    """The company's billing, for its own admins: what's been billed and the invoices."""
    from api.company_api import _membership
    _, company, role = _membership(g.current_user)
    if company is None or role != "admin":
        return jsonify({"error": "Only your company's admins can see billing.", "code": "not_company_admin"}), 403
    data = summary(company)
    data.pop("stripe", None)
    data.pop("autoInvoice", None)
    return jsonify({"company": company._name, **data}), 200


# ---------------------------------------------------------------------------
# Stripe webhook
# ---------------------------------------------------------------------------

_EVENT_STATUS = {
    "invoice.paid": "paid",
    "invoice.payment_failed": "payment_failed",
    "invoice.overdue": "past_due",
    "invoice.voided": "void",
    "invoice.marked_uncollectible": "uncollectible",
}


@billing_api.route('/stripe/webhook', methods=['POST'])
def stripe_webhook():
    """Stripe tells Flyby an invoice was paid, failed, went overdue or was voided."""
    payload = request.get_data() or b""
    try:
        event = stripe_billing.verify_webhook(payload, request.headers.get("Stripe-Signature"),
                                              current_app.config.get("STRIPE_WEBHOOK_SECRET"))
    except stripe_billing.StripeError as error:
        logger.warning("Stripe webhook refused: %s", error.message)
        return jsonify({"error": error.code}), 400
    status = _EVENT_STATUS.get(event.get("type"))
    obj = ((event.get("data") or {}).get("object") or {})
    if not status or obj.get("object") != "invoice":
        return jsonify({"received": True}), 200
    row = BillingInvoice.query.filter_by(_stripe_invoice_id=obj.get("id")).first()
    if row is None:
        flyby_id = (obj.get("metadata") or {}).get("flyby_invoice_id")
        row = db.session.get(BillingInvoice, flyby_id) if flyby_id else None
    if row is None:
        return jsonify({"received": True, "matched": False}), 200
    if row._status == "paid" and status != "void":
        return jsonify({"received": True}), 200   # late "failed"/"overdue" after paying changes nothing
    row._status = status
    if status == "paid":
        row._paid_at = utcnow()
    if status == "void":
        # Voided in Stripe: its bookings go back on the company's bill.
        for charge in BillingCharge.query.filter_by(_invoice_id=row.id, _status="invoiced").all():
            charge._status, charge._invoice_id = "unbilled", None
    db.session.commit()
    AuditLog.record("system", "company_invoice_" + status, True, target_type="company",
                    target_id=row._company_id, invoice_id=row.id, stripe_invoice=obj.get("id"))
    return jsonify({"received": True}), 200
