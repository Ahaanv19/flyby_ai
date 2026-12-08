"""
Flyby AI — feature API (``/api``).

These endpoints back the parts of the app that keep a whole collection in
memory and save it as a unit: trips, expenses, conversations, notifications,
itineraries, travel preferences and client companies.

Each collection supports the same two operations:

    GET  /api/<collection>    load everything the caller owns
    PUT  /api/<collection>    save the collection as it now stands

``PUT`` replaces the caller's collection: rows that are gone from the payload
are deleted, new ones are inserted, and the rest are updated in place. That
matches how the app already thinks about this data, and because the replace is
scoped to the signed-in user it can never touch anyone else's rows.

Objects are stored in the app's own shape (``read_client``/``apply_client``) so
nothing is lost in translation, while the columns underneath stay populated for
the reports and admin console.
"""

from datetime import timedelta

from flask import Blueprint, current_app, g, jsonify, request

from __init__ import db
from api import notify
from api.jwt_authorize import token_required
from model.base import new_uuid, utcnow
from model.chat import Chat
from model.expense import Expense
from model.notification import Notification
from model.preferences import ClientCompany, TravelPreference
from model.trip import Itinerary, Trip
from model.user import User

flyby_api = Blueprint('flyby_api', __name__, url_prefix='/api')


def _fail(message, status=400):
    return jsonify({"error": message}), status


def _payload_list(key):
    """Read a list from the request body, accepting a bare list or {key: [...]}."""
    body = request.get_json(silent=True)
    if isinstance(body, list):
        return body, None
    if isinstance(body, dict):
        rows = body.get(key)
        if isinstance(rows, list):
            return rows, None
        if rows is None:
            return [], None
    return None, "Expected a list of items."


def _sync_collection(model, rows, user_id, id_prefix=""):
    """
    Replace the caller's rows for ``model`` with ``rows``.

    Existing rows are updated in place (so created_at and any server-side
    columns survive), missing ones are deleted, and new ones are inserted.
    Everything is scoped to ``user_id``, and the whole sync is one transaction.
    Rows are matched by the id the app gave them (see ``RowMixin.client_id``).
    """
    existing = {row.client_id: row for row in model.query.filter_by(_user_id=user_id).all()}
    seen = set()

    for item in rows:
        if not isinstance(item, dict):
            continue
        row_id = str(item.get("id") or "").strip() or f"{id_prefix}{new_uuid()}"
        seen.add(row_id)

        row = existing.get(row_id)
        if row is None:
            row = model()
            row.id = model.storage_id(row_id, user_id)
            row._user_id = user_id
            db.session.add(row)
            existing[row_id] = row
        row.apply_client(item)

    for row_id, row in existing.items():
        if row_id not in seen:
            db.session.delete(row)

    db.session.commit()


def _collection_endpoint(model, key, id_prefix=""):
    """Build the GET/PUT pair for one collection."""

    def handler():
        user_id = g.user_id

        if request.method == 'GET':
            rows = model.query.filter_by(_user_id=user_id).all()
            return jsonify({key: [row.read_client() for row in rows]}), 200

        rows, error = _payload_list(key)
        if error:
            return _fail(error)
        try:
            _sync_collection(model, rows, user_id, id_prefix)
        except Exception as err:  # noqa: BLE001
            db.session.rollback()
            return _fail(f"Could not save {key}: {err}", 500)

        saved = model.query.filter_by(_user_id=user_id).all()
        return jsonify({key: [row.read_client() for row in saved]}), 200

    return handler


# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------

def _trip_snapshot(user_id):
    """Each of the caller's trips by the app's id: status, and whether it existed."""
    return {row.client_id: row._status for row in Trip.query.filter_by(_user_id=user_id).all()}


