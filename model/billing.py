"""
Flyby AI — company billing records.

When a company is billed by invoice (``api/company_billing.py``), a flight its
traveler books is paid from Flyby's Duffel balance and recorded here as a
``BillingCharge``. Charges are gathered into a ``BillingInvoice``, which is a
Stripe invoice sent to the company.

    charge   unbilled → invoiced (on an invoice) → back to unbilled if that
             invoice is voided in Stripe; or void (removed by a Flyby admin)
    invoice  sending → open → paid; also payment_failed, past_due, void, failed
             (failed: Stripe refused it, and its charges went back to unbilled)

Amounts are whole cents, so totals add up exactly. New tables only:
``db.create_all()`` makes them on startup and nothing existing is altered.
"""

from decimal import Decimal, InvalidOperation

from __init__ import db
from model.base import iso, new_uuid, utcnow


def to_cents(amount):
    """'174.46' or 174.46 -> 17446. None when it isn't a positive amount."""
    try:
        cents = int((Decimal(str(amount)) * 100).quantize(Decimal("1")))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return cents if cents > 0 else None


class BillingCharge(db.Model):
    __tablename__ = 'billing_charges'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _company_id = db.Column(db.String(36), nullable=False, index=True)
    _user_id = db.Column(db.String(36), nullable=False, index=True)   # who booked it
    _kind = db.Column(db.String(20), nullable=False, default="flight")
    _description = db.Column(db.String(255), nullable=False, default="")
    _traveler = db.Column(db.String(255), nullable=True)
    _travel_date = db.Column(db.String(10), nullable=True)            # YYYY-MM-DD
    _provider = db.Column(db.String(20), nullable=False, default="duffel")
    # The supplier's order id. Unique, so a booking can never be billed twice.
    _provider_ref = db.Column(db.String(64), nullable=False, unique=True)
    _booking_reference = db.Column(db.String(32), nullable=True)
    _amount_cents = db.Column(db.Integer, nullable=False)
    _currency = db.Column(db.String(3), nullable=False, default="USD")
    _status = db.Column(db.String(20), nullable=False, default="unbilled", index=True)
    _invoice_id = db.Column(db.String(36), nullable=True, index=True)
    _note = db.Column(db.String(255), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)

    def read(self):
        return {
            "id": self.id,
            "kind": self._kind,
            "description": self._description,
            "traveler": self._traveler,
            "travelDate": self._travel_date,
            "bookingReference": self._booking_reference,
            "amount": self._amount_cents / 100,
            "currency": self._currency,
            "status": self._status,
            "invoiceId": self._invoice_id,
            "note": self._note,
            "createdAt": iso(self._created_at),
        }


class BillingInvoice(db.Model):
    __tablename__ = 'billing_invoices'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _company_id = db.Column(db.String(36), nullable=False, index=True)
    # "2026-12" for a monthly invoice; "2026-12-06" when an admin invoiced early.
    _period = db.Column(db.String(10), nullable=False)
    _currency = db.Column(db.String(3), nullable=False, default="USD")
    _amount_cents = db.Column(db.Integer, nullable=False, default=0)
    _charge_count = db.Column(db.Integer, nullable=False, default=0)
    _status = db.Column(db.String(20), nullable=False, default="sending", index=True)
    _stripe_invoice_id = db.Column(db.String(64), nullable=True, unique=True)
    _number = db.Column(db.String(64), nullable=True)
    _hosted_url = db.Column(db.String(512), nullable=True)
    _pdf_url = db.Column(db.String(512), nullable=True)
    _due_date = db.Column(db.String(10), nullable=True)
    _error = db.Column(db.String(255), nullable=True)
    _created_by = db.Column(db.String(36), nullable=True)               # None: the monthly job
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _paid_at = db.Column(db.DateTime, nullable=True)
    _updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    def read(self):
        return {
            "id": self.id,
            "period": self._period,
            "amount": self._amount_cents / 100,
            "currency": self._currency,
            "charges": self._charge_count,
            "status": self._status,
            "number": self._number,
            "hostedUrl": self._hosted_url,
            "pdfUrl": self._pdf_url,
            "dueDate": self._due_date,
            "error": self._error,
            "createdAt": iso(self._created_at),
            "paidAt": iso(self._paid_at),
        }
