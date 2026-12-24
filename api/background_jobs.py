"""
Flyby AI — work that runs on its own schedule.

    weekly summary   Mondays from 8 AM in the traveler's time zone, to people
                     who turned on "Weekly summary" in Settings.
    flight changes   every 30 minutes, asks Duffel whether the airline changed
                     or cancelled an upcoming flight Flyby booked, and emails
                     the traveler once per change ("Flight disruptions"). When
                     the change means money is owed (a refund, EU261...), the
                     claim is saved and the same email says so (api/claims.py).
    flight status    every 30 minutes, with FLIGHTAWARE_API_KEY set: each booked
                     flight is looked up once, the day after it flew; a 3 h+
                     late landing or a cancellation becomes a claim.
    company invoices from the 1st of each month, sends each company Flyby bills
                     by invoice last month's Stripe invoice, once (only with
                     COMPANY_BILLING_ENABLED and BILLING_AUTO_INVOICE on; see
                     api/company_billing.py).
    portal reminders every 15 minutes (added by main.py with add_job): the
                     Friday timecard reminder, the Monday digest for the
                     approver and the photo reminder before a start date.

One thread per server process, started by the first request it serves (so the
dev server's file-watcher process never runs it). Every email is claimed in the
database before it's sent, so several processes can't send the same one twice.
Set FLYBY_DISABLE_JOBS=1 to turn the thread off.

Only real records are used: trips, expenses and Duffel's own change records.
Flights booked through RouteStack aren't watched: RouteStack has no change feed.
"""

import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

WEEKLY_EVERY = 15 * 60
CHANGES_EVERY = 30 * 60
BILLING_EVERY = 6 * 60 * 60
SUMMARY_DAYS_AHEAD = 14

_thread = None
_lock = threading.Lock()
_extra_jobs = []    # (name, every seconds, function) added by add_job()


def add_job(name, every, job):
    """Also run ``job`` every ``every`` seconds in the scheduler thread. main.py adds the company-profile
    reminders this way (they need its helpers), before the first request starts the thread."""
    if all(existing[0] != name for existing in _extra_jobs):
        _extra_jobs.append((name, every, job))


def init_app(app):
    """Start the scheduler with the first request this process serves."""
    @app.before_request
    def _start_background_jobs():
        _ensure_started(app)


def _ensure_started(app):
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    if os.environ.get("FLYBY_DISABLE_JOBS", "").lower() in ("1", "true", "yes") or app.config.get("TESTING"):
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, args=(app,), name="flyby-jobs", daemon=True)
        _thread.start()


def _loop(app):
    from __init__ import db
    from api.claims import check_landed_flights
    from api.company_billing import run_monthly_invoicing
    jobs = (("weekly", WEEKLY_EVERY, send_weekly_summaries),
            ("changes", CHANGES_EVERY, check_flight_changes),
            ("flight_status", CHANGES_EVERY, check_landed_flights),
            ("billing", BILLING_EVERY, run_monthly_invoicing), *_extra_jobs)
    last = {name: 0.0 for name, _every, _job in jobs}
    time.sleep(30)  # let the server finish starting
    while True:
        for name, every, job in jobs:
            if time.time() - last[name] < every:
                continue
            last[name] = time.time()
            try:
                with app.app_context():
                    job()
            except Exception:  # noqa: BLE001 — the scheduler must survive anything
                logger.exception("Background job %s failed", name)
            finally:
                try:
                    with app.app_context():
                        db.session.remove()
                except Exception:  # noqa: BLE001
                    pass
        time.sleep(60)


# ---------------------------------------------------------------------------
# Weekly summary
# ---------------------------------------------------------------------------

def _zone(name):
    try:
        return ZoneInfo(name) if name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _flight_state(flight):
    if not flight:
        return "no flight"
    label = " ".join(part for part in (flight.get("airline"), flight.get("flightNumber")) if part) or "flight"
    if flight.get("bookingReference"):
        return f"{label} booked"
    if flight.get("pendingCheckout"):
        return f"{label}, payment not confirmed"
    return f"{label}, not booked"


def _hotel_state(hotel):
    if not hotel or not hotel.get("name"):
        return None
    if hotel.get("reserved"):
        return f"{hotel['name']} reserved"
    if hotel.get("pendingCheckout"):
        return f"{hotel['name']}, payment not confirmed"
    return f"{hotel['name']}, not reserved"