def _announce_trip_changes(user, before):
    """
    Email about what a save changed: a flight booked elsewhere that was just
    added, or a trip that was just cancelled.

    Decided from what the save actually changed on the server, not from the
    app saying so. A trip only counts as "just added" if it was confirmed in the
    last few minutes — an old browser re-uploading trips it already had must not
    announce them again.
    """
    try:
        from datetime import datetime, timedelta
        recent = (datetime.utcnow() - timedelta(minutes=15)).isoformat()
        for row in Trip.query.filter_by(_user_id=user.uuid).all():
            trip = row.read_client()
            was = before.get(row.client_id)
            if was is None:
                # When the app recorded the booking (UTC), not when the row
                # was inserted — a re-upload inserts a new row for an old trip.
                confirmed = str(trip.get("confirmedAt") or "")[:19]
                flight = trip.get("flight") or {}
                if (row._status == "confirmed" and flight.get("bookedVia")
                        and flight.get("bookingReference") and confirmed >= recent[:19]):
                    notify.trip_added(user, trip)
            elif was != "cancelled" and row._status == "cancelled":
                notify.trip_cancelled(user, trip)
    except Exception as error:  # noqa: BLE001 — an email must never fail a save
        current_app.logger.warning("Trip change emails skipped: %s", error)


def _trips_seeded(user, has_trips=False):
    """
    Whether this account has already had trips: the sample trip it starts with,
    or its own. The app adds the sample trip only when this is False, so a
    traveler who deletes every trip keeps an empty list instead of getting the
    sample back on the next load. An account that has trips counts as seeded.
    """
    try:
        profile = user.ensure_profile() if user else None
        if profile is None:
            return has_trips
        if profile._trips_seeded_at is None and has_trips:
            profile._trips_seeded_at = utcnow()
            db.session.commit()
        return profile._trips_seeded_at is not None
    except Exception as error:  # noqa: BLE001 — never fail a load over this
        db.session.rollback()
        current_app.logger.warning("Trip seed flag unavailable: %s", error)
        return has_trips


@flyby_api.route('/trips', methods=['GET', 'PUT'])
@token_required()
def trips():
    """Load or save the caller's trips."""
    if request.method != 'PUT':
        rows = Trip.query.filter_by(_user_id=g.user_id).all()
        return jsonify({
            "trips": [row.read_client() for row in rows],
            "seeded": _trips_seeded(g.current_user, bool(rows)),
        }), 200
    before = _trip_snapshot(g.user_id)
    response = _collection_endpoint(Trip, "trips", "trip_")()
    status = response[1] if isinstance(response, tuple) else getattr(response, "status_code", 200)
    if status == 200:
        # Any save, even of an empty list, means the account has had its trips.
        _trips_seeded(g.current_user, True)
        _announce_trip_changes(g.current_user, before)
    return response


@flyby_api.route('/expenses', methods=['GET', 'PUT'])
@token_required()
def expenses():
    """Load or save the caller's expenses."""
    return _collection_endpoint(Expense, "expenses", "exp_")()


@flyby_api.route('/chats', methods=['GET', 'PUT'])
@token_required()
def chats():
    """Load or save the caller's conversations."""
    return _collection_endpoint(Chat, "chats", "chat_")()


@flyby_api.route('/notifications', methods=['GET', 'PUT'])
@token_required()
def notifications():
    """Load or save the caller's notifications."""
    return _collection_endpoint(Notification, "notifications", "notif_")()


# The made-up client companies the app used to put in every new account. They
# are removed wherever they're still untouched: same name, no notes, and no trip
# linked to them. Anything a traveler renamed, annotated or used stays.
_SAMPLE_CLIENTS = {
    "co_acme": "Acme Corp", "co_globex": "Globex Inc.", "co_initech": "Initech",
    "co_umbrella": "Umbrella Health", "co_stark": "Stark Industries",
}


def _linked_client_ids(user_id):
    linked = set()
    for trip in Trip.query.filter_by(_user_id=user_id).all():
        company_id = (getattr(trip, "_client_data", None) or {}).get("clientCompanyId")
        if company_id:
            linked.add(str(company_id))
    return linked


def _unused_sample(client_id, name, notes, linked):
    return (_SAMPLE_CLIENTS.get(client_id) == (name or "").strip()
            and not (notes or "").strip() and client_id not in linked)


