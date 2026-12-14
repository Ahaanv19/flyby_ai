"""
Flyby AI — hotel endpoints (``/api/stays``).

Hotels come from RouteStack when it is configured (ROUTESTACK_API_KEY/SECRET),
and from Duffel Stays otherwise. Flights are always Duffel. Ids say which
supplier they belong to (RouteStack's start ``rs1.`` / ``rsr1.``), so a hotel
found on one is never sent to the other.

RouteStack takes payment on its own hosted checkout, so for its hotels there is
no ``/book``: ``/checkout`` returns the checkout link and ``/checkout/status``
reports whether RouteStack has confirmed the booking.

    POST /api/stays/checkout          RouteStack checkout link (reserves nothing)
    POST /api/stays/checkout/status   has RouteStack confirmed it yet?

    POST /api/stays/search   real hotels near a destination (read-only)
    POST /api/stays/rates    rooms and rates for one hotel (read-only)
    POST /api/stays/quote    lock a rate, get the final price (read-only)
    POST /api/stays/book     reserve and pay — guarded, charges money live

Mirrors ``/api/duffel``: the first three are safe to call freely, and booking is
refused unless every guard in ``api.duffel_stays.create_booking`` passes.

When hotels can't be searched, the response carries ``source: "unavailable"``
and a ``reason`` — and no hotels. Nothing is generated in their place.
"""

from flask import Blueprint, g, jsonify, request

from api.jwt_authorize import token_required
from api.duffel import BookingError
from api.duffel_stays import create_booking, create_quote, fetch_rates, search
from api import routestack
from api import notify
from model.security import AuditLog

stays_api = Blueprint('stays_api', __name__, url_prefix='/api/stays')


def _client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() if forwarded else (request.remote_addr or "unknown")


@stays_api.route('/search', methods=['POST'])
@token_required()
def search_hotels():
    """Real hotels for a destination and dates. Read-only — never charges."""
    data = request.get_json(silent=True) or {}
    if routestack.is_configured():
        hotels, reason = routestack.search(
            iata_code=(data.get("destinationCode") or "").strip().upper(),
            city=(data.get("destinationCity") or "").strip(),
            check_in=(data.get("checkIn") or "").strip(),
            check_out=(data.get("checkOut") or "").strip(),
            guests=data.get("guests") or 1,
            rooms=data.get("rooms") or 1,
        )
        if hotels is None:
            return jsonify({"hotels": [], "source": "unavailable", "reason": reason}), 200
        return jsonify({"hotels": hotels, "source": "routestack"}), 200
    hotels, reason = search(
        iata_code=(data.get("destinationCode") or "").strip().upper(),
        city=(data.get("destinationCity") or "").strip(),
        check_in=(data.get("checkIn") or "").strip(),
        check_out=(data.get("checkOut") or "").strip(),
        guests=data.get("guests") or 1,
        rooms=data.get("rooms") or 1,
    )
    if hotels is None:
        return jsonify({"hotels": [], "source": "unavailable", "reason": reason}), 200
    return jsonify({"hotels": hotels, "source": "duffel"}), 200


@stays_api.route('/rates', methods=['POST'])
@token_required()
def rates():
    """Rooms and bookable rates for one hotel from a search."""
    data = request.get_json(silent=True) or {}
    search_result_id = (data.get("searchResultId") or "").strip()
    if routestack.is_hotel_id(search_result_id):
        detail, reason = routestack.fetch_rates(search_result_id)
    else:
        detail, reason = fetch_rates(search_result_id)
    if detail is None:
        return jsonify({"hotel": None, "rates": [], "error": reason}), 200
    return jsonify(detail), 200


@stays_api.route('/quote', methods=['POST'])
@token_required()
def quote():
    """Lock a rate and return its final, all-in price. Nothing is charged."""
    data = request.get_json(silent=True) or {}
    rate_id = (data.get("rateId") or "").strip()
    if routestack.is_rate_id(rate_id):
        result, reason = routestack.create_quote(rate_id)
    else:
        result, reason = create_quote(rate_id)
    if result is None:
        return jsonify({"quote": None, "error": reason}), 200
    return jsonify({"quote": result}), 200