def build_summary(user_uuid, today, now=None):
    """
    The traveler's next two weeks and last week's expenses, from their records.
    None when there's nothing to say, so no empty email goes out.
    """
    from model.expense import Expense
    from model.trip import Trip

    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    trips = (Trip.query
             .filter(Trip._user_id == user_uuid,
                     Trip._start_date >= today,
                     Trip._start_date <= today + timedelta(days=SUMMARY_DAYS_AHEAD),
                     Trip._status != "cancelled")
             .order_by(Trip._start_date).all())
    lines, unfinished = [], []
    for trip in trips:
        data = trip.read_client()
        flight, hotel = data.get("flight") or {}, data.get("hotel") or {}
        where = data.get("destination") or "Trip"
        start, end = trip._start_date, trip._end_date or trip._start_date
        if end == start:
            dates = f"{start:%b} {start.day}"
        elif end.month == start.month:
            dates = f"{start:%b} {start.day}–{end.day}"
        else:
            dates = f"{start:%b} {start.day} – {end:%b} {end.day}"
        lines.append({"dates": dates, "line": " · ".join(
            part for part in (where, _flight_state(flight), _hotel_state(hotel)) if part)})
        if flight.get("pendingCheckout") and not flight.get("bookingReference"):
            unfinished.append(f"Confirm the {flight.get('airline') or 'flight'} payment for {where}")
        elif data.get("status") == "draft" and not flight.get("bookingReference"):
            unfinished.append(f"Book the flight for {where}")
        if hotel.get("name") and not hotel.get("reserved"):
            unfinished.append(f"{'Confirm the payment for' if hotel.get('pendingCheckout') else 'Reserve'} "
                              f"{hotel['name']} for {where}")

    recent = Expense.query.filter(Expense._user_id == user_uuid,
                                  Expense._created_at >= now - timedelta(days=7)).all()
    expenses = {
        "count": len(recent),
        "total": round(sum(e._amount or 0 for e in recent), 2),
        "draft": sum(1 for e in recent if (e._status or "") in ("pending", "draft")),
    }
    if not lines and not expenses["count"]:
        return None
    return {"trips": lines, "unfinished": unfinished, "expenses": expenses}


def send_weekly_summaries(now=None):
    """Send this week's summary to everyone it's due for. Returns how many were sent."""
    from sqlalchemy import or_, update

    from __init__ import db
    from api import notify
    from model.user import Profile, User

    now = now or datetime.now(timezone.utc)
    naive_now = now.astimezone(timezone.utc).replace(tzinfo=None)
    cutoff = naive_now - timedelta(days=6)
    sent = 0
    for profile in Profile.query.filter_by(_notify_weekly_summary=True).all():
        local = now.astimezone(_zone(profile._timezone))
        if local.weekday() != 0 or local.hour < 8:
            continue
        if profile._weekly_summary_sent_at and profile._weekly_summary_sent_at >= cutoff:
            continue
        # Claim this week's summary first; another process that got here first wins.
        claimed = db.session.execute(
            update(Profile)
            .where(Profile.id == profile.id,
                   or_(Profile._weekly_summary_sent_at.is_(None), Profile._weekly_summary_sent_at < cutoff))
            .values(_weekly_summary_sent_at=naive_now)
        )
        db.session.commit()
        if claimed.rowcount != 1:
            continue
        user = User.query.filter_by(_uuid=profile._user_id).first()
        if not user:
            continue
        summary = build_summary(user.uuid, local.date(), naive_now)
        if summary and notify.weekly_summary(user, summary):
            sent += 1
    return sent


# ---------------------------------------------------------------------------
# Airline changes to flights Flyby booked (Duffel)
# ---------------------------------------------------------------------------

def _changes_for(order_id):
    """Duffel's airline-initiated changes for one order, or [] when it can't say."""
    from api.duffel import _headers, _request_with_retries, _url
    response = _request_with_retries(
        "GET", _url(f"/air/airline_initiated_changes?order_id={order_id}"),
        headers=_headers(), timeout=30,
    )
    if response is None or response.status_code >= 300:
        if response is not None:
            logger.info("Duffel change check for %s: HTTP %s", order_id, response.status_code)
        return []
    try:
        data = response.json().get("data") or []
    except ValueError:
        return []
    return [c for c in data if isinstance(c, dict) and c.get("id")]


def check_flight_changes(today=None):
    """Email travelers about airline changes to their upcoming Duffel bookings. Returns how many."""
    from sqlalchemy.exc import IntegrityError

    from __init__ import db
    from api import notify
    from api.duffel import is_configured
    from model.trip import FlightChangeNotice, Trip
    from model.user import User

    if not is_configured():
        return 0
    today = today or date.today()
    sent = 0
    trips = Trip.query.filter(Trip._start_date >= today, Trip._status != "cancelled").all()
    for trip in trips:
        flight = trip._flight_details or {}
        order_id = str(flight.get("orderId") or "")
        if not order_id.startswith("ord_"):
            continue  # not a Duffel booking
        for change in _changes_for(order_id):
            if db.session.get(FlightChangeNotice, change["id"]):
                continue
            db.session.add(FlightChangeNotice(id=change["id"], _user_id=trip._user_id, _trip_id=trip.client_id))
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()  # another process is reporting this one
                continue
            user = User.query.filter_by(_uuid=trip._user_id).first()
            # What the change entitles them to (a refund, EU261 compensation...).
            # Working it out can never stop the alert itself.
            claims = []
            try:
                from api.claims import claims_from_airline_change
                claims = claims_from_airline_change(trip, change)
            except Exception:  # noqa: BLE001
                logger.exception("Claims for change %s", change.get("id"))
            if not user:
                continue
            if claims:
                ok = notify.flight_changed_with_claims(
                    user, trip.read_client(), change, [{"summary": (c._result or {}).get("summary")} for c in claims])
                if ok:
                    for claim in claims:
                        claim._notified_at = datetime.utcnow()
                    db.session.commit()
            else:
                ok = notify.flight_changed(user, trip.read_client(), change)
            if ok:
                sent += 1
    return sent
