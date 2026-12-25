"""
Flyby AI — getting travelers the money airlines owe them (``/api/claims``).

    GET   /api/claims                    the traveler's claims (?scope=company: a company admin's view)
    GET   /api/claims/status             what Flyby can find on its own on this server
    POST  /api/claims/check              what's owed for a disruption (nothing saved)
    POST  /api/claims                    save a claim the traveler reported
    GET   /api/claims/<id>               one claim, with its letter and where to send it
    PATCH /api/claims/<id>               filed / paid / denied / closed / reopened, or new facts
    POST  /api/claims/<id>/follow-up     the reply to what the airline said, and the regulator to go to
    POST  /api/claims/<id>/refund/quote  ask the airline (through Duffel) what cancelling would refund
    POST  /api/claims/<id>/refund/confirm  take that refund — cancels the flight

How claims are found
  * Duffel's airline-initiated changes (api/background_jobs.check_flight_changes):
    a cancellation or a big schedule change on a flight Flyby booked.
  * Flight status the day after a booked flight (FlightAware AeroAPI, when
    FLIGHTAWARE_API_KEY is set): how late it really landed, or whether it flew.
  * The traveler: bumping and bags leave no record Flyby can read, so the
    trip page and the Claims page let them report it in a few taps.

What Flyby does and doesn't do
  * It works out what's owed (api/claims_rules), writes the claim with the
    legal basis, tells the traveler, and tracks it to payment.
  * The one claim it can settle by itself is a refund for a Duffel booking the
    airline cancelled or changed: Duffel quotes the refund, the traveler
    confirms, the airline refunds the card or balance that paid.
  * Airlines take compensation claims only through their own web forms, so
    the traveler submits that one form; Flyby fills in every answer for them.
    Flyby never guesses an airline's claim page: the ones it links were checked,
    and for the rest it opens a search for the airline's own form.
"""

import logging
import os
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, g, jsonify, request

from __init__ import db
from api import claims_rules as rules
from api.jwt_authorize import token_required
from model.base import iso, utcnow
from model.claim import STATUSES, Claim, FlightStatusCheck

logger = logging.getLogger(__name__)

claims_api = Blueprint('claims_api', __name__, url_prefix='/api/claims')

AEROAPI_URL = "https://aeroapi.flightaware.com/aeroapi"
STATUS_CHECKS_PER_RUN = 8                    # FlightAware's cheapest plan allows about 10 lookups a minute
STATUS_RETRY_AFTER_ERROR = timedelta(minutes=25)   # no answer (rate limit, outage): ask again next run
STATUS_RETRY_UNFINISHED = timedelta(hours=6)       # the flight hasn't landed yet: look again later

# ---------------------------------------------------------------------------
# Where to send a claim
# ---------------------------------------------------------------------------

# Airline pages that were loaded and checked (December 2026). Only these are
# linked directly; any other airline gets a search for its own claim form.
AIRLINE_PAGES = {
    "DL": {"name": "Delta", "baggage": "https://www.delta.com/us/en/baggage/delayed-lost-damaged-baggage",
           "help": "https://www.delta.com/us/en/need-help/overview"},
    "WN": {"name": "Southwest", "refund": "https://support.southwest.com/helpcenter/request-ticket-refund",
           "help": "https://support.southwest.com/helpcenter/contact-us",
           "baggage": "https://support.southwest.com/helpcenter/article/lost-damaged-delayed-baggage"},
    "B6": {"name": "JetBlue", "refund": "https://www.jetblue.com/help/refunds",
           "baggage": "https://www.jetblue.com/help/bag-claims"},
    "AC": {"name": "Air Canada",
           "compensation": "https://www.aircanada.com/ca/en/aco/home/fly/flight-information/flight-disruptions.html",
           "help": "https://www.aircanada.com/ca/en/aco/home/fly/customer-support/contact-us.html",
           "baggage": "https://www.aircanada.com/ca/en/aco/home/plan/baggage/delayed-damaged-baggage.html"},
    "WS": {"name": "WestJet", "help": "https://www.westjet.com/en-ca/contact-us",
           "baggage": "https://www.westjet.com/en-ca/baggage"},
    "EI": {"name": "Aer Lingus", "help": "https://www.aerlingus.com/support/contact-us/"},
}

REGULATORS = {
    "EU261": {"name": "the national enforcement body of the country the flight left from",
              "url": "https://europa.eu/youreurope/citizens/travel/passenger-rights/air/index_en.htm",
              "note": "The EU's passenger-rights page lists each country's enforcement body and how to complain."},
    "UK261": {"name": "the UK Civil Aviation Authority (or the airline's ADR scheme)",
              "url": "https://www.caa.co.uk/passengers-and-public/resolving-travel-problems/how-the-caa-can-help/",
              "note": "If the airline belongs to an approved dispute scheme, the CAA sends you there."},
    "APPR": {"name": "the Canadian Transportation Agency",
             "url": "https://protection-passager-passenger.otc-cta.gc.ca/en/air-travel-complaints",
             "note": "You can complain once the airline has had 30 days to answer in writing."},
    "US-DOT": {"name": "the US Department of Transportation",
               "url": "https://www.transportation.gov/airconsumer/file-consumer-complaint",
               "note": "DOT forwards each complaint to the airline, which must answer it."},
    "Montreal": {"name": "the airline's baggage claims team, then small claims court",
                 "url": None,
                 "note": "Bag claims under the Montreal Convention are enforced by the courts, within 2 years."},
}

PURPOSE = {
    "compensation": "compensation claim form", "refund": "refund request", "baggage": "baggage claim",
}


