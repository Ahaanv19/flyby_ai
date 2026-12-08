"""
Flyby AI — hotels through RouteStack (routestack.ai, run by Custom Travel Solutions).

Hotels come from here whenever ROUTESTACK_API_KEY and ROUTESTACK_API_SECRET
are set; otherwise ``/api/stays`` uses Duffel Stays as before. Flights stay on
Duffel, except the airlines Duffel can't sell (``api.routestack_flights``),
which use the auth and plumbing below.

The flow, and how it maps onto the hotel endpoints the app already calls:

    search      /mcp/hotel/search-destinations + search-hotels  -> /api/stays/search
    rates       /mcp/hotel/get-rooms-and-rates                  -> /api/stays/rates
    quote       /mcp/hotel/revalidate (live price + cancellation)-> /api/stays/quote
    checkout    revalidate + /mcp/hotel/get-payment-url         -> /api/stays/checkout
    confirmed?  /mcp/hotel/list-bookings                        -> /api/stays/checkout/status

RouteStack is the merchant of record. The traveler pays on RouteStack's own
hosted checkout (Stripe) — Flyby never sees the card — so there is no "book"
call here: Flyby hands over a checkout link, and a hotel only counts as
reserved once RouteStack lists the booking with a confirmation number.

Nothing here invents a hotel or a price. Every hotel, rate and amount is what
RouteStack returned; when it returns nothing, the caller gets ``None`` and a
reason, and the app shows no hotel.

RouteStack's search steps share a session (``correlationId`` + ``token``) that
must be sent on every later step. Rather than keep that on the server, the ids
handed to the app carry it: a hotel id is ``rs1.<base64url json>`` and a rate id
``rsr1.<...>``. They hold only that session and the stay's dates — no
credentials — and the partner token is added here on every call.
"""

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import date, datetime

import requests
from flask import current_app

from api.duffel_stays import coordinates_for

logger = logging.getLogger(__name__)

TIMEOUT = 45
SEARCH_LIMIT = 60
HOTEL_PREFIX = "rs1."
RATE_PREFIX = "rsr1."

# The partner JWT lasts 24h; renew a little early. One per process is plenty.
_TOKEN = {"value": None, "expires": 0.0}
# City name -> RouteStack destination, so repeat searches skip the lookup.
_DESTINATIONS = {}

_BOARD = {
    "roomonly": "room_only",
    "breakfast": "breakfast",
    "bedandbreakfast": "breakfast",
    "halfboard": "half_board",
    "fullboard": "full_board",
    "allinclusive": "all_inclusive",
}


class RouteStackError(Exception):
    def __init__(self, reason, message="", code=None):
        super().__init__(message or reason)
        self.reason = reason
        self.message = message
        self.code = code      # RouteStack's own code, e.g. 5148 = the offer expired


# ---------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------

def is_configured():
    try:
        cfg = current_app.config
    except RuntimeError:
        return False
    return bool(cfg.get("ROUTESTACK_API_KEY") and cfg.get("ROUTESTACK_API_SECRET"))


def is_hotel_id(value):
    return isinstance(value, str) and value.startswith(HOTEL_PREFIX)


def is_rate_id(value):
    return isinstance(value, str) and value.startswith(RATE_PREFIX)


def _base():
    return current_app.config.get("ROUTESTACK_ENDPOINT") or "https://mcp.routestack.ai"


def _encode(prefix, data):
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    return prefix + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(prefix, value, required):
    if not isinstance(value, str) or not value.startswith(prefix):
        return None
    body = value[len(prefix):]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or any(not data.get(key) for key in required):
        return None
    return data


def _partner_token(force=False):
    """A bearer JWT for /mcp/* calls, signed with the API secret (never sent)."""
    if not force and _TOKEN["value"] and time.time() < _TOKEN["expires"]:
        return _TOKEN["value"]
    key = current_app.config["ROUTESTACK_API_KEY"]
    secret = current_app.config["ROUTESTACK_API_SECRET"]
    timestamp = int(time.time())
    nonce = str(uuid.uuid4())
    digest = hmac.new(secret.encode(), f"{key}:{timestamp}:{nonce}".encode(), hashlib.sha256).digest()
    signature = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    try:
        response = requests.post(
            f"{_base()}/mcp/auth/partner-token",
            json={"apiKey": key, "timestamp": timestamp, "nonce": nonce, "hmac": signature},
            timeout=TIMEOUT,
        )
    except requests.RequestException as error:
        logger.warning("RouteStack auth unreachable: %s", error)
        raise RouteStackError("network_error")
    if response.status_code == 402:
        raise RouteStackError("quota_exhausted")
    if response.status_code != 200:
        logger.warning("RouteStack auth refused: HTTP %s", response.status_code)
        raise RouteStackError("not_configured")
    token = (response.json() or {}).get("token")
    if not token:
        raise RouteStackError("bad_response")
    _TOKEN["value"] = token
    _TOKEN["expires"] = time.time() + 23 * 3600
    return token


