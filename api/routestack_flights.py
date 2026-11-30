"""
Flyby AI — the airlines Duffel can't sell, through RouteStack.

Duffel stays the flight supplier. A few airlines (United and Emirates by
default; set ``ROUTESTACK_FLIGHT_AIRLINES``) are sold through RouteStack
instead, and their fares join Duffel's in one result list, ranked together.

When RouteStack has fares on one of those airlines for a search, only its fares
are shown for that airline, so the same flight never appears twice with two
prices and two ways to pay. When it has none (it carries no Emirates round
trips on some routes, and no premium economy), Duffel's fares on that airline
stay, so the airline doesn't vanish from the results. The deciding airline is
the one selling the ticket: the first flight's carrier, Duffel's "owner".

    search      /mcp/flight/search (filtered to those airlines) -> /api/duffel/search
    checkout    /mcp/flight/get-payment-url                     -> /api/duffel/checkout
    confirmed?  /mcp/hotel/list-bookings (module FLIGHT)        -> /api/duffel/checkout/status

RouteStack is the merchant of record. The traveler enters passenger details and
pays on RouteStack's hosted page, so there's no "book" call: a flight counts as
booked only once RouteStack lists the booking with a confirmation number.

Flight checkout skips ``/mcp/flight/revalidate``. RouteStack's checkout reprices
the fare itself, and its docs warn that pricing the same fare twice makes the
booking fail. The price shown is the search price, and the dialog says
RouteStack confirms the final price.

Everything shown is what RouteStack returned; nothing is filled in. A flight id
(``rsf1.``) carries the itinerary RouteStack priced and the search it came from,
compressed and signed with the app's secret key. RouteStack needs that same
itinerary back at checkout, so ids can't be edited on the way.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import zlib
from datetime import date, datetime

from flask import current_app

from api import routestack
from api.duffel import _day_offset, _time_label
from api.routestack import RouteStackError

logger = logging.getLogger(__name__)

FLIGHT_PREFIX = "rsf1."
DEFAULT_AIRLINES = "UA,EK"
# Names people type for those airlines ("show me Emirates").
AIRLINE_NAMES = {"UA": "united", "EK": "emirates"}
# RouteStack sells these cabins. Premium economy isn't one, so those searches
# stay on Duffel rather than come back in the wrong cabin.
CABINS = {"economy": "Economy", "business": "Business", "first": "First"}
CACHE_SECONDS = 300
MAX_ID_BYTES = 64 * 1024

# One search's results for a few minutes, so changing the sort or reopening the
# planner doesn't run (and pay for) the same RouteStack search again.
_CACHE = {}
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Which airlines go through RouteStack
# ---------------------------------------------------------------------------

def airlines():
    """The IATA codes sold through RouteStack, or an empty set when it's off."""
    if not routestack.is_configured():
        return set()
    raw = current_app.config.get("ROUTESTACK_FLIGHT_AIRLINES")
    if raw is None:
        raw = DEFAULT_AIRLINES
    return {code.strip().upper() for code in str(raw).split(",") if code.strip()}


def enabled():
    return bool(airlines())


def is_flight_id(value):
    return isinstance(value, str) and value.startswith(FLIGHT_PREFIX)


def wanted_for(airline_filter, cabin_class):
    """
    The RouteStack airlines worth searching for this request.

    None of them when the cabin isn't one RouteStack sells, or when the traveler
    asked for a different airline. A search the results can't use costs a
    RouteStack credit for nothing.
    """
    codes = airlines()
    if not codes or (cabin_class or "economy") not in CABINS:
        return set()
    if not airline_filter:
        return codes
    needle = str(airline_filter).strip().lower()
    matched = {c for c in codes if needle == c.lower()
               or (AIRLINE_NAMES.get(c) and (needle in AIRLINE_NAMES[c] or AIRLINE_NAMES[c] in needle))}
    # An airline configured here without a known name can't be ruled out by name.
    unknown = {c for c in codes if c not in AIRLINE_NAMES}
    return matched or unknown