def _purpose(kind, result):
    if kind.startswith("bag_"):
        return "baggage"
    if any(e.get("kind") == "compensation" for e in (result or {}).get("entitlements") or []):
        return "compensation"
    return "refund"


def filing_channel(carrier, airline, kind, result):
    """Where the traveler sends this claim: ``{"label", "url", "checked", "purpose"}``."""
    purpose = _purpose(kind, result)
    pages = AIRLINE_PAGES.get(rules.carrier_code(carrier)) or {}
    name = airline or pages.get("name") or rules.carrier_code(carrier) or "the airline"
    url = pages.get(purpose) or (pages.get("help") if purpose != "baggage" else pages.get("baggage"))
    if url:
        return {"purpose": purpose, "url": url, "checked": True,
                "label": f"Open {name}'s {'baggage page' if purpose == 'baggage' else 'claim page'}"}
    laws = [e.get("law") for e in (result or {}).get("entitlements") or []]
    words = "EU261" if "EU261" in laws else "UK261" if "UK261" in laws else "APPR" if "APPR" in laws else ""
    query = f"{name} {words} {PURPOSE[purpose]}".replace("  ", " ").strip()
    return {"purpose": purpose, "url": f"https://www.google.com/search?q={quote_plus(query)}", "checked": False,
            "label": f"Find {name}'s {PURPOSE[purpose]}",
            "note": "Flyby hasn't checked this airline's claim page, so this searches for it. Use the airline's own site."}


# ---------------------------------------------------------------------------
# The claim letter and the follow-ups
# ---------------------------------------------------------------------------

def _first(value, fallback=""):
    return value if value not in (None, "") else fallback


def _day(value):
    try:
        day = date.fromisoformat(str(value)[:10])
        return f"{day:%B} {day.day}, {day.year}"
    except ValueError:
        return str(value or "")


def _happened(facts):
    kind = facts.get("kind")
    delay = facts.get("arrivalDelayMinutes")
    late = rules.hours_label(delay) if delay is not None else None
    cause = facts.get("cause") or "unknown"
    because = f" The reason given was {rules.CAUSE_LABELS[cause]}." if cause not in ("unknown",) else ""
    if kind == "delay":
        return f"The flight reached {facts.get('finalDestination')} {late} after its scheduled arrival time.{because}"
    if kind == "cancellation":
        text = "The flight was cancelled"
        if facts.get("noticeDays") is not None:
            text += f" {int(facts['noticeDays'])} days before departure"
        text += "."
        if late:
            text += f" The replacement flight reached {facts.get('finalDestination')} {late} late."
        return text + because
    if kind == "schedule_change":
        parts = []
        if facts.get("departureShiftMinutes"):
            shift = facts["departureShiftMinutes"]
            parts.append(f"departs {rules.hours_label(abs(shift))} {'later' if shift > 0 else 'earlier'}")
        if delay:
            parts.append(f"arrives {late} later")
        if facts.get("airportChanged"):
            parts.append("uses a different airport")
        if facts.get("moreConnections"):
            parts.append("adds a connection")
        return "The airline changed the flight: it now " + (", ".join(parts) or "runs at different times") + "." + because
    if kind == "denied_boarding":
        text = "I was denied boarding against my will, although I had a confirmed reservation and checked in on time."
        if late:
            text += f" The flight I was moved to reached {facts.get('finalDestination')} {late} late."
        return text
    if kind == "bag_delayed":
        hours = facts.get("bagDelayHours")
        return (f"My checked bag was delivered {int(hours)} hours after I arrived." if hours
                else "My checked bag didn't arrive with me.")
    if kind == "bag_lost":
        return "My checked bag was lost and has not been returned."
    if kind == "bag_damaged":
        return "My checked bag was damaged in the airline's care."
    return ""


def claim_letter(claim, user, trip=None):
    """The claim, written to the airline: ``{"subject", "body"}``. Facts only, from the claim."""
    facts = claim._facts or {}
    result = claim._result or {}
    flight = (trip or {}).get("flight") or {}
    name = getattr(user, "name", "") or ""
    email = getattr(user, "email", "") or ""
    reference = flight.get("bookingReference") or ""
    airline = claim._airline or facts.get("airline") or "the airline"
    number = claim._flight_number or facts.get("flightNumber") or ""
    when = _day(claim._flight_date or facts.get("flightDate"))
    route = f"{facts.get('origin')} to {facts.get('destination')}" if facts.get("origin") else ""
    entitlements = result.get("entitlements") or []
    laws = [e.get("lawName") for e in entitlements]
    subject_law = next((e.get("law") for e in entitlements if e.get("kind") == "compensation"), None) \
        or (entitlements[0].get("law") if entitlements else "")
    subject = " — ".join(part for part in (
        f"{rules.KINDS.get(claim._kind, 'Claim')} claim{f' under {subject_law}' if subject_law else ''}",
        " ".join(part for part in (number, when) if part),
        f"booking {reference}" if reference else "") if part)

    lines = [f"To {airline} Customer Relations,", ""]
    trip_line = " ".join(part for part in (
        f"flight {number}" if number else "my flight", f"from {route}" if route else "", f"on {when}" if when else "",
        f"(booking reference {reference})" if reference else "") if part)
    lines += [f"I'm writing about {trip_line}.", "", _happened(facts), ""]
    asks = []
    for item in entitlements:
        amount = item.get("amount")
        if item.get("kind") == "refund":
            paid = f" ({rules.money(amount, item.get('currency'))})" if amount else ""
            asks.append(f"• A full refund of the ticket, including taxes and fees{paid}, under {item['citation']}.")
        elif amount:
            asks.append(f"• {rules.money(amount, item['currency'])} under {item['citation']}.")
        else:
            asks.append(f"• {item['title']} under {item['citation']}.")
    if asks:
        lines += ["Under the rules that cover this flight, I'm owed:", *asks, ""]
    owed = result.get("owed") or []
    if owed:
        total = " and ".join(rules.money(o["amount"], o["currency"]) for o in owed)
        lines.append(f"Please pay {total} by bank transfer or to the original form of payment. "
                     "I don't accept travel vouchers or miles instead of payment.")
    elif any(e.get("kind") == "refund" for e in entitlements):
        lines.append("Please refund the ticket to the original form of payment. I don't accept a travel credit "
                     "or voucher instead.")
    if any(e.get("law") in ("EU261", "UK261") for e in entitlements):
        lines.append("If you believe extraordinary circumstances apply, please send the evidence for this specific "
                     "flight, as Article 5(3) requires.")
    if any(e.get("law") == "APPR" for e in entitlements):
        lines.append("The regulations give you 30 days to pay or to explain why compensation isn't owed.")
    if claim._kind.startswith("bag_"):
        lines.append("I can send receipts and photos on request.")
    lines += ["", "Passenger: " + _first(name, "(name)"), "Email: " + _first(email, "(email)")]
    if reference:
        lines.append(f"Booking reference: {reference}")
    lines += ["", "Thank you,", _first(name, "")]
    body = "\n".join(lines).replace("\n\n\n", "\n\n")
    return {"subject": subject, "body": body, "laws": laws}