@stays_api.route('/book', methods=['POST'])
@token_required()
def book():
    """
    Reserve a quoted stay. Charges money on a live token.

    Every guard lives in ``create_booking``. Both the attempt and the outcome
    are written to the audit log.
    """
    data = request.get_json(silent=True) or {}
    quote_id = (data.get("quoteId") or "").strip()
    if routestack.is_rate_id(quote_id):
        # Paid on RouteStack's own checkout, never through this endpoint.
        return jsonify({"error": "This hotel is paid on RouteStack's secure checkout.",
                        "code": "use_checkout"}), 400
    confirmed = bool(data.get("confirm") or data.get("confirmed"))
    three_ds = (data.get("threeDSecureSessionId") or "").strip() or None

    AuditLog.record(
        g.user_id, "hotel_booking_attempt", True,
        ip_address=_client_ip(), quote_id=quote_id, confirmed=confirmed,
        payment="card" if three_ds else "balance",
    )

    try:
        booking = create_booking(
            quote_id, data.get("guests"), data.get("email"), data.get("phoneNumber"),
            confirmed=confirmed, three_d_secure_session_id=three_ds,
            special_requests=data.get("specialRequests"),
        )
    except BookingError as error:
        AuditLog.record(g.user_id, "hotel_booking_refused", False,
                        ip_address=_client_ip(), reason=error.code)
        return jsonify({"error": error.message, "code": error.code}), error.status

    AuditLog.record(
        g.user_id, "hotel_booked", True, ip_address=_client_ip(),
        booking_id=booking.get("id"), booking_reference=booking.get("reference"),
    )
    notify.hotel_reserved(g.current_user, booking)
    return jsonify({"booking": booking}), 201


@stays_api.route('/checkout', methods=['POST'])
@token_required()
def checkout():
    """
    RouteStack's hosted checkout link for a rate. Re-checks the price first.

    Nothing is reserved or charged here — the traveler enters guest details and
    pays on RouteStack's page.
    """
    data = request.get_json(silent=True) or {}
    rate_id = (data.get("rateId") or "").strip()
    if not routestack.is_rate_id(rate_id):
        return jsonify({"checkout": None, "error": "missing_rate"}), 400
    trip_id = (data.get("tripId") or "").strip()[:80]
    result, reason = routestack.start_checkout(
        rate_id, user_id=g.user_id,
        metadata={"app": "flyby", **({"tripId": trip_id} if trip_id else {})},
    )
    AuditLog.record(g.user_id, "hotel_checkout_started", result is not None,
                    ip_address=_client_ip(), reason=reason)
    if result is None:
        return jsonify({"checkout": None, "error": reason}), 200
    return jsonify({"checkout": result}), 200


@stays_api.route('/checkout/status', methods=['POST'])
@token_required()
def checkout_status():
    """Whether RouteStack has confirmed the booking for this rate yet."""
    data = request.get_json(silent=True) or {}
    rate_id = (data.get("rateId") or "").strip()
    if not routestack.is_rate_id(rate_id):
        return jsonify({"booking": None, "error": "missing_rate"}), 400
    surname = (data.get("guestFamilyName") or "").strip()
    booking, reason = routestack.find_booking(rate_id, surname)
    if booking:
        AuditLog.record(g.user_id, "hotel_booked", True, ip_address=_client_ip(),
                        booking_id=booking.get("id"), booking_reference=booking.get("reference"))
        billing = None
        from api import company_billing
        company = company_billing.billing_company(g.current_user)
        # RouteStack's list is matched on hotel and dates; the guest's surname
        # makes it this traveler's stay, so only then does Flyby's fee go on the bill.
        if company is not None and surname:
            nights = f"{booking.get('checkInDate')} → {booking.get('checkOutDate')}"
            charge = company_billing.record_card_booking(
                company, g.current_user, booking, kind="hotel", provider="routestack",
                description=f"{booking.get('hotelName') or 'Hotel'} · {nights}", traveler=surname,
                travel_date=booking.get("checkInDate"))
            if charge is not None:
                billing = {"method": "company_billing", "company": company._name,
                           "feePercent": charge._fee_percent, "fee": charge._fee_cents / 100,
                           "amount": charge._amount_cents / 100, "paidBy": "traveler"}
        return jsonify({"booking": booking, "billing": billing}), 200
    return jsonify({"booking": None, "pending": reason is None, "error": reason}), 200