@flyby_api.route('/client-companies', methods=['GET', 'PUT'])
@token_required()
def client_companies():
    """Load or save the caller's client company list."""
    user_id = g.user_id

    if request.method == 'GET':
        rows = ClientCompany.query.filter_by(_user_id=user_id).all()
        linked = _linked_client_ids(user_id) if any(r.client_id in _SAMPLE_CLIENTS for r in rows) else set()
        kept = []
        for row in rows:
            if _unused_sample(row.client_id, row._name, row._notes, linked):
                db.session.delete(row)
            else:
                kept.append(row)
        if len(kept) != len(rows):
            db.session.commit()
        return jsonify({"companies": [row.read_client() for row in kept]}), 200

    rows, error = _payload_list("companies")
    if error:
        return _fail(error)

    try:
        existing = {row.client_id: row for row in ClientCompany.query.filter_by(_user_id=user_id).all()}
        linked = _linked_client_ids(user_id)
        seen = set()
        for item in rows:
            if not isinstance(item, dict):
                continue
            row_id = str(item.get("id") or "").strip() or f"co_{new_uuid()}"
            # An old copy of the list (a browser cache) may still carry the
            # made-up samples; they aren't saved back.
            if _unused_sample(row_id, item.get("name"), item.get("notes"), linked):
                continue
            seen.add(row_id)
            row = existing.get(row_id)
            if row is None:
                # Every account starts with the same sample companies ("co_acme",
                # …), so the id may already belong to someone else.
                row = ClientCompany(id=ClientCompany.storage_id(row_id, user_id), _user_id=user_id)
                db.session.add(row)
                existing[row_id] = row
            row._name = item.get("name") or row._name or ""
            row._industry = item.get("industry")
            row._notes = item.get("notes")
        for row_id, row in existing.items():
            if row_id not in seen:
                db.session.delete(row)
        db.session.commit()
    except Exception as err:  # noqa: BLE001
        db.session.rollback()
        return _fail(f"Could not save companies: {err}", 500)

    saved = ClientCompany.query.filter_by(_user_id=user_id).all()
    return jsonify({"companies": [row.read_client() for row in saved]}), 200


# ---------------------------------------------------------------------------
# Itineraries — keyed by trip rather than a flat list
# ---------------------------------------------------------------------------

@flyby_api.route('/itineraries', methods=['GET', 'PUT'])
@token_required()
def itineraries():
    """
    Load or save every itinerary the caller owns, keyed by trip id.

    The editor works with one itinerary at a time but stores them together, so
    the payload is a ``{tripId: itinerary}`` map.
    """
    user_id = g.user_id

    if request.method == 'GET':
        rows = Itinerary.query.filter_by(_user_id=user_id).all()
        return jsonify({"itineraries": {row._trip_id: row._data for row in rows if row._trip_id}}), 200

    body = request.get_json(silent=True) or {}
    payload = body.get("itineraries", body)
    if not isinstance(payload, dict):
        return _fail("Expected a map of trip id to itinerary.")

    try:
        existing = {row._trip_id: row for row in Itinerary.query.filter_by(_user_id=user_id).all()}
        for trip_id, data in payload.items():
            row = existing.get(trip_id)
            if row is None:
                row = Itinerary(id=new_uuid(), _user_id=user_id, _trip_id=trip_id)
                db.session.add(row)
            row._data = data
            row._updated_at = utcnow()
        for trip_id, row in existing.items():
            if trip_id not in payload:
                db.session.delete(row)
        db.session.commit()
    except Exception as err:  # noqa: BLE001
        db.session.rollback()
        return _fail(f"Could not save itineraries: {err}", 500)

    rows = Itinerary.query.filter_by(_user_id=user_id).all()
    return jsonify({"itineraries": {row._trip_id: row._data for row in rows if row._trip_id}}), 200


# ---------------------------------------------------------------------------
# Learned travel preferences
# ---------------------------------------------------------------------------