FOLLOW_UPS = {
    "extraordinary": "The airline said it was extraordinary circumstances",
    "voucher": "The airline offered a voucher or miles",
    "partial": "The airline paid less than the rules set",
    "denied": "The airline refused without a clear reason",
    "no_reply": "The airline hasn't replied",
}


def follow_up(claim, user, response, paid=None):
    """The reply to the airline's answer, and where to complain if it still won't pay."""
    facts = claim._facts or {}
    result = claim._result or {}
    entitlements = result.get("entitlements") or []
    laws = [e.get("law") for e in entitlements]
    name = getattr(user, "name", "") or ""
    number = claim._flight_number or facts.get("flightNumber") or "my flight"
    when = _day(claim._flight_date or facts.get("flightDate"))
    owed = result.get("owed") or []
    total = " and ".join(rules.money(o["amount"], o["currency"]) for o in owed) or "the amount the rules set"
    filed = _day(claim._filed_at.date().isoformat()) if claim._filed_at else "earlier"
    reference = f" (your reference {claim._airline_reference})" if claim._airline_reference else ""
    lines = [f"Re: my claim for {number} on {when}{reference}", ""]
    if response == "extraordinary":
        lines += ["You've declined my claim citing extraordinary circumstances.",
                  "Under Article 5(3) of Regulation 261/2004 it is for the airline to prove that the disruption was "
                  "caused by extraordinary circumstances which could not have been avoided even if all reasonable "
                  "measures had been taken. Technical problems are not extraordinary circumstances (CJEU "
                  "Wallentin-Hermann, C-549/07), nor are strikes by the airline's own staff (CJEU Airhelp v SAS, "
                  "C-28/20)." if any(l in ("EU261", "UK261") for l in laws) else
                  "Please explain the specific cause and how it was outside your control.",
                  "",
                  "Please send the evidence for this specific flight (for example the weather or air traffic "
                  f"control records), or pay {total}, within 14 days."]
    elif response == "voucher":
        lines += ["You've offered a voucher. I don't accept it.",
                  "Compensation under Regulation 261/2004 is paid in cash, by bank transfer or cheque; vouchers "
                  "need my signed agreement (Article 7(3))." if any(l in ("EU261", "UK261") for l in laws) else
                  "A refund must be paid in money to the original form of payment, and a voucher counts as accepted "
                  "only if I agree to it (14 CFR 260.6 and 260.7)." if "US-DOT" in laws else
                  "Please pay the compensation in money.",
                  "", f"Please pay {total} within 14 days."]
    elif response == "partial":
        got = rules.money(paid.get("amount"), paid.get("currency")) if paid and paid.get("amount") else "less"
        lines += [f"Thank you for the payment of {got}. The rules that cover this flight set {total}.",
                  "Please pay the difference within 14 days."]
    elif response == "denied":
        lines += ["You've declined my claim without giving a reason that the rules recognize.",
                  *[f"• {e['title']} — {e['citation']}" for e in entitlements],
                  "", f"Please reconsider and pay {total} within 14 days."]
    else:
        lines += [f"I sent this claim on {filed} and haven't had a reply.",
                  f"Please pay {total}, or explain why not, within 14 days."]
    regulator_law = next((l for l in laws if l in REGULATORS), None)
    regulator = REGULATORS.get(regulator_law) if regulator_law else None
    if regulator and regulator.get("url"):
        lines += ["", f"If I don't hear back, I'll take this to {regulator['name']}."]
    lines += ["", "Thank you,", name]
    return {"subject": f"Follow-up: claim for {number} on {when}", "body": "\n".join(lines),
            "regulator": regulator, "response": response, "label": FOLLOW_UPS.get(response)}


# ---------------------------------------------------------------------------
# Trips → facts
# ---------------------------------------------------------------------------

def _user_trip(user_id, client_id):
    """The traveler's own trip by the id the app uses, or None."""
    from model.trip import Trip
    if not client_id:
        return None
    for candidate in (client_id, f"{client_id}~{user_id[:8]}", f"{client_id}~{user_id}"):
        trip = db.session.get(Trip, candidate)
        if trip is not None and trip._user_id == user_id:
            return trip
    return None


