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

Flyby's revenue is a service fee on every booking (5% by default, see
``FLYBY_FEE_PERCENT``). Each charge keeps the fee and the rate it was booked
at, so a later rate change never rewrites an old booking. A charge is either

    paid_by "flyby"     Flyby paid the supplier (Duffel balance): the company
                        owes the booking's cost plus the fee
    paid_by "traveler"  the traveler paid the supplier on its own checkout
                        (RouteStack): the company owes only the fee

Amounts are whole cents, so totals add up exactly. The tables are made by
``db.create_all()``; ``ensureBillingColumns()`` adds the fee columns to tables
made before them, with values that leave old charges exactly as they were.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import inspect
from sqlalchemy import text as sql_text

from __init__ import db
from model.base import iso, new_uuid, utcnow


def to_cents(amount):
    """'174.46' or 174.46 -> 17446. None when it isn't a positive amount."""
    try:
        cents = int((Decimal(str(amount)) * 100).quantize(Decimal("1")))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return cents if cents > 0 else None


def fee_for(amount_cents, percent):
    """Flyby's fee in cents: 5% of 41230 -> 2062. Half a cent rounds up; never negative."""
    try:
        fee = (Decimal(int(amount_cents or 0)) * Decimal(str(percent or 0)) / 100)
        fee = int(fee.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return 0
    return max(fee, 0)


def percent_label(percent):
    """5.0 -> '5%', 4.5 -> '4.5%'."""
    try:
        return f"{float(percent):g}%"
    except (TypeError, ValueError):
        return "0%"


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
    # What the booking cost (the supplier's total), whoever paid it.
    _amount_cents = db.Column(db.Integer, nullable=False)
    _currency = db.Column(db.String(3), nullable=False, default="USD")
    # Flyby's service fee on this booking, and the rate it was charged at.
    _fee_cents = db.Column(db.Integer, nullable=False, default=0)
    _fee_percent = db.Column(db.Float, nullable=True)
    _paid_by = db.Column(db.String(16), nullable=False, default="flyby")
    _status = db.Column(db.String(20), nullable=False, default="unbilled", index=True)
    _invoice_id = db.Column(db.String(36), nullable=True, index=True)
    _note = db.Column(db.String(255), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)

    @property
    def billed_cost_cents(self):
        """The part of the booking's cost the company is invoiced for (none if the traveler paid it)."""
        return 0 if self._paid_by == "traveler" else (self._amount_cents or 0)

    @property
    def due_cents(self):
        """What this charge adds to the company's invoice: the cost Flyby paid, plus the fee."""
        return self.billed_cost_cents + (self._fee_cents or 0)

    def read(self):
        return {
            "id": self.id,
            "kind": self._kind,
            "description": self._description,
            "traveler": self._traveler,
            "travelDate": self._travel_date,
            "bookingReference": self._booking_reference,
            "amount": self._amount_cents / 100,
            "fee": (self._fee_cents or 0) / 100,
            "feePercent": self._fee_percent,
            "paidBy": self._paid_by or "flyby",
            "total": self.due_cents / 100,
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
    _amount_cents = db.Column(db.Integer, nullable=False, default=0)   # the invoice total, fees included
    _fee_cents = db.Column(db.Integer, nullable=False, default=0)      # of which Flyby's service fees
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
            "fee": (self._fee_cents or 0) / 100,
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


def ensureBillingColumns():
    """Add the fee columns to billing tables made before them (create_all never adds a column)."""
    added = {
        "billing_charges": {"_fee_cents": "INTEGER NOT NULL DEFAULT 0",
                            "_fee_percent": "FLOAT",
                            "_paid_by": "VARCHAR(16) NOT NULL DEFAULT 'flyby'"},
        "billing_invoices": {"_fee_cents": "INTEGER NOT NULL DEFAULT 0"},
    }
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())
    for table, columns in added.items():
        if table not in tables:
            continue  # create_all builds it with every column
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, sql_type in columns.items():
            if name not in existing:
                with db.engine.begin() as connection:
                    connection.execute(sql_text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
                print(f"Added column {table}.{name}")