@flyby_api.route('/preferences', methods=['GET', 'PUT'])
@token_required()
def preferences():
    """
    Load or save the caller's travel preferences.

    Explicit choices map onto real columns; the behavioural counters the app
    learns from ride along in ``learning_data``.
    """
    prefs = TravelPreference.for_user(g.user_id)
    if prefs is None:
        return _fail("Could not load preferences.", 500)

    if request.method == 'PUT':
        body = request.get_json(silent=True) or {}
        data = body.get("preferences", body)
        if not isinstance(data, dict):
            return _fail("Expected a preferences object.")

        # Only what the app learns is written here. Every explicit choice (seat,
        # meal, layovers, cost sensitivity, airlines, hotel brands) has a single
        # writer: Settings, through /travel_preferences. This endpoint is the
        # learning hook's, which saves its whole document after every booking,
        # so writing those fields here put its built-in defaults straight over
        # what the traveler chose ("high" cost sensitivity became "balanced").
        # They're still returned below.
        if "learning" in data and isinstance(data["learning"], dict):
            prefs._learning_data = data["learning"]

        prefs._updated_at = utcnow()
        if prefs.save() is None:
            return _fail("Could not save preferences.", 500)

    return jsonify({"preferences": _preferences_client(prefs)}), 200


def _preferences_client(prefs):
    """Render preferences in the shape the app's preference hook expects."""
    return {
        "prefersEarlyFlights": bool((prefs._learning_data or {}).get("prefersEarlyFlights", False)),
        "avoidsLayovers": bool(prefs._avoid_layovers),
        "costSensitive": prefs._cost_sensitivity == "cost_sensitive",
        "flexibleTraveler": bool((prefs._learning_data or {}).get("flexibleTraveler", False)),
        "preferredAirlines": prefs._preferred_airlines or [],
        "preferredHotelBrands": prefs._preferred_hotel_brands or [],
        "preferredSeatType": prefs._preferred_seat or "any",
        "preferredClass": prefs._preferred_class or "economy",
        "budgetPerDay": prefs._budget_threshold_per_day or 0,
        "dietaryRestrictions": prefs._dietary_restrictions,
        "learning": prefs._learning_data or {},
        "lastUpdated": prefs.read()["updated_at"],
    }


# ---------------------------------------------------------------------------
# Team + health
# ---------------------------------------------------------------------------

@flyby_api.route('/team', methods=['GET'])
@token_required()
def team():
    """
    List the people in the caller's workspace and where each is traveling.

    The Team view's whole purpose is "see where colleagues are traveling," so
    each member is returned with their soonest current-or-upcoming trip: where,
    when, the flight and hotel on it, and the flight's status when Flyby knows
    it. Company admins (and each person, for their own trip) also get what has
    been spent on the trip and whether it's within the company's travel policy.
    Contact details are never exposed.
    """
    from datetime import date

    profile = g.current_user.profile
    company_id = profile.company_id if profile else None
    if not company_id:
        return jsonify({"members": []}), 200

    from model.company import TravelPolicy
    from model.user import Profile as ProfileModel
    from model.trip import Trip

    today = date.today()
    viewer_is_admin = getattr(profile, "_company_role", None) == "admin"
    # Read the policy without creating one: TravelPolicy.for_company's defaults
    # are what the planner checks against when the company never set its own.
    policy = TravelPolicy.query.filter_by(_company_id=company_id).first()
    rows = ProfileModel.query.filter_by(_company_id=company_id).all()
    from model.company import Company
    company = db.session.get(Company, company_id)

    members = []
    for row in rows:
        # The member's next trip that hasn't ended yet (active or upcoming).
        trip = (
            Trip.query
            .filter_by(_user_id=row.user_id)
            .filter(Trip._end_date >= today)
            .filter(Trip._status != "cancelled")
            .order_by(Trip._start_date.asc())
            .first()
        )
        trip_data = None
        if trip and trip._destination:
            trip_data = {
                "destination": trip._destination,
                "startDate": trip._start_date.isoformat() if trip._start_date else None,
                "endDate": trip._end_date.isoformat() if trip._end_date else None,
            }
            trip_data.update(_team_trip_details(trip, today))
            if viewer_is_admin or row.user_id == g.user_id:
                trip_data["spend"] = _team_trip_spend(trip, policy)
                trip_data["policy"] = _team_trip_policy(trip, policy)

        # Derive a team label from the job title (e.g. "Sales Director" -> "Sales").
        title = row.job_title or ""
        team_label = _team_from_title(title)

        # Where they'll be over the next three months, for the teammate calendar.
        upcoming = (
            Trip.query
            .filter_by(_user_id=row.user_id)
            .filter(Trip._end_date >= today, Trip._start_date <= today + timedelta(days=92))
            .filter(Trip._status != "cancelled")
            .order_by(Trip._start_date.asc())
            .limit(12)
            .all()
        )

        members.append({
            "id": row.user_id,
            "name": row.full_name or row.email.split("@")[0],
            "role": row.job_title or "Team member",
            "team": team_label,
            "avatar": row.avatar_url,
            "isSelf": row.user_id == g.user_id,
            "timezone": row._timezone or None,
            "trip": trip_data,
            "trips": [
                {"destination": t._destination, "startDate": t._start_date.isoformat(),
                 "endDate": t._end_date.isoformat()}
                for t in upcoming if t._destination and t._start_date and t._end_date
            ],
        })

    return jsonify({"members": members, "company": company._name if company else None}), 200