def _post(path, body):
    """POST to RouteStack. Returns the parsed body; raises RouteStackError."""
    for attempt in (0, 1):
        headers = {"Authorization": f"Bearer {_partner_token(force=attempt == 1)}"}
        try:
            response = requests.post(f"{_base()}{path}", json=body, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as error:
            logger.warning("RouteStack %s unreachable: %s", path, error)
            raise RouteStackError("network_error")
        if response.status_code == 401 and attempt == 0:
            continue  # token expired early — sign in again once
        if response.status_code == 402:
            raise RouteStackError("quota_exhausted")
        try:
            data = response.json()
        except ValueError:
            raise RouteStackError("bad_response")
        if response.status_code >= 300 or data.get("success") is False:
            logger.info("RouteStack %s: HTTP %s code=%s %s", path, response.status_code,
                        data.get("code"), str(data.get("message"))[:160])
            raise RouteStackError("request_failed", str(data.get("message") or ""), code=data.get("code"))
        return data
    raise RouteStackError("not_configured")


def _f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _nights(check_in, check_out):
    try:
        return max(1, (date.fromisoformat(check_out[:10]) - date.fromisoformat(check_in[:10])).days)
    except (TypeError, ValueError):
        return 1


def _valid_dates(check_in, check_out):
    try:
        start, end = date.fromisoformat(check_in[:10]), date.fromisoformat(check_out[:10])
    except (TypeError, ValueError):
        return False
    return end > start >= date.today()


def _occupancy(adults, rooms):
    adults = max(1, int(adults or 1))
    rooms = max(1, min(int(rooms or 1), adults))
    split = [adults // rooms + (1 if i < adults % rooms else 0) for i in range(rooms)]
    return [{"adults": n, "children": 0, "childAges": []} for n in split]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def _destination(city, iata_code):
    """RouteStack's id for the city (it returns cities without coordinates)."""
    query = (city or "").split(",")[0].strip() or (iata_code or "").strip()
    if not query:
        return None
    cache_key = query.lower()
    if cache_key in _DESTINATIONS:
        return _DESTINATIONS[cache_key]
    data = _post("/mcp/hotel/search-destinations", {"query": query, "type": "DESTINATION"})
    results = [r for r in (data.get("result") or []) if isinstance(r, dict) and r.get("id")]
    cities = [r for r in results if (r.get("type") or "").lower() == "city"]
    exact = [r for r in cities if (r.get("fullName") or "").lower().startswith(query.lower() + ",")]
    chosen = (exact or cities or results or [None])[0]
    if chosen:
        _DESTINATIONS[cache_key] = {"id": chosen["id"], "type": chosen.get("type") or "City"}
    return _DESTINATIONS.get(cache_key)


def _normalize_hotel(hotel, session, centre_kind):
    nights = _nights(session["ci"], session["co"])
    total = _f(hotel.get("ourprice")) or 0.0
    address = (hotel.get("contact") or {}).get("address") or {}
    city_name = ((address.get("city") or {}).get("name")) or ""
    reviews = hotel.get("reviews") or {}
    score = _f(reviews.get("rating"))
    if score is not None and score > 5:
        score = score / 2  # some suppliers score out of 10; the UI shows out of 5
    stars = _f(hotel.get("starRating"))
    distance = _f(hotel.get("distancekm"))
    facilities = [f.get("name") for f in (hotel.get("facilities") or []) if isinstance(f, dict) and f.get("name")]
    ref = dict(session, h=str(hotel.get("id")), n=hotel.get("name") or "", p=_f(hotel.get("publishedRate")))
    return {
        "id": _encode(HOTEL_PREFIX, ref),
        "accommodationId": str(hotel.get("id")),
        "name": hotel.get("name") or "",
        "area": city_name,
        "address": ", ".join(p for p in [address.get("line1"), city_name] if p),
        "chain": hotel.get("chain") or None,
        "brand": None,
        "pricePerNight": round(total / nights, 2) if total else 0.0,
        "totalPrice": round(total, 2),
        "totalAmount": f"{total:.2f}",
        "currency": session.get("cur") or "USD",
        "dueAtAccommodation": 0.0,
        "nights": nights,
        "checkInDate": session["ci"],
        "checkOutDate": session["co"],
        "starRating": stars,
        "reviewScore": score,
        "rating": round(score, 1) if score is not None else (stars or 0),
        "reviewCount": int(reviews.get("count") or 0),
        "images": [hotel["heroImage"]] if hotel.get("heroImage") else [],
        "amenities": facilities[:12] or list(hotel.get("mainamenity") or []),
        "description": "",
        "distanceKm": round(distance, 1) if distance is not None else None,
        "distanceFrom": centre_kind if distance is not None else None,
        "expiresAt": None,
        "refundable": bool((hotel.get("options") or {}).get("refundable")),
        "source": "routestack",
    }


def search(iata_code, check_in, check_out, city=None, guests=1, rooms=1, limit=SEARCH_LIMIT):
    """
    Live hotels around the destination. Read-only.

    Returns ``(hotels, reason)`` — hotels sorted by RouteStack's own order
    (closest and best value first), or ``None`` with why there are none.
    """
    if not is_configured():
        return None, "not_configured"
    if not _valid_dates(check_in, check_out):
        return None, "invalid_dates"

    centre, location_reason = coordinates_for(iata_code, city)
    if centre is None:
        return None, location_reason or "location_unknown"

    try:
        destination = _destination(city, iata_code)
        if not destination:
            return None, "location_unknown"
        occupancy = _occupancy(guests, rooms)
        data = _post("/mcp/hotel/search-hotels", {
            "destinationId": destination["id"],
            "destinationType": destination["type"],
            "lat": centre[0],
            "long": centre[1],
            "checkIn": check_in[:10],
            "checkOut": check_out[:10],
            "roomCount": len(occupancy),
            "rooms": occupancy,
            "currency": "USD",
            "page": 1,
            "limit": max(1, min(int(limit or SEARCH_LIMIT), 50)),
        })
    except RouteStackError as error:
        return None, error.reason

    listing = data.get("result") or {}
    if not listing.get("token") or not listing.get("correlationId"):
        return None, "bad_response"
    session = {
        "t": listing["token"],
        "c": listing["correlationId"],
        "ci": check_in[:10],
        "co": check_out[:10],
        "o": occupancy,
        "cur": listing.get("currency") or "USD",
    }
    hotels = [
        _normalize_hotel(h, session, centre[3] if len(centre) > 3 else None)
        for h in (listing.get("result") or [])
        if isinstance(h, dict) and h.get("id") and (_f(h.get("ourprice")) or 0) > 0
    ]
    if not hotels:
        return None, "no_results"
    # RouteStack returns every match on the first page; keep the list the size Duffel's was.
    return hotels[:max(1, int(limit or SEARCH_LIMIT))], None


# ---------------------------------------------------------------------------
# Rooms and rates
# ---------------------------------------------------------------------------

def _normalize_rate(room, group, ref, currency):
    total = _f(room.get("totalRate")) or _f(room.get("ourprice")) or 0.0
    board_type = ((room.get("boardBasis") or {}).get("type") or "").replace("_", "").replace(" ", "").lower()
    rate_ref = dict(ref, rec=room.get("recommendationId"), rm=room.get("id"),
                    rn=room.get("name") or group.get("name") or "", pr=_f(room.get("publishedRate")))
    return {
        "id": _encode(RATE_PREFIX, rate_ref),
        "roomName": room.get("name") or group.get("type") or group.get("name") or "Room",
        "boardType": _BOARD.get(board_type, "room_only"),
        "totalPrice": round(total, 2),
        "totalAmount": f"{total:.2f}",
        "currency": currency,
        "taxAmount": None,          # RouteStack gives taxes at the price check
        "feeAmount": None,
        "dueAtAccommodation": 0.0,
        "paymentType": None,
        "paymentMethods": [],
        "loyaltyProgrammeRequired": False,
        # The exact deadline comes back from the price check (create_quote).
        "refundableUntil": None,
        "refundable": bool(room.get("refundable")),
        "cancellationTimeline": [],
        "conditions": [],
        "quantityAvailable": room.get("availability"),
        "expiresAt": None,
        "provider": "routestack",
    }


def fetch_rates(hotel_id):
    """Every bookable room and rate for one hotel from a search, cheapest first."""
    if not is_configured():
        return None, "not_configured"
    ref = _decode(HOTEL_PREFIX, hotel_id, ("h", "t", "c", "ci", "co"))
    if not ref:
        return None, "missing_search_result"
    occupancy = ref.get("o") or _occupancy(1, 1)
    try:
        data = _post("/mcp/hotel/get-rooms-and-rates", {
            "hotelId": ref["h"],
            "token": ref["t"],
            "correlationId": ref["c"],
            "checkIn": ref["ci"],
            "checkOut": ref["co"],
            "rooms": occupancy,
            "hotelName": ref.get("n") or "",
            **({"publishedRate": ref["p"]} if ref.get("p") else {}),
        })
    except RouteStackError as error:
        # An old search session is gone rather than broken.
        return None, "search_expired" if error.reason == "request_failed" else error.reason

    result = data.get("result") or {}
    # Later steps use the session as returned here.
    ref = dict(ref, t=result.get("token") or ref["t"], c=result.get("correlationId") or ref["c"])
    currency = ref.get("cur") or "USD"
    rates, seen = [], set()
    for group in result.get("groups") or []:
        for room in (group or {}).get("rooms") or []:
            if not room.get("recommendationId") or not room.get("id"):
                continue
            rate = _normalize_rate(room, group, ref, currency)
            if rate["totalPrice"] <= 0:
                continue
            key = (rate["roomName"], rate["boardType"], rate["refundable"], rate["totalPrice"])
            if key in seen:
                continue
            seen.add(key)
            rates.append(rate)
    rates.sort(key=lambda r: r["totalPrice"])
    hotel = {"id": hotel_id, "name": ref.get("n") or "", "checkInDate": ref["ci"],
             "checkOutDate": ref["co"], "nights": _nights(ref["ci"], ref["co"]), "source": "routestack"}
    return {"hotel": hotel, "rates": rates}, None


# ---------------------------------------------------------------------------
# Price check ("quote") and checkout
# ---------------------------------------------------------------------------

def _free_cancellation_until(policies):
    """The end of the window in which cancelling costs nothing, if there is one."""
    until = None
    for policy in policies or []:
        for rule in (policy or {}).get("rules") or []:
            value = _f(rule.get("estimatedValue"))
            if value is None:
                value = _f(rule.get("value"))
            if value == 0 and rule.get("end"):
                until = rule["end"] if until is None or rule["end"] > until else until
    return until


def _revalidate(ref):
    data = _post("/mcp/hotel/revalidate", {
        "hotelId": ref["h"],
        "recommendationId": ref["rec"],
        "token": ref["t"],
        "correlationId": ref["c"],
        **({"publishedRate": ref["pr"]} if ref.get("pr") else {}),
    })
    return data.get("result") or {}


def create_quote(rate_id):
    """
    Re-check a rate with the hotel and return its live total, taxes and
    cancellation terms. Reserves nothing and charges nothing.
    """
    if not is_configured():
        return None, "not_configured"
    ref = _decode(RATE_PREFIX, rate_id, ("h", "t", "c", "ci", "co", "rec", "rm"))
    if not ref:
        return None, "missing_rate"
    try:
        result = _revalidate(ref)
    except RouteStackError as error:
        if str(error.code) == "5148" or "expired" in (error.message or "").lower():
            # The search's offers timed out: the room may well still be there,
            # at a price only a fresh look at the rooms can give.
            return None, "offer_expired"
        return None, "rate_unavailable" if error.reason == "request_failed" else error.reason
    total = _f(result.get("totalRate")) or _f(result.get("ourprice"))
    if not total:
        return None, "rate_unavailable"
    occupancy = ref.get("o") or _occupancy(1, 1)
    return {
        "id": rate_id,
        "hotelName": ref.get("n") or "",
        "address": "",
        "checkInDate": ref["ci"],
        "checkOutDate": ref["co"],
        "nights": _nights(ref["ci"], ref["co"]),
        "totalPrice": round(total, 2),
        "totalAmount": f"{total:.2f}",
        "currency": result.get("currency") or ref.get("cur") or "USD",
        "taxAmount": _f(result.get("taxes")),
        "feeAmount": _f(result.get("fees")),
        "dueAtAccommodation": 0.0,
        "rooms": len(occupancy),
        "guestCount": sum(o.get("adults", 1) for o in occupancy),
        "refundableUntil": _free_cancellation_until(result.get("cancellationPolicies")),
        "provider": "routestack",
    }, None


def start_checkout(rate_id, user_id=None, metadata=None):
    """
    Re-check the rate, then get RouteStack's hosted checkout link for it.

    Nothing is reserved or charged here: the traveler enters the guest details
    and pays on RouteStack's page. Returns ``(checkout, reason)``.
    """
    if not is_configured():
        return None, "not_configured"
    ref = _decode(RATE_PREFIX, rate_id, ("h", "t", "c", "ci", "co", "rec", "rm"))
    if not ref:
        return None, "missing_rate"
    occupancy = ref.get("o") or _occupancy(1, 1)
    try:
        checked = _revalidate(ref)  # RouteStack requires this right before the link
        total = _f(checked.get("totalRate")) or _f(checked.get("ourprice"))
        if not total:
            return None, "rate_unavailable"
        body = {
            "hotelId": ref["h"],
            "recommendationId": ref["rec"],
            "roomId": ref["rm"],
            "token": ref["t"],
            "correlationId": ref["c"],
            "checkIn": ref["ci"],
            "checkOut": ref["co"],
            "rooms": occupancy,
            "travellers": [{"numOfAdults": o.get("adults", 1), "childAges": []} for o in occupancy],
            "hotelName": ref.get("n") or "",
        }
        if user_id:
            body["routestack_external_userid"] = str(user_id)
        if metadata:
            body["routestack_metadata"] = metadata
        data = _post("/mcp/hotel/get-payment-url", body)
    except RouteStackError as error:
        if str(error.code) == "5148" or "expired" in (error.message or "").lower():
            return None, "offer_expired"   # the search's offers timed out, not the room
        return None, "rate_unavailable" if error.reason == "request_failed" else error.reason
    url = data.get("url") or (data.get("result") or {}).get("url")
    if not url or not str(url).startswith("https://"):
        return None, "bad_response"
    return {
        "checkoutUrl": url,
        "totalPrice": round(total, 2),
        "currency": checked.get("currency") or ref.get("cur") or "USD",
        "refundableUntil": _free_cancellation_until(checked.get("cancellationPolicies")),
    }, None


# ---------------------------------------------------------------------------
# Was it booked?
# ---------------------------------------------------------------------------

def _booking_day(value):
    """RouteStack lists dates as "01 Jun 2027"."""
    for fmt in ("%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((value or "").strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _same_name(a, b):
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a == b or a in b or b in a)


def find_booking(rate_id, guest_family_name=None):
    """
    The confirmed RouteStack booking for this rate, if the traveler has paid.

    RouteStack's booking list doesn't carry Flyby's reference, so a booking is
    matched on everything that identifies the stay: the hotel, both dates and,
    when known, the guest's surname. Returns ``(booking, reason)``; ``booking``
    is ``None`` while RouteStack hasn't confirmed one.
    """
    if not is_configured():
        return None, "not_configured"
    ref = _decode(RATE_PREFIX, rate_id, ("h", "ci", "co"))
    if not ref:
        return None, "missing_rate"
    try:
        data = _post("/mcp/hotel/list-bookings", {"status": "UPCOMING", "module": "HOTEL", "limit": 50, "offset": 0})
    except RouteStackError as error:
        return None, error.reason
    surname = (guest_family_name or "").strip()
    for booking in (data.get("result") or {}).get("bookings") or []:
        if (booking.get("module") or "HOTEL").upper() != "HOTEL":
            continue
        if not _same_name(booking.get("title"), ref.get("n")):
            continue
        if _booking_day(booking.get("startDate")) != ref["ci"] or _booking_day(booking.get("endDate")) != ref["co"]:
            continue
        if surname and surname.lower() not in (booking.get("guestName") or "").lower():
            continue
        amount = _f(booking.get("amount")) or 0.0
        return {
            "id": booking.get("orderId"),
            "reference": booking.get("confirmation_number") or booking.get("orderId"),
            "status": "confirmed",
            "hotelName": booking.get("title") or ref.get("n") or "",
            "checkInDate": ref["ci"],
            "checkOutDate": ref["co"],
            "totalAmount": f"{amount:.2f}",
            "totalPrice": round(amount, 2),
            "currency": booking.get("currency") or ref.get("cur") or "USD",
            "keyCollection": None,
            "provider": "routestack",
        }, None
    return None, None