def trip_legs(data):
    """The booked flights of a trip (outbound, and return when the ticket has one)."""
    flight = (data or {}).get("flight") or {}
    if not flight.get("flightNumber"):
        return []
    carrier = flight.get("airlineCode") or rules.carrier_code(flight.get("flightNumber"))
    common = {"airline": flight.get("airline") or "", "carrier": carrier,
              "ticketTotal": flight.get("price"), "ticketCurrency": flight.get("currency") or "USD",
              "roundTrip": flight.get("tripType") == "round_trip"}
    origin = flight.get("departureAirport") or flight.get("origin") or ""
    destination = flight.get("arrivalAirport") or flight.get("destination") or ""
    legs = [{**common, "leg": "outbound", "flightNumber": flight.get("flightNumber"), "origin": origin,
             "destination": destination,
             "flightDate": (flight.get("departingAt") or data.get("startDate") or "")[:10],
             "scheduledDeparture": flight.get("departingAt"), "scheduledArrival": flight.get("arrivingAt")}]
    if flight.get("returnFlightNumber"):
        legs.append({**common, "leg": "return", "flightNumber": flight.get("returnFlightNumber"),
                     "origin": flight.get("returnOrigin") or destination,
                     "destination": flight.get("returnDestination") or origin,
                     "flightDate": (flight.get("returnDepartingAt") or data.get("endDate") or "")[:10],
                     "scheduledDeparture": flight.get("returnDepartingAt"),
                     "scheduledArrival": flight.get("returnArrivingAt")})
    return [leg for leg in legs if leg["origin"] and leg["destination"]]


def _company_for(user, trip=None):
    if trip is not None and getattr(trip, "_company_id", None):
        return trip._company_id
    try:
        profile = user.profile
        return getattr(profile, "company_id", None) or getattr(profile, "_company_id", None)
    except Exception:  # noqa: BLE001
        return None


def save_claim(user, facts, *, source, trip=None, dedupe=None, result=None):
    """Store a claim when something is owed. Returns the claim, or None (nothing owed / already found)."""
    from sqlalchemy.exc import IntegrityError
    result = result or rules.evaluate(facts)
    if not result["entitlements"]:
        return None
    if dedupe and Claim.query.filter_by(_dedupe=dedupe).first():
        return None
    clean = result["facts"]
    claim = Claim(
        _user_id=user.uuid, _company_id=_company_for(user, trip), _trip_id=trip.client_id if trip else None,
        _dedupe=dedupe, _kind=clean["kind"], _source=source, _status="found",
        _airline=(clean.get("airline") or facts.get("airline") or "")[:120] or None,
        _flight_number=(clean.get("flightNumber") or "")[:16] or None,
        _flight_date=(clean.get("flightDate") or "")[:10] or None,
        _route=f"{clean.get('origin')}-{clean.get('destination')}"[:16] if clean.get("origin") else None,
        _facts={**facts, **{k: v for k, v in clean.items() if v is not None}}, _result=result,
        _owed=result["owed"],
    )
    how = {"duffel_change": "Found from the airline's change to your booking.",
           "flight_status": "Found from the flight's status after it landed.",
           "traveler": "You reported it."}.get(source, "Found.")
    claim.add_event("found", f"{how} {result['summary']}")
    db.session.add(claim)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None
    return claim


def claims_from_airline_change(trip, change):
    """Claims for one Duffel airline-initiated change on a trip. Never raises; returns the new claims."""
    from model.user import User
    try:
        user = User.query.filter_by(_uuid=trip._user_id).first()
        if user is None:
            return []
        data = trip.read_client()
        found = []
        for facts in rules.facts_from_airline_change(change, data.get("flight") or {}):
            facts.setdefault("traveled", None)
            dedupe = f"aic:{change.get('id')}:{facts['origin']}-{facts['destination']}"[:160]
            claim = save_claim(user, facts, source="duffel_change", trip=trip, dedupe=dedupe)
            if claim is not None:
                found.append(claim)
        return found
    except Exception:  # noqa: BLE001 — finding a claim must never stop the change alert
        db.session.rollback()
        logger.exception("Couldn't work out claims for change %s", (change or {}).get("id"))
        return []


# ---------------------------------------------------------------------------
# Flight status after landing (FlightAware AeroAPI)
# ---------------------------------------------------------------------------

def flight_status_configured():
    return bool(os.environ.get("FLIGHTAWARE_API_KEY", "").strip())