# ---------------------------------------------------------------------------
# Flight ids
# ---------------------------------------------------------------------------

def _signature(body):
    key = (current_app.config.get("SECRET_KEY") or "").encode()
    digest = hmac.new(key, f"rsf1:{body}".encode(), hashlib.sha256).digest()[:18]
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _encode(data):
    raw = zlib.compress(json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode(), 9)
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{FLIGHT_PREFIX}{body}.{_signature(body)}"


def _decode(value):
    """The search and itinerary inside a flight id, or None if it isn't one of ours."""
    if not is_flight_id(value) or len(value) > MAX_ID_BYTES:
        return None
    body, _, signature = value[len(FLIGHT_PREFIX):].rpartition(".")
    if not body or not hmac.compare_digest(signature, _signature(body)):
        return None
    try:
        unzip = zlib.decompressobj()
        raw = unzip.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)), MAX_ID_BYTES)
        if unzip.unconsumed_tail:
            return None
        data = json.loads(raw)
    except (ValueError, TypeError, zlib.error):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("it"), dict) or not data.get("o") or not data.get("d"):
        return None
    return data


# ---------------------------------------------------------------------------
# RouteStack itinerary -> Flyby's flight shape (the same one Duffel offers use)
# ---------------------------------------------------------------------------

def _moment(value):
    try:
        return datetime.fromisoformat(str(value or "")[:19])
    except ValueError:
        return None


def _minutes_label(minutes):
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes else ""


def _count(allowances):
    """'2PC' / '1 Piece' -> 2 / 1. Weights and 'Small Bag' don't say a count."""
    for entry in allowances or []:
        if (entry.get("type") or "Adult").lower().startswith("adult"):
            match = re.match(r"^\s*(\d+)\s*(pc|pcs|piece|pieces)\s*$", str(entry.get("value") or ""), re.I)
            return int(match.group(1)) if match else None
    return None