@flyby_api.route('/team/<member_id>/message', methods=['POST'])
@token_required()
def message_teammate(member_id):
    """
    Email a message to someone in the caller's company.

    Teammates' addresses are never shown in Flyby, so the message goes out
    from Flyby to their account email, with Reply-To set to the sender: they
    answer by replying, and the conversation carries on in email.
    """
    from model.company import Company
    from model.user import Profile as ProfileModel
    from api import email_templates as templates
    from api import mailer

    sender = g.current_user
    mine = sender.profile
    if not mine or not mine.company_id:
        return _fail("Join your company in Flyby to message teammates.", 403)
    theirs = ProfileModel.query.filter_by(_user_id=member_id).first()
    if not theirs or theirs.company_id != mine.company_id:
        return _fail("That person isn't in your company.", 404)
    if member_id == g.user_id:
        return _fail("That's you.", 400)
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return _fail("Write a message first.", 400)
    if len(message) > 4000:
        return _fail("Keep it under 4,000 characters.", 400)
    if not mailer.is_configured():
        return _fail("Email isn't set up on this Flyby server, so messages can't be sent yet.", 503)
    if not _message_allowed(g.user_id):
        return _fail("You've sent a lot of messages in the last hour. Try again later.", 429)

    recipient = User.query.filter_by(_uuid=member_id).first()
    if recipient is None:
        return _fail("That person isn't in your company.", 404)
    company = db.session.get(Company, mine.company_id)
    sender_name = mine.full_name or sender.name or sender.email
    subject, text, html = templates.team_message(
        sender_name, sender.email, theirs.full_name or recipient.name, company._name if company else None,
        message, (current_app.config.get("APP_URL") or "").rstrip("/") or None)
    sent, problem = mailer.send_now(recipient.email, subject, text, html, kind="team_message",
                                    user_id=g.user_id, reply_to=sender.email)
    if not sent:
        if problem and "reserved for testing" in problem:
            problem = "This teammate's account has no email that can receive messages."
        return _fail(problem or "The message couldn't be sent.", 502)
    _MESSAGE_LOG.setdefault(g.user_id, []).append(utcnow())
    return jsonify({"sent": True, "to": theirs.full_name or recipient.name}), 200


# Messages each person sent in the last hour (per server process): a cap on
# using Flyby to send bulk email, not a quota anyone should reach.
_MESSAGE_LOG = {}
_MESSAGES_PER_HOUR = 30


def _message_allowed(user_id):
    cutoff = utcnow() - timedelta(hours=1)
    recent = [moment for moment in _MESSAGE_LOG.get(user_id, []) if moment > cutoff]
    _MESSAGE_LOG[user_id] = recent
    return len(recent) < _MESSAGES_PER_HOUR


