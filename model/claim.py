"""
Flyby AI — compensation claims, in ``compensation_claims``.

One row is one thing an airline owes a traveler for one disruption: a late or
cancelled flight, being bumped, a delayed or lost bag. Flyby finds most of them
itself (Duffel's airline-initiated changes, flight status after landing); the
traveler can also report one. ``api.claims_rules`` decides what's owed; this
row keeps the facts it decided from, the answer, and what happened next
(filed with the airline, paid, refused).

Statuses, in order:
    found      Flyby worked out that money is owed; nothing sent to the airline yet.
    filed      The claim went to the airline (the traveler submitted it, or Flyby got the refund).
    paid       The airline paid; ``_recovered`` says how much.
    denied     The airline refused. A follow-up or a complaint to the regulator can reopen it.
    closed     The traveler stopped pursuing it.
"""

from __init__ import db
from model.base import iso, new_uuid, utcnow

STATUSES = ("found", "filed", "paid", "denied", "closed")


class Claim(db.Model):
    __tablename__ = 'compensation_claims'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _user_id = db.Column(db.String(36), nullable=False, index=True)
    _company_id = db.Column(db.String(36), nullable=True, index=True)
    _trip_id = db.Column(db.String(64), nullable=True, index=True)
    # Automatic claims carry a key so the same disruption is never found twice
    # ("aic:<Duffel change id>:SAN-JFK", "status:<trip>:DL100:2026-12-05").
    _dedupe = db.Column(db.String(160), nullable=True, unique=True)
    _kind = db.Column(db.String(30), nullable=False)
    _source = db.Column(db.String(30), nullable=False, default="traveler")
    _status = db.Column(db.String(20), nullable=False, default="found", index=True)

    _airline = db.Column(db.String(120), nullable=True)
    _flight_number = db.Column(db.String(16), nullable=True)
    _flight_date = db.Column(db.String(10), nullable=True)
    _route = db.Column(db.String(16), nullable=True)

    _facts = db.Column(db.JSON, nullable=True)      # what claims_rules.evaluate was given
    _result = db.Column(db.JSON, nullable=True)     # what it answered
    _owed = db.Column(db.JSON, nullable=True)       # [{"amount", "currency"}], cash claimable now
    _recovered = db.Column(db.JSON, nullable=True)  # [{"amount", "currency"}], what the airline paid
    _refund = db.Column(db.JSON, nullable=True)     # a Duffel cancellation quote / confirmation
    _events = db.Column(db.JSON, nullable=True)     # [{"at", "type", "text"}]

    _airline_reference = db.Column(db.String(80), nullable=True)
    _filed_via = db.Column(db.String(30), nullable=True)
    _filed_at = db.Column(db.DateTime, nullable=True)
    _paid_at = db.Column(db.DateTime, nullable=True)
    _notified_at = db.Column(db.DateTime, nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
    _updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    def add_event(self, kind, text):
        events = list(self._events or [])
        events.append({"at": iso(utcnow()), "type": kind, "text": text})
        self._events = events

    def read(self):
        return {
            "id": self.id,
            "tripId": self._trip_id,
            "kind": self._kind,
            "source": self._source,
            "status": self._status,
            "airline": self._airline,
            "flightNumber": self._flight_number,
            "flightDate": self._flight_date,
            "route": self._route,
            "facts": self._facts or {},
            "result": self._result or {},
            "owed": self._owed or [],
            "recovered": self._recovered or [],
            "refund": self._refund,
            "events": self._events or [],
            "airlineReference": self._airline_reference,
            "filedVia": self._filed_via,
            "filedAt": iso(self._filed_at),
            "paidAt": iso(self._paid_at),
            "createdAt": iso(self._created_at),
            "updatedAt": iso(self._updated_at),
        }


class FlightStatusCheck(db.Model):
    """
    One flight Flyby already looked up after it landed, in ``flight_status_checks``,
    so each flight costs one flight-status query, ever.
    """
    __tablename__ = 'flight_status_checks'

    id = db.Column(db.String(120), primary_key=True)   # "<trip id>:<flight number>:<date>"
    _trip_id = db.Column(db.String(64), nullable=True, index=True)
    _result = db.Column(db.JSON, nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