def _status_flights(ident, day):
    """
    FlightAware's records for a flight number around one day. An empty list
    means it doesn't know the flight; None means it didn't answer (no key, rate
    limit, outage), so the question is worth asking again.
    """
    import requests
    key = os.environ.get("FLIGHTAWARE_API_KEY", "").strip()
    if not key:
        return None
    start = datetime.combine(day - timedelta(days=1), datetime.min.time()).replace(hour=12)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time()).replace(hour=12)
    try:
        response = requests.get(f"{AEROAPI_URL}/flights/{quote_plus(ident)}",
                                params={"ident_type": "designator", "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                        "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")},
                                headers={"x-apikey": key, "Accept": "application/json"}, timeout=20)
    except requests.RequestException as error:
        logger.info("Flight status for %s: %s", ident, error)
        return None
    if response.status_code >= 300:
        logger.warning("Flight status for %s: HTTP %s", ident, response.status_code)
        return [] if response.status_code in (400, 404) else None
    try:
        return response.json().get("flights") or []
    except ValueError:
        return None


def _local_departure(record):
    """A record's scheduled departure in the origin airport's own time, as tickets show it."""
    scheduled = rules._parse(record.get("scheduled_out") or record.get("scheduled_off"))
    if scheduled is None:
        return None
    try:
        zone = ZoneInfo((record.get("origin") or {}).get("timezone") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return scheduled
    return scheduled.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)


def _finished(record):
    """True once a flight's outcome is known: it arrived, was cancelled or was diverted."""
    return bool(record.get("actual_in") or record.get("actual_on") or record.get("cancelled") or record.get("diverted"))


def _pick_flight(records, leg):
    """The record that is this leg: same airports, scheduled closest to the booked departure."""
    wanted = rules._parse(leg.get("scheduledDeparture")) if leg.get("scheduledDeparture") else None
    best, best_gap = None, None
    for record in records or []:
        if (record.get("origin") or {}).get("code_iata") != leg["origin"]:
            continue
        if (record.get("destination") or {}).get("code_iata") != leg["destination"]:
            continue
        scheduled = _local_departure(record)
        if scheduled is None:
            continue
        if wanted is None:
            gap = 0 if scheduled.date().isoformat() == leg["flightDate"] else 99
        else:
            gap = abs((scheduled - wanted).total_seconds()) / 3600
        if gap <= 15 and (best_gap is None or gap < best_gap):
            best, best_gap = record, gap
    return best


def facts_from_status(record, leg):
    """Facts for the rules from one FlightAware record, or None when the flight was on time or unclear."""
    if record.get("cancelled") and not record.get("actual_in") and not record.get("actual_on"):
        return {**leg, "kind": "cancellation", "statusNote": record.get("status") or "Cancelled",
                "source": "flight_status"}
    if record.get("diverted"):
        return None
    scheduled = rules._parse(record.get("scheduled_in") or record.get("scheduled_on"))
    actual = rules._parse(record.get("actual_in") or record.get("actual_on"))
    if scheduled and actual:
        delay = round((actual - scheduled).total_seconds() / 60)
    elif record.get("arrival_delay") is not None and (record.get("actual_in") or record.get("actual_on")):
        delay = round(record["arrival_delay"] / 60)
    else:
        return None
    if delay < 180:
        return None
    departure = None
    if record.get("actual_out") and record.get("scheduled_out"):
        out_actual, out_scheduled = rules._parse(record["actual_out"]), rules._parse(record["scheduled_out"])
        if out_actual and out_scheduled:
            departure = round((out_actual - out_scheduled).total_seconds() / 60)
    return {**leg, "kind": "delay", "arrivalDelayMinutes": delay, "departureDelayMinutes": departure,
            "traveled": True, "actualArrival": record.get("actual_in") or record.get("actual_on"),
            "source": "flight_status"}


def check_landed_flights(today=None):
    """
    Look up each booked flight the day after it flew, and keep a claim when it
    landed 3 h+ late or didn't fly. Only with FLIGHTAWARE_API_KEY. One answer is
    enough; a flight is asked about again only when FlightAware didn't answer or
    the flight was still on its way (a US evening flight is already "yesterday"
    in UTC). Returns how many claims were found.
    """
    from sqlalchemy.exc import IntegrityError

    from api import notify
    from model.trip import Trip
    from model.user import User

    if not flight_status_configured():
        return 0
    today = today or datetime.now(timezone.utc).date()
    earliest = today - timedelta(days=8)   # FlightAware's flight lookups reach 10 days back
    trips = Trip.query.filter(Trip._start_date >= earliest - timedelta(days=30),
                              Trip._start_date <= today, Trip._status != "cancelled").all()
    found = queries = 0
    for trip in trips:
        data = trip.read_client()
        if not (data.get("flight") or {}).get("bookingReference"):
            continue  # only flights that were really booked
        for leg in trip_legs(data):
            try:
                day = date.fromisoformat(leg["flightDate"])
            except ValueError:
                continue
            if not (earliest <= day < today):
                continue
            key = f"{trip.id}:{leg['flightNumber']}:{leg['flightDate']}"[:120]
            check = db.session.get(FlightStatusCheck, key)
            if check is not None:
                retry_at = (check._result or {}).get("retryAfter")
                if not retry_at or retry_at > iso(utcnow()):
                    continue
            if queries >= STATUS_CHECKS_PER_RUN:
                return found
            if check is None:
                db.session.add(FlightStatusCheck(id=key, _trip_id=trip.client_id))
            else:
                check._result = {}  # taken by this run
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                continue
            queries += 1
            records = _status_flights(leg["flightNumber"], day)
            record = _pick_flight(records, leg) if records else None
            wait = None
            if records is None:
                wait = STATUS_RETRY_AFTER_ERROR
            elif record and not _finished(record):
                wait = STATUS_RETRY_UNFINISHED
            check = db.session.get(FlightStatusCheck, key)
            if check is not None:
                check._result = {"found": bool(record), "status": (record or {}).get("status"),
                                 "arrivalDelay": (record or {}).get("arrival_delay"),
                                 **({"retryAfter": iso(utcnow() + wait)} if wait else {})}
                db.session.commit()
            if records is None:
                return found  # asking about more flights now would fail the same way
            facts = facts_from_status(record, leg) if record else None
            if not facts:
                continue
            user = User.query.filter_by(_uuid=trip._user_id).first()
            if user is None:
                continue
            claim = save_claim(user, facts, source="flight_status", trip=trip,
                               dedupe=f"status:{key}"[:160])
            if claim is not None:
                found += 1
                if notify.claim_found(user, claim.read(), data):
                    claim._notified_at = utcnow()
                    db.session.commit()
    return found


# ---------------------------------------------------------------------------
# Refunds through Duffel
# ---------------------------------------------------------------------------

class RefundError(Exception):
    def __init__(self, message, status=400, code="refund_refused"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


def _refund_ready(claim, trip):
    """The Duffel order this claim can refund, or a RefundError explaining why not."""
    from api.duffel import is_configured
    if not is_configured():
        raise RefundError("Flight booking isn't connected on this server.", 503, "not_configured")
    if not any(e.get("kind") == "refund" for e in (claim._result or {}).get("entitlements") or []):
        raise RefundError("This claim doesn't include a refund.", 409, "no_refund")
    if trip is None:
        raise RefundError("The trip for this claim is gone.", 404, "no_trip")
    order_id = str(((trip._flight_details or {}).get("orderId")) or "")
    if not order_id.startswith("ord_"):
        raise RefundError("Flyby didn't book this ticket, so the refund has to be asked for on the airline's site.",
                          409, "not_duffel")
    if (claim._refund or {}).get("confirmedAt"):
        raise RefundError("This ticket was already refunded.", 409, "already_refunded")
    return order_id


def refund_quote(claim, trip):
    """Ask Duffel what cancelling this order would refund. Nothing is cancelled."""
    from api.duffel import _headers, _request_with_retries, _url
    order_id = _refund_ready(claim, trip)
    response = _request_with_retries("POST", _url("/air/order_cancellations"), headers=_headers(),
                                     json={"data": {"order_id": order_id}}, timeout=60)
    if response is None or response.status_code >= 300:
        detail = ""
        try:
            detail = ((response.json().get("errors") or [{}])[0].get("message") or "") if response is not None else ""
        except ValueError:
            pass
        raise RefundError(detail or "The airline didn't give a refund quote. Try again in a few minutes.", 502,
                          "quote_failed")
    data = (response.json() or {}).get("data") or {}
    quote = {"id": data.get("id"), "amount": data.get("refund_amount"), "currency": data.get("refund_currency"),
             "to": data.get("refund_to"), "expiresAt": data.get("expires_at"), "orderId": order_id,
             "quotedAt": iso(utcnow()), "liveMode": data.get("live_mode")}
    claim._refund = quote
    claim.add_event("refund_quoted", f"The airline quoted a refund of {rules.money(_num(quote['amount']), quote['currency'])} "
                                     f"to {REFUND_TO.get(quote['to'], quote['to'] or 'the original payment')}.")
    db.session.commit()
    return quote


REFUND_TO = {
    "original_form_of_payment": "the card that paid", "card": "the card that paid",
    "balance": "Flyby's Duffel balance (it paid for this ticket)", "arc_bsp_cash": "the original payment",
    "voucher": "an airline voucher", "airline_credits": "airline credit", "awaiting_payment": "nothing yet (unpaid order)",
}


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def refund_confirm(claim, trip, user, quote_id):
    """Take the quoted refund. This cancels the flight with the airline — it can't be undone."""
    from api.duffel import _headers, _request_with_retries, _url
    order_id = _refund_ready(claim, trip)
    quote = claim._refund or {}
    if not quote_id or quote.get("id") != quote_id or quote.get("orderId") != order_id:
        raise RefundError("That refund quote doesn't match. Get a new quote first.", 409, "stale_quote")
    expires = rules._parse(quote.get("expiresAt"))
    if expires and expires < datetime.utcnow():
        raise RefundError("The quote expired. Get a new one.", 409, "quote_expired")
    if quote.get("to") in ("voucher", "airline_credits"):
        raise RefundError("The airline offered credit, not money. You're owed money, so Flyby won't accept this; "
                          "ask the airline for a cash refund with the claim letter.", 409, "credit_only")
    response = _request_with_retries("POST", _url(f"/air/order_cancellations/{quote_id}/actions/confirm"),
                                     headers=_headers(), timeout=60)
    if response is None or response.status_code >= 300:
        raise RefundError("The airline didn't confirm the refund. Nothing was cancelled; try again.", 502,
                          "confirm_failed")
    data = (response.json() or {}).get("data") or {}
    amount, currency = _num(data.get("refund_amount") or quote.get("amount")), data.get("refund_currency") or quote.get("currency")
    claim._refund = {**quote, "confirmedAt": data.get("confirmed_at") or iso(utcnow())}
    claim._status = "paid"
    claim._paid_at = utcnow()
    claim._filed_at = claim._filed_at or utcnow()
    claim._filed_via = "duffel_refund"
    claim._recovered = [{"amount": amount, "currency": (currency or "USD").upper()}] if amount else []
    claim.add_event("refunded", f"Refund of {rules.money(amount, currency)} confirmed; it goes to "
                                f"{REFUND_TO.get(quote.get('to'), 'the original payment')}. The flight is cancelled.")
    _mark_trip_refunded(trip, amount, currency)
    db.session.commit()
    _credit_company(claim, order_id, amount, currency)
    try:
        from model.security import AuditLog
        AuditLog.record(user.uuid, "claim_refund_confirmed", True, order_id=order_id, amount=amount,
                        currency=currency, claim_id=claim.id)
    except Exception:  # noqa: BLE001
        pass
    return claim


def _mark_trip_refunded(trip, amount, currency):
    flight = dict(trip._flight_details or {})
    flight["refunded"] = {"amount": amount, "currency": currency, "at": iso(utcnow())}
    data = dict(trip._client_data or {})
    timeline = list(data.get("timeline") or [])
    timeline.append({"id": f"evt_{int(datetime.utcnow().timestamp())}_refund", "type": "cancelled",
                     "description": f"Flight refunded ({rules.money(amount, currency)}) after the airline's change",
                     "timestamp": iso(utcnow())})
    trip.apply_client({"flight": flight, "timeline": timeline, "status": "cancelled"})


def _credit_company(claim, order_id, amount, currency):
    """A ticket Flyby billed to a company: take it off the bill, or flag it if it's already invoiced."""
    try:
        from model.billing import BillingCharge
        charge = BillingCharge.query.filter_by(_provider_ref=order_id).first()
        if charge is None:
            return
        if charge._status == "unbilled":
            charge._status = "void"
            charge._note = f"Refunded by the airline (claim {claim.id[:8]})"[:255]
            claim.add_event("billing", "Taken off the company's next invoice.")
        else:
            claim.add_event("billing", "This ticket was already invoiced; Flyby will credit the refund on the next invoice.")
            logger.error("COMPANY BILLING: order %s was refunded (%s %s) after being invoiced; credit company %s",
                         order_id, amount, currency, charge._company_id)
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Couldn't update billing for refunded order %s", order_id)


# ---------------------------------------------------------------------------
# What the app gets
# ---------------------------------------------------------------------------

def client_claim(claim, user=None, detail=False):
    data = claim.read()
    data["title"] = rules.KINDS.get(claim._kind, "Claim")
    data["summary"] = (claim._result or {}).get("summary")
    if detail:
        trip = None
        if claim._trip_id:
            trip_row = _user_trip(claim._user_id, claim._trip_id)
            trip = trip_row.read_client() if trip_row else None
        data["letter"] = claim_letter(claim, user, trip)
        data["channel"] = filing_channel(claim._facts.get("carrier") if claim._facts else None, claim._airline,
                                         claim._kind, claim._result)
        flight = (trip or {}).get("flight") or {}
        data["trip"] = {"destination": (trip or {}).get("destination"), "bookingReference": flight.get("bookingReference"),
                        "duffelOrder": str(flight.get("orderId") or "").startswith("ord_")} if trip else None
        data["canRefund"] = bool(data["trip"] and data["trip"]["duffelOrder"]
                                 and any(e.get("kind") == "refund" for e in (claim._result or {}).get("entitlements") or [])
                                 and not (claim._refund or {}).get("confirmedAt") and claim._status in ("found", "filed"))
        data["followUps"] = [{"id": k, "label": v} for k, v in FOLLOW_UPS.items()]
    return data


def _totals(claims):
    def add(bucket, items):
        for item in items or []:
            if item.get("amount"):
                bucket[item["currency"]] = round(bucket.get(item["currency"], 0) + float(item["amount"]), 2)
    open_owed, recovered = {}, {}
    for claim in claims:
        if claim._status in ("found", "filed"):
            add(open_owed, claim._owed)
        if claim._status == "paid":
            add(recovered, claim._recovered)
    return {"open": [{"amount": a, "currency": c} for c, a in open_owed.items()],
            "recovered": [{"amount": a, "currency": c} for c, a in recovered.items()],
            "count": len(claims), "openCount": sum(1 for c in claims if c._status in ("found", "filed"))}


def _fail(message, status=400, code="bad_request"):
    return jsonify({"error": message, "code": code}), status


def _own_claim(claim_id):
    claim = db.session.get(Claim, claim_id)
    if claim is None or claim._user_id != g.user_id:
        return None
    return claim


def _facts_from_request(data):
    """The traveler's report, on top of what Flyby already knows about the trip's flight."""
    facts = {}
    trip = _user_trip(g.user_id, data.get("tripId")) if data.get("tripId") else None
    if trip is not None:
        legs = trip_legs(trip.read_client())
        leg = next((l for l in legs if l["leg"] == (data.get("leg") or "outbound")), legs[0] if legs else None)
        if leg:
            facts.update({k: v for k, v in leg.items() if k != "leg"})
    for key, value in data.items():
        if key in ("tripId", "leg") or value in (None, ""):
            continue
        facts[key] = value
    return facts, trip


@claims_api.route('', methods=['GET'])
@token_required()
def list_claims():
    """The traveler's claims, newest first; ``?scope=company`` for a company admin: everyone's."""
    if request.args.get("scope") == "company":
        from api.company_api import _membership
        _profile, company, role = _membership(g.current_user)
        if role != "admin":
            return _fail("Only your company's admins can see everyone's claims.", 403, "not_company_admin")
        rows = Claim.query.filter_by(_company_id=company.id).order_by(Claim._created_at.desc()).limit(500).all()
        from model.user import User
        names = {u.uuid: u.name for u in User.query.filter(User._uuid.in_({r._user_id for r in rows})).all()} if rows else {}
        claims = [{**client_claim(r), "traveler": names.get(r._user_id)} for r in rows]
        return jsonify({"claims": claims, "totals": _totals(rows), "company": company._name})
    rows = Claim.query.filter_by(_user_id=g.user_id).order_by(Claim._created_at.desc()).limit(500).all()
    return jsonify({"claims": [client_claim(r) for r in rows], "totals": _totals(rows)})


@claims_api.route('/status', methods=['GET'])
@token_required()
def claims_status():
    from api.duffel import is_configured
    return jsonify({"airlineChanges": is_configured(), "flightStatus": flight_status_configured(),
                    "rulesChecked": rules.CHECKED})


@claims_api.route('/check', methods=['POST'])
@token_required()
def check_claim():
    """What's owed for a disruption. Saves nothing."""
    facts, _trip = _facts_from_request(request.get_json(silent=True) or {})
    result = rules.evaluate(facts)
    result["channel"] = filing_channel(result["facts"].get("carrier"), result["facts"].get("airline"),
                                       result["facts"].get("kind") or "", result) if result["entitlements"] else None
    return jsonify(result)


@claims_api.route('', methods=['POST'])
@token_required()
def create_claim():
    """Save a claim the traveler reported. Only when something is owed."""
    data = request.get_json(silent=True) or {}
    facts, trip = _facts_from_request(data)
    if data.get("tripId") and trip is None:
        return _fail("That trip isn't yours or no longer exists.", 404, "no_trip")
    result = rules.evaluate(facts)
    if not result["entitlements"]:
        return _fail("Nothing is owed for this under the rules that cover the flight, so there's no claim to keep.",
                     422, "nothing_owed")
    claim = save_claim(g.current_user, facts, source="traveler", trip=trip, result=result)
    if claim is None:
        return _fail("Couldn't save the claim. Try again.", 500, "not_saved")
    return jsonify({"claim": client_claim(claim, g.current_user, detail=True)}), 201


@claims_api.route('/<claim_id>', methods=['GET'])
@token_required()
def get_claim(claim_id):
    claim = _own_claim(claim_id)
    if claim is None:
        return _fail("No such claim.", 404, "not_found")
    return jsonify({"claim": client_claim(claim, g.current_user, detail=True)})


@claims_api.route('/<claim_id>', methods=['PATCH'])
@token_required()
def update_claim(claim_id):
    """Record what happened with the airline, or correct the facts (Flyby re-checks what's owed)."""
    claim = _own_claim(claim_id)
    if claim is None:
        return _fail("No such claim.", 404, "not_found")
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "").strip()
    if action == "filed":
        claim._status = "filed"
        claim._filed_at = utcnow()
        claim._filed_via = (data.get("via") or "airline_form")[:30]
        claim._airline_reference = (str(data.get("reference") or "").strip()[:80]) or claim._airline_reference
        claim.add_event("filed", "Sent to the airline" + (f" (reference {claim._airline_reference})."
                                                          if claim._airline_reference else "."))
    elif action == "paid":
        amount = _num(data.get("amount"))
        currency = str(data.get("currency") or (claim._owed or [{}])[0].get("currency") or "USD").upper()[:3]
        if amount is None or amount <= 0:
            return _fail("Enter the amount the airline paid.", 400, "amount_required")
        claim._status = "paid"
        claim._paid_at = utcnow()
        claim._recovered = [{"amount": round(amount, 2), "currency": currency}]
        claim.add_event("paid", f"The airline paid {rules.money(amount, currency)}.")
    elif action == "denied":
        claim._status = "denied"
        reason = str(data.get("reason") or "").strip()[:200]
        claim.add_event("denied", "The airline refused" + (f": {reason}" if reason else "."))
    elif action == "close":
        claim._status = "closed"
        claim.add_event("closed", "You stopped pursuing this claim.")
    elif action == "reopen":
        claim._status = "filed" if claim._filed_at else "found"
        claim.add_event("reopened", "Reopened.")
    elif isinstance(data.get("facts"), dict):
        facts = {**(claim._facts or {}), **{k: v for k, v in data["facts"].items() if k != "kind"}}
        result = rules.evaluate(facts)
        claim._facts, claim._result, claim._owed = facts, result, result["owed"]
        claim.add_event("updated", f"Details updated. {result['summary']}")
    else:
        return _fail("Nothing to change.", 400, "no_action")
    if claim._status not in STATUSES:
        claim._status = "found"
    db.session.commit()
    return jsonify({"claim": client_claim(claim, g.current_user, detail=True)})


@claims_api.route('/<claim_id>/follow-up', methods=['POST'])
@token_required()
def claim_follow_up(claim_id):
    claim = _own_claim(claim_id)
    if claim is None:
        return _fail("No such claim.", 404, "not_found")
    data = request.get_json(silent=True) or {}
    response = data.get("response")
    if response not in FOLLOW_UPS:
        return _fail("Choose what the airline said.", 400, "bad_response")
    paid = {"amount": _num(data.get("amount")), "currency": data.get("currency")} if data.get("amount") else None
    letter = follow_up(claim, g.current_user, response, paid)
    claim.add_event("follow_up", f"Follow-up written: {FOLLOW_UPS[response].lower()}.")
    db.session.commit()
    return jsonify({"followUp": letter, "claim": client_claim(claim, g.current_user, detail=True)})


@claims_api.route('/<claim_id>/refund/quote', methods=['POST'])
@token_required()
def claim_refund_quote(claim_id):
    claim = _own_claim(claim_id)
    if claim is None:
        return _fail("No such claim.", 404, "not_found")
    trip = _user_trip(g.user_id, claim._trip_id)
    try:
        quote = refund_quote(claim, trip)
    except RefundError as error:
        return _fail(error.message, error.status, error.code)
    return jsonify({"quote": {**quote, "toLabel": REFUND_TO.get(quote.get("to"), quote.get("to"))},
                    "claim": client_claim(claim, g.current_user, detail=True)})


@claims_api.route('/<claim_id>/refund/confirm', methods=['POST'])
@token_required()
def claim_refund_confirm(claim_id):
    claim = _own_claim(claim_id)
    if claim is None:
        return _fail("No such claim.", 404, "not_found")
    data = request.get_json(silent=True) or {}
    if data.get("confirm") is not True:
        return _fail("Confirm that you want to cancel the flight for a refund.", 400, "confirm_required")
    trip = _user_trip(g.user_id, claim._trip_id)
    try:
        refund_confirm(claim, trip, g.current_user, data.get("quoteId"))
    except RefundError as error:
        return _fail(error.message, error.status, error.code)
    return jsonify({"claim": client_claim(claim, g.current_user, detail=True)})