@flyby_api.route('/support', methods=['POST'])
@token_required()
def contact_support():
    """
    The Contact support form: email it to Flyby's support address, with
    Reply-To set to the person, and send them a copy.
    """
    from api import email_templates as templates
    from api import mailer

    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()[:120]
    email = str(data.get("email") or "").strip()[:254]
    topic = str(data.get("topic") or "").strip()[:120]
    message = str(data.get("message") or "").strip()
    page = str(data.get("page") or "").strip()[:200]
    if not message:
        return _fail("Write a message first.", 400)
    if len(message) > 5000:
        return _fail("Keep it under 5,000 characters.", 400)
    if email and not mailer.ADDRESS.match(email):
        return _fail("That email address doesn't look right.", 400)
    email = email or g.current_user.email
    support = (current_app.config.get("SUPPORT_EMAIL") or current_app.config.get("MAIL_REPLY_TO")
               or current_app.config.get("MAIL_FROM") or "").strip()
    if not mailer.is_configured() or not support:
        return _fail("Support email isn't set up on this server yet.", 503)
    if not _message_allowed(g.user_id):
        return _fail("You've sent a lot of messages in the last hour. Try again later.", 429)

    subject, text, html = templates.support_request(name, email, g.current_user.email, topic, message, page)
    sent, problem = mailer.send_now(support, subject, text, html, kind="support_request",
                                    user_id=g.user_id, reply_to=email)
    if not sent:
        return _fail(problem or "Your message couldn't be sent.", 502)
    _MESSAGE_LOG.setdefault(g.user_id, []).append(utcnow())
    copy = templates.support_received(name or g.current_user.name, message)
    mailer.send(email, *copy, kind="support_copy", user_id=g.user_id)
    return jsonify({"sent": True}), 200


def _team_trip_details(trip, today):
    """The flight and hotel on a trip, for the Team view. Only what the trip actually holds."""
    from model.trip import FlightChangeNotice

    data = trip._client_data or {}
    flight = trip._flight_details or data.get("flight") or {}
    hotel = trip._hotel_details or data.get("hotel") or {}
    details = {"flight": None, "hotel": None}

    if isinstance(flight, dict) and (flight.get("airline") or flight.get("flightNumber")):
        # The flight that matters now: the one out (through departure day), then the one home.
        returning = bool(trip._start_date and trip._start_date < today and flight.get("returnFlightNumber"))
        details["flight"] = {
            "airline": flight.get("airline") or "",
            "number": (flight.get("returnFlightNumber") if returning else flight.get("flightNumber")) or "",
            "from": (flight.get("arrivalAirport") if returning else flight.get("departureAirport")) or "",
            "to": (flight.get("departureAirport") if returning else flight.get("arrivalAirport")) or "",
            "departs": (flight.get("returnDepartTime") if returning else flight.get("departTime")) or None,
            "arrives": (flight.get("returnArrivalTime") if returning else flight.get("arrivalTime")) or None,
            "leg": "return" if returning else "outbound",
            "cabin": flight.get("cabinClass") or None,
            "status": None,
        }
        # A status only when something reported one: the trip's own record, or
        # an airline change Duffel told Flyby about. Never assumed.
        status = data.get("flightStatus")
        if isinstance(status, str) and status.strip():
            details["flight"]["status"] = status.strip()[:60]
        elif FlightChangeNotice.query.filter_by(_trip_id=trip.client_id).first():
            details["flight"]["status"] = "Changed by the airline"

    if isinstance(hotel, dict) and hotel.get("name"):
        details["hotel"] = {
            "name": hotel.get("name"),
            "location": hotel.get("location") or "",
            "pricePerNight": hotel.get("pricePerNight"),
            "nights": hotel.get("nights"),
            "reserved": bool(hotel.get("reserved")),
        }
    return details