def _leg(segments):
    """The traveler-facing facts about one direction, as ``duffel._slice_summary`` gives them."""
    first, last = segments[0], segments[-1]
    layovers = []
    for arriving, departing in zip(segments, segments[1:]):
        landed, leaves = _moment(arriving.get("arrivalTime")), _moment(departing.get("departureTime"))
        if landed and leaves and leaves >= landed:
            layovers.append({"airport": arriving.get("arrival") or "",
                             "minutes": int((leaves - landed).total_seconds() // 60)})
    try:
        flown = sum(int(s.get("triptime")) for s in segments)
    except (TypeError, ValueError):
        flown = None
    # Each segment's time in the air plus the time on the ground between them.
    # Departure and arrival are local times, so their difference isn't the length.
    minutes = flown + sum(l["minutes"] for l in layovers) if flown and len(layovers) == len(segments) - 1 else None
    code = (first.get("flightCode") or "").upper()
    return {
        "flightNumber": f"{code}{first.get('flightNumber') or ''}",
        "airline": first.get("airline") or code,
        "airlineCode": code,
        "departTime": _time_label(first.get("departureTime")),
        "arriveTime": _time_label(last.get("arrivalTime")),
        "departingAt": first.get("departureTime"),
        "arrivingAt": last.get("arrivalTime"),
        "arriveDayOffset": _day_offset(first.get("departureTime"), last.get("arrivalTime")),
        "duration": _minutes_label(minutes),
        "durationMinutes": minutes,
        "layovers": layovers,
        "stops": len(segments) - 1,
        "stopCities": [s.get("arrival") for s in segments[:-1] if s.get("arrival")],
        "origin": first.get("departure") or "",
        "destination": last.get("arrival") or "",
    }


def _fare_rules(itinerary):
    """
    Changes and refunds, when RouteStack says.

    Its fares sometimes come with every rule false and no currency, including
    fares that do allow changes. That's "not stated", so those are reported as
    unknown rather than as "no".
    """
    rules = next((p for p in itinerary.get("penaltydetails") or []
                  if (p.get("paxType") or "Adult").lower().startswith("adult")), None) or {}
    stated = bool(rules.get("currency")) or any(rules.get(k) for k in ("changePenaltyAmount", "refundPenaltyAmount"))
    changeable = rules.get("changeAllowed") if stated and isinstance(rules.get("changeAllowed"), bool) else None
    refundable = rules.get("refundAllowed") if stated and isinstance(rules.get("refundAllowed"), bool) else None
    return changeable, refundable


def _normalize(itinerary, search):
    segments = [s for s in itinerary.get("flights") or [] if isinstance(s, dict)]
    out_segments = [s for s in segments if int(s.get("legindicator") or 0) == 0]
    back_segments = [s for s in segments if int(s.get("legindicator") or 0) == 1]
    if not out_segments:
        return None
    price = routestack._f(itinerary.get("ourprice")) or routestack._f(itinerary.get("showOurprice"))
    if not price or price <= 0:
        return None
    out = _leg(out_segments)
    back = _leg(back_segments) if back_segments else None
    if search.get("r") and not back:
        return None  # a round-trip search should only return round-trip fares
    changeable, refundable = _fare_rules(itinerary)
    brand = (out_segments[0].get("fareFamily") or "").strip()
    flight = {
        "id": _encode({**search, "it": itinerary}),
        "passengerIds": [],
        "expiresAt": None,
        "airline": out["airline"],
        "airlineLogo": None,
        "airlineCode": out["airlineCode"],
        "flightNumber": out["flightNumber"],
        "departTime": out["departTime"],
        "arriveTime": out["arriveTime"],
        "departureTime": out["departTime"],
        "arrivalTime": out["arriveTime"],
        "departingAt": out["departingAt"],
        "arrivingAt": out["arrivingAt"],
        "arriveDayOffset": out["arriveDayOffset"],
        "duration": out["duration"],
        "durationMinutes": out["durationMinutes"],
        "layovers": out["layovers"],
        "stops": out["stops"],
        "stopCity": out["stopCities"][0] if out["stopCities"] else None,
        "stopCities": out["stopCities"],
        "price": round(price, 2),
        "totalAmount": f"{price:.2f}",
        "currency": search.get("cur") or "USD",
        "origin": out["origin"],
        "destination": out["destination"],
        "cabinClass": search.get("cab") or "economy",
        "passengerCount": search.get("n") or 1,
        "tripType": "round_trip" if back else "one_way",
        # RouteStack's checkout asks for passport details itself when needed.
        "identityDocumentsRequired": False,
        "source": "routestack",
        "fareBrand": brand.title() if brand.isupper() else (brand or None),
        "changeable": changeable,
        "changeFee": None,
        "refundable": refundable,
        "refundFee": None,
        "checkedBags": _count(out_segments[0].get("checkInBaggage")),
        "carryOnBags": _count(out_segments[0].get("cabinBaggage")),
        "emissionsKg": None,
    }
    if back:
        flight.update({
            "returnFlightNumber": back["flightNumber"],
            "returnDepartTime": back["departTime"],
            "returnArriveTime": back["arriveTime"],
            "returnDepartingAt": back["departingAt"],
            "returnArrivingAt": back["arrivingAt"],
            "returnArriveDayOffset": back["arriveDayOffset"],
            "returnDuration": back["duration"],
            "returnDurationMinutes": back["durationMinutes"],
            "returnLayovers": back["layovers"],
            "returnStops": back["stops"],
            "returnStopCities": back["stopCities"],
            "returnOrigin": back["origin"],
            "returnDestination": back["destination"],
        })
    return flight


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def search(origin, destination, departure_date, return_date=None, passengers=1,
           cabin_class="economy", codes=None):
    """
    RouteStack's fares on the given airlines (default: all of them), cheapest first.

    Returns a list (possibly empty), or None when RouteStack couldn't be reached.
    Read-only: nothing is held or charged.
    """
    codes = sorted(airlines() if codes is None else codes)
    cabin = CABINS.get(cabin_class or "economy")
    if not codes or not cabin or not origin or not destination or not departure_date:
        return []
    try:
        adults = max(1, min(int(passengers or 1), 9))
        if date.fromisoformat(str(departure_date)[:10]) < date.today():
            return []
    except (TypeError, ValueError):
        return []
    round_trip = bool(return_date)
    key = (origin, destination, departure_date, return_date or "", adults, cabin, tuple(codes))
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return list(hit[1])

    body = {
        "type": "RoundTrip" if round_trip else "OneWay",
        "tripType": "RoundTrip" if round_trip else "OneWay",
        "origin": origin, "destination": destination, "departureDate": departure_date,
        "adults": adults, "children": 0, "infants": 0, "cabin": cabin,
        "page": 1, "limit": 1000, "preferredAirlines": codes,
    }
    if round_trip:
        body["returnDate"] = return_date
    try:
        data = routestack._post("/mcp/flight/search", body)
    except RouteStackError as error:
        if error.reason == "request_failed":
            return []  # RouteStack answered: nothing on sale for this search
        logger.warning("RouteStack flight search failed: %s", error.reason)
        return None

    search_ref = {
        "o": origin, "d": destination, "dd": departure_date, "r": return_date or None,
        "n": adults, "cab": (cabin_class or "economy"), "cur": data.get("currency") or "USD",
        "c": data.get("correlationId") or "", "sf": data.get("searchFilterObj"),
    }
    wanted = set(codes)
    flights = []
    for itinerary in data.get("result") or []:
        if not isinstance(itinerary, dict):
            continue
        flight = _normalize(itinerary, search_ref)
        # Sold by one of those airlines, not just connecting onto one: an
        # itinerary another airline sells is Duffel's to sell.
        if flight and flight["airlineCode"] in wanted:
            flights.append(flight)

    # Same rule as Duffel's search: keep to the airports asked for when any
    # fare does, rather than a nearby airport in the same city.
    exact = [f for f in flights if f["origin"] == origin and f["destination"] == destination]
    if exact:
        flights = exact
    if round_trip:
        home = [f for f in flights if f.get("returnOrigin") == destination and f.get("returnDestination") == origin]
        if home:
            flights = home
    flights.sort(key=lambda f: f["price"])

    with _CACHE_LOCK:
        for stale in [k for k, (at, _) in _CACHE.items() if time.time() - at >= CACHE_SECONDS]:
            _CACHE.pop(stale, None)
        _CACHE[key] = (time.time(), flights)
    return list(flights)


def merge(duffel_offers, routestack_offers, airline=None):
    """
    One list from both suppliers, cheapest first.

    For each airline RouteStack has fares on, Duffel's fares on that airline
    are left out, so those flights appear once, with RouteStack's price and
    checkout. Every other Duffel fare stays. ``airline`` narrows RouteStack's
    fares the way Duffel's search narrows its own.
    """
    extra = list(routestack_offers or [])
    if airline:
        needle = str(airline).strip().lower()
        extra = [f for f in extra if needle == (f.get("airlineCode") or "").lower()
                 or needle in (f.get("airline") or "").lower()]
    from_routestack = {(f.get("airlineCode") or "").upper() for f in extra}
    combined = [o for o in duffel_offers or [] if (o.get("airlineCode") or "").upper() not in from_routestack]
    combined.extend(extra)
    combined.sort(key=lambda f: f["price"])
    return combined


def describe(flight_id):
    """The flight inside an id, as search returned it (for a second look before checkout)."""
    ref = _decode(flight_id)
    if not ref:
        return None
    search_ref = {k: v for k, v in ref.items() if k != "it"}
    return _normalize(ref["it"], search_ref)


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------

def start_checkout(flight_id, user_id=None, metadata=None):
    """
    RouteStack's hosted checkout link for this flight. Returns ``(checkout, reason)``.

    Nothing is held or charged here: the traveler enters passenger details and
    pays on RouteStack's page, which confirms the price first.
    """
    if not routestack.is_configured():
        return None, "not_configured"
    ref = _decode(flight_id)
    if not ref:
        return None, "missing_flight"
    try:
        if date.fromisoformat(str(ref["dd"])[:10]) < date.today():
            return None, "flight_unavailable"
    except (TypeError, ValueError, KeyError):
        return None, "missing_flight"
    round_trip = bool(ref.get("r"))
    body = {
        "flight": ref["it"],
        "origin": ref["o"], "destination": ref["d"], "departureDate": ref["dd"],
        "adults": ref.get("n") or 1, "children": 0, "infants": 0,
        "currency": ref.get("cur") or "USD",
        "type": "RoundTrip" if round_trip else "OneWay",
        "tripType": "RoundTrip" if round_trip else "OneWay",
    }
    if round_trip:
        body["returnDate"] = ref["r"]
    if ref.get("c"):
        body["correlationId"] = ref["c"]
    if ref.get("sf"):
        body["searchFilterObj"] = ref["sf"]
    if user_id:
        body["routestack_external_userid"] = str(user_id)
    if metadata:
        body["routestack_metadata"] = metadata
    try:
        data = routestack._post("/mcp/flight/get-payment-url", body)
    except RouteStackError as error:
        return None, "flight_unavailable" if error.reason == "request_failed" else error.reason
    url = data.get("url") or (data.get("result") or {}).get("url")
    if not url or not str(url).startswith("https://"):
        return None, "bad_response"
    price = routestack._f(ref["it"].get("ourprice")) or 0.0
    return {"checkoutUrl": url, "totalPrice": round(price, 2), "currency": ref.get("cur") or "USD"}, None


# ---------------------------------------------------------------------------
# Was it booked?
# ---------------------------------------------------------------------------

def _first_departure(title):
    """RouteStack titles a flight booking with its stops as JSON: the first is where it leaves from."""
    try:
        points = json.loads(title or "")
    except (TypeError, ValueError):
        return None
    if isinstance(points, list) and points and isinstance(points[0], dict):
        return (str(points[0].get("code") or "").upper(), str(points[0].get("datetime") or "")[:16])
    return None


def find_booking(flight_id, family_name=None):
    """
    The confirmed RouteStack booking for this flight, if the traveler has paid.

    Matched on where and when the flight leaves (to the minute) and, when known,
    the traveler's surname. Returns ``(order, reason)`` in the shape a Duffel
    order is reported in; ``order`` is None while RouteStack hasn't confirmed one.
    """
    if not routestack.is_configured():
        return None, "not_configured"
    ref = _decode(flight_id)
    if not ref:
        return None, "missing_flight"
    segments = [s for s in ref["it"].get("flights") or [] if isinstance(s, dict)]
    if not segments:
        return None, "missing_flight"
    leaves = ((segments[0].get("departure") or "").upper(), str(segments[0].get("departureTime") or "")[:16])
    day = leaves[1][:10]
    try:
        data = routestack._post("/mcp/hotel/list-bookings",
                                {"status": "UPCOMING", "module": "FLIGHT", "limit": 50, "offset": 0})
    except RouteStackError as error:
        return None, error.reason
    surname = (family_name or "").strip().lower()
    for booking in (data.get("result") or {}).get("bookings") or []:
        if (booking.get("module") or "").upper() != "FLIGHT":
            continue
        departure = _first_departure(booking.get("title"))
        if departure != leaves and not (departure is None and routestack._booking_day(booking.get("startDate")) == day):
            continue
        guest = (booking.get("guestName") or "").strip()
        if surname and surname not in guest.lower():
            continue
        if not surname and departure is None:
            continue  # a date alone isn't enough to call it this traveler's flight
        amount = routestack._f(booking.get("amount")) or 0.0
        given, _, family = guest.rpartition(" ")
        return {
            "id": booking.get("orderId"),
            "bookingReference": booking.get("confirmation_number") or booking.get("orderId"),
            "totalAmount": f"{amount:.2f}",
            "totalCurrency": booking.get("currency") or ref.get("cur") or "USD",
            "passengers": [{"given_name": given, "family_name": family}] if guest else [],
            "provider": "routestack",
        }, None
    return None, None