def _team_trip_spend(trip, policy=None):
    """
    What has been spent on this trip so far (the expenses filed against it,
    less any rejected), by category and line by line, against its budget.

    The budget is the one set on the trip, if any; otherwise the company's
    per-trip limit from its travel policy (the planner's default when the
    company never set one).
    """
    from model.expense import Expense

    expenses = (Expense.query.filter_by(_user_id=trip._user_id, _trip_id=trip.client_id)
                .filter(Expense._status != "rejected").all())
    total = round(sum(float(e._amount or 0) for e in expenses), 2)
    categories = {}
    for e in expenses:
        categories[e._category or "other"] = categories.get(e._category or "other", 0) + float(e._amount or 0)
    items = []
    for e in expenses:
        data = e._client_data or {}
        items.append({
            "merchant": data.get("merchant") or e._description or "Expense",
            "amount": round(float(e._amount or 0), 2),
            "category": e._category or "other",
            "date": str(data.get("date") or (e._created_at.date().isoformat() if e._created_at else "")),
            "status": e._status,
            "hasReceipt": bool(data.get("receiptUrl")),
        })
    items.sort(key=lambda item: item["date"], reverse=True)

    budget, source = None, None
    set_on_trip = (trip._client_data or {}).get("budget")
    try:
        if set_on_trip is not None and float(set_on_trip) > 0:
            budget, source = round(float(set_on_trip), 2), "trip"
    except (TypeError, ValueError):
        pass
    if budget is None:
        limit = policy._approval_required_above if policy else 2500.0
        if limit:
            budget, source = round(float(limit), 2), "policy"

    return {
        "total": total,
        "currency": (expenses[0]._currency if expenses else None) or "USD",
        "count": len(expenses),
        "byCategory": sorted(({"category": k, "amount": round(v, 2)} for k, v in categories.items()),
                             key=lambda row: row["amount"], reverse=True),
        "items": items[:25],
        "budget": budget,
        "budgetSource": source,
    }


_CABIN_RANK = {"economy": 0, "premium_economy": 1, "premium economy": 1, "business": 2, "first": 3}


def _team_trip_policy(trip, policy):
    """
    Whether a trip is within the company's travel policy, and why not.

    Checks the flight fare, the cabin and the hotel's nightly rate against the
    company's caps (with no policy saved, the defaults the planner uses), plus
    any reasons the planner recorded when the trip was planned.
    """
    max_fare = policy._max_flight_price if policy else 1200.0
    max_cabin = (policy._max_flight_class if policy else "economy") or "economy"
    max_night = policy._max_nightly_hotel_rate if policy else 350.0
    data = trip._client_data or {}
    flight = trip._flight_details or data.get("flight") or {}
    hotel = trip._hotel_details or data.get("hotel") or {}
    reasons = []

    def money(value):
        return f"${value:,.0f}"

    try:
        fare = float(flight.get("price") or 0) if isinstance(flight, dict) else 0
    except (TypeError, ValueError):
        fare = 0
    if max_fare and fare > max_fare:
        reasons.append(f"Flight {money(fare)} is over the {money(max_fare)} fare limit")
    cabin = str(flight.get("cabinClass") or "").lower().replace("-", "_") if isinstance(flight, dict) else ""
    if cabin in _CABIN_RANK and _CABIN_RANK[cabin] > _CABIN_RANK.get(max_cabin.lower(), 0):
        reasons.append(f"{cabin.replace('_', ' ').title()} cabin is above the {max_cabin.replace('_', ' ')} limit")
    try:
        nightly = float(hotel.get("pricePerNight") or 0) if isinstance(hotel, dict) else 0
    except (TypeError, ValueError):
        nightly = 0
    if max_night and nightly > max_night:
        reasons.append(f"Hotel {money(nightly)}/night is over the {money(max_night)} nightly limit")
    for reason in data.get("approvalReasons") or []:
        if isinstance(reason, str) and reason.strip() and reason not in reasons:
            reasons.append(reason.strip()[:200])

    if not reasons and not fare and not nightly:
        return None  # nothing booked yet to check
    return {"within": not reasons, "reasons": reasons}


def _team_from_title(title):
    """Map a job title to a broad team label for the Team view's grouping."""
    lowered = (title or "").lower()
    buckets = [
        ("Sales", ("sales", "account", "revenue", "business development")),
        ("Engineering", ("engineer", "developer", "devops", "sre", "technical")),
        ("Product", ("product", "pm")),
        ("Design", ("design", "ux", "ui")),
        ("Finance", ("finance", "cfo", "accounting", "controller")),
        ("Marketing", ("marketing", "growth", "brand")),
        ("Leadership", ("ceo", "coo", "cto", "founder", "chief", "vp", "head", "director")),
    ]
    for label, needles in buckets:
        if any(n in lowered for n in needles):
            return label
    return "Team"


@flyby_api.route('/health', methods=['GET'])
def health():
    """Liveness probe used by the frontend and the Makefile."""
    return jsonify({"status": "ok", "service": "flyby-api"}), 200
