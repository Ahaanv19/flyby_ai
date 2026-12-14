"""
Flyby AI — Duffel flight endpoints (``/api/duffel``).

    POST /api/duffel/search   real flight offers (read-only, no charge)
    POST /api/duffel/offer    re-price one offer before booking (read-only)
    POST /api/duffel/book     create a real order — guarded, charges money live
    GET  /api/duffel/status   whether real search/booking are available

    POST /api/duffel/checkout         RouteStack checkout link (holds nothing)
    POST /api/duffel/checkout/status  has RouteStack confirmed it yet?

Search and pricing are safe to call freely. Booking is refused unless every
guard in ``api.duffel.create_order`` passes; a refusal returns a clear error and
never charges anything.

The airlines sold through RouteStack (United and Emirates by default) come from
RouteStack (``api.routestack_flights``). Their fares join Duffel's in the same
search results and ranking. They're paid for on RouteStack's own checkout, so
they have no ``/book``: ``/checkout`` returns the link and ``/checkout/status``
reports whether RouteStack has confirmed the booking. Their ids start ``rsf1.``.
"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date

from flask import Blueprint, current_app, g, jsonify, request

from api.jwt_authorize import token_required
from api.duffel import (BookingError, create_component_client_key, create_order,
                        get_offer, is_configured, is_live, loyalty_accounts_for,
                        pick_diverse, search_offers)
from api import company_billing, routestack_flights
from api.flight_ranker import build_context, explain_pick, rank_offers
from api.trip_advisor import advise, lead_with
from api import notify
from model.billing import to_cents
from model.security import AuditLog

duffel_api = Blueprint('duffel_api', __name__, url_prefix='/api/duffel')

# Searches for other dates run alongside the main one, so checking them costs
# the traveler no extra wait.
_DATE_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="date-check")
MAX_OTHER_DATES = 2


def _client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() if forwarded else (request.remote_addr or "unknown")


@duffel_api.route('/status', methods=['GET'])
@token_required()
def status():
    """Report whether live search and booking are available."""
    return jsonify({
        "configured": is_configured(),
        "live": is_live(),
        "bookingEnabled": bool(current_app.config.get("DUFFEL_BOOKING_ENABLED")),
        "maxBookingUsd": current_app.config.get("DUFFEL_MAX_BOOKING_USD"),
        # "card" (the traveler pays) or "balance" (paid from the Duffel balance;
        # in test mode that's Duffel's fake balance, so bookings can be tested
        # without card payments).
        "paymentType": current_app.config.get("DUFFEL_PAYMENT_TYPE", "card"),
        # How THIS traveler pays: "card", "company_billing" (no card; Flyby
        # invoices their company), or "test_balance" (test mode only).
        "payment": company_billing.plan_for(getattr(g, "current_user", None)),
        # Airlines sold through RouteStack's checkout instead of Duffel.
        "routestackAirlines": sorted(routestack_flights.airlines()),
    }), 200


def _traveler_context(raw):
    """
    What the ranker should know about whoever is searching: what they asked for
    (``raw``, from the request), their saved preferences and loyalty programs,
    and their company's travel policy.

    The policy is read here, from the caller's own company, never from the
    request — a client can't grant itself a higher fare limit.
    """
    preferences = loyalty = policy = elite = None
    try:
        from model.preferences import LoyaltyProgram, TravelPreference
        saved = TravelPreference.query.filter_by(_user_id=g.user_id).first()
        preferences = saved.read() if saved else None
        programs = LoyaltyProgram.query.filter_by(_user_id=g.user_id, _kind="airline").all()
        loyalty = [row._program_name for row in programs]
        elite = [f"{row._program_name} ({row._status})" for row in programs if (row._status or "").strip()]
        profile = g.current_user.profile
        if profile and profile.company_id:
            from model.company import TravelPolicy
            row = TravelPolicy.for_company(profile.company_id)
            policy = row.read() if row else None
    except Exception as error:  # noqa: BLE001 — a search must work without these
        current_app.logger.warning("Couldn't load traveler context for ranking: %s", error)
    return build_context(raw, preferences=preferences, loyalty=loyalty, policy=policy, elite=elite)


def _other_dates(raw_context, params, has_return):
    """
    The other travel dates the app asked to have checked, cleaned up.

    Used when the traveler gave no dates and Flyby suggested some: the same trip
    a week or two later can cost half as much, and the only honest way to know
    is to search it. At most ``MAX_OTHER_DATES``, future dates only.
    """
    wanted = raw_context.get("alsoCheck")
    if not isinstance(wanted, list):
        return []
    today = date.today().isoformat()
    cleaned = []
    for entry in wanted:
        if not isinstance(entry, dict):
            continue
        out, back = str(entry.get("departureDate") or "")[:10], str(entry.get("returnDate") or "")[:10]
        try:
            date.fromisoformat(out)
            if has_return:
                date.fromisoformat(back)
        except ValueError:
            continue
        if out <= today or out == params["departure_date"] or (has_return and back < out):
            continue
        cleaned.append((out, back if has_return else None))
        if len(cleaned) >= MAX_OTHER_DATES:
            break
    return cleaned


def _best_on(app, context, params, out, back):
    """The pick for the same trip on other dates: one real fare, ranked the same way."""
    with app.app_context():
        offers = search_offers(return_date=back, everything=True, **{**params, "departure_date": out})
    if not offers:
        return None
    # A time to be somewhere belongs to the original day, not to these.
    ranked, summary = rank_offers(offers, {**context, "arriveBy": None, "leaveAfter": None}, limit=1)
    if not ranked or not ranked[0]["ranking"]["eligible"]:
        return None
    best = ranked[0]
    return {
        "departureDate": out,
        "returnDate": back,
        "price": best["price"],
        "currency": best.get("currency") or "USD",
        "airline": best.get("airline"),
        "stops": best.get("stops") or 0,
        "returnStops": best.get("returnStops") if back else None,
        "departTime": best.get("departTime"),
        "fareBrand": best.get("fareBrand"),
        "considered": summary.get("considered"),
    }


def _routestack_search(app, params, return_date, codes):
    with app.app_context():
        return routestack_flights.search(
            params["origin"], params["destination"], params["departure_date"],
            return_date=return_date, passengers=params["passengers"],
            cabin_class=params["cabin_class"], codes=codes,
        )


def _search_all(params, return_date, everything):
    """
    Duffel's fares, plus RouteStack's on the airlines Duffel can't sell, as one list.

    Both searches run at once, so RouteStack adds no wait. ``None`` only when
    neither supplier could be reached. Without RouteStack this is exactly
    Duffel's search.
    """
    if not routestack_flights.enabled():
        return search_offers(return_date=return_date, everything=everything, **params)
    codes = routestack_flights.wanted_for(params["airline"], params["cabin_class"])
    future = None
    if codes:
        app = current_app._get_current_object()
        future = _DATE_POOL.submit(_routestack_search, app, params, return_date, codes)
    # Everything from Duffel, so the cut below is made from both suppliers.
    duffel = search_offers(return_date=return_date, everything=True, **params)
    extra = None
    if future is not None:
        try:
            extra = future.result(timeout=60)
        except Exception as error:  # noqa: BLE001 — Duffel's results still stand
            current_app.logger.warning("RouteStack flight search failed: %s", error)
    if duffel is None and extra is None:
        return None
    combined = routestack_flights.merge(duffel, extra, airline=params["airline"])
    if params["airline"]:
        return combined[:30]
    return combined if everything else pick_diverse(combined, 30)


@duffel_api.route('/search', methods=['POST'])
@token_required()
def search():
    """
    Search real flight offers. Read-only — never charges.

    Returns ``{offers, source, tripType}``. ``source`` is "duffel" (real airline
    inventory) or "unavailable" — in which case there are no offers and the
    caller shows none; nothing is generated in their place.

    With a ``returnDate`` the search is for a round trip, and each offer's price
    covers both directions. If the airlines return no round-trip fares at all,
    the outbound is searched on its own and ``returnUnavailable`` is set so the
    UI can say the return still needs booking, rather than showing nothing.

    With a ``context`` object the offers come back **ranked for this traveler**
    (see ``api.flight_ranker``): best first, each carrying a ``ranking`` entry
    that says what's good and bad about it, plus a ``ranking`` summary and an
    ``advice`` object explaining the pick. ``context.advise`` asks Gemini to make
    the final call among the top few (``api.trip_advisor``). Without ``context``
    the response is what it always was, cheapest first.

    ``context.alsoCheck`` — a list of up to two ``{departureDate, returnDate}`` —
    has the same trip searched on those dates too, at the same time, and
    reported as ``dateOptions``: the best fare on each, so the app can say when
    different dates would cost much less.
    """
    data = request.get_json(silent=True) or {}

    departure_date = data.get("departureDate") or data.get("departure_date")
    return_date = data.get("returnDate") or data.get("return_date") or None
    # A return before the outbound can't be priced; treat it as one-way rather
    # than sending Duffel a request it will reject.
    if return_date and departure_date and str(return_date) < str(departure_date):
        return_date = None

    params = dict(
        origin=(data.get("origin") or "").strip().upper(),
        destination=(data.get("destination") or "").strip().upper(),
        departure_date=departure_date,
        passengers=data.get("passengers") or 1,
        cabin_class=data.get("cabinClass") or "economy",
        airline=(data.get("airline") or None),
    )

    raw_context = data.get("context") if isinstance(data.get("context"), dict) else None
    # The ranker chooses from everything the airlines returned, not from a
    # price-ordered cut of it.
    everything = raw_context is not None and not params["airline"]

    # Other dates are searched while this one is, on their own threads.
    context = _traveler_context(raw_context) if everything else None
    app = current_app._get_current_object()
    pending_dates = [
        (out, back, _DATE_POOL.submit(_best_on, app, context, params, out, back))
        for out, back in (_other_dates(raw_context, params, bool(return_date)) if everything else [])
    ]

    offers = _search_all(params, return_date, everything)
    return_unavailable = False
    if return_date and offers == []:
        # Reachable, but nothing sold as a round trip. Only retried in this case:
        # if Duffel itself couldn't be reached (None), asking again won't help.
        one_way = _search_all(params, None, everything)
        if one_way:
            offers, return_unavailable = one_way, True

    if offers is None:
        return jsonify({"offers": [], "source": "unavailable"}), 200

    response = {
        # "routestack" only when every fare shown is RouteStack's (Duffel was
        # unreachable, or the traveler asked for one of its airlines).
        "source": "routestack" if offers and all(o.get("source") == "routestack" for o in offers) else "duffel",
        "sources": sorted({o.get("source") or "duffel" for o in offers}),
        "live": is_live(),
        "tripType": "round_trip" if (return_date and not return_unavailable) else "one_way",
        "returnUnavailable": return_unavailable,
    }
    if not everything:
        return jsonify({**response, "offers": offers}), 200

    ranked, summary = rank_offers(offers, context, limit=30)
    advice = explain_pick(ranked, summary)
    if raw_context.get("advise") and ranked:
        request_text = str(raw_context.get("requestText") or "").strip()[:400] or None
        advice, pick_id = advise(ranked, summary, context, request_text=request_text)
        ranked = lead_with(ranked, pick_id)

    date_options = []
    for out, back, future in pending_dates:
        try:
            # They started with the main search, so they are usually done; a slow
            # one is left out rather than waited for.
            option = future.result(timeout=12)
        except FutureTimeout:
            continue
        except Exception as error:  # noqa: BLE001 — a hint must never fail the search
            current_app.logger.warning("Checking %s failed: %s", out, error)
            continue
        if option:
            date_options.append(option)

    return jsonify({**response, "offers": ranked, "ranking": summary, "advice": advice,
                    "dateOptions": date_options}), 200


@duffel_api.route('/offer', methods=['POST'])
@token_required()
def offer():
    """Re-fetch one offer to confirm its current price before booking."""
    data = request.get_json(silent=True) or {}
    offer_id = (data.get("offerId") or data.get("offer_id") or "").strip()
    if routestack_flights.is_flight_id(offer_id):
        # RouteStack's checkout confirms the price itself; checking it here too
        # would make that booking fail. This is the fare as searched.
        result = routestack_flights.describe(offer_id)
        if result is None:
            return jsonify({"offer": None, "error": "That fare is no longer available."}), 200
        _add_fee(result)
        return jsonify({"offer": result}), 200
    result = get_offer(offer_id)
    if result is None:
        return jsonify({"offer": None, "error": "That fare is no longer available."}), 200
    _add_fee(result)
    # Which of the traveler's frequent flyer numbers this fare accepts; booking
    # adds them (see create_order). Only the last digits go to the browser.
    supported = set(result.get("supportedLoyaltyProgrammes") or [])
    result["loyalty"] = [
        {"airlineCode": a["airline_iata_code"], "accountEnding": a["account_number"][-4:]}
        for a in _loyalty_accounts(g.user_id) if a["airline_iata_code"] in supported
    ]
    return jsonify({"offer": result}), 200


def _add_fee(offer):
    """For a traveler billed through their company: Flyby's service fee on this fare, and the total billed."""
    company = company_billing.billing_company(getattr(g, "current_user", None))
    if company is not None:
        offer["companyBilling"] = company_billing.fee_note(company, offer.get("totalAmount") or offer.get("price"))


@duffel_api.route('/component-key', methods=['POST'])
@token_required()
def component_key():
    """
    Mint a Duffel component client key so the frontend can show the card form.

    Read-only — creating a key never charges. Returns ``{clientKey}`` on success,
    or ``{clientKey: null, error}`` when Duffel Payments isn't enabled yet (which
    is the common case until the account is set up).
    """
    key, error = create_component_client_key()
    if key is None:
        return jsonify({"clientKey": None, "error": error}), 200
    return jsonify({"clientKey": key}), 200


def _loyalty_accounts(user_id):
    """The traveler's frequent flyer numbers, as Duffel takes them ({airline_iata_code, account_number})."""
    try:
        from model.preferences import LoyaltyProgram
        rows = LoyaltyProgram.query.filter_by(_user_id=user_id, _kind="airline").all()
    except Exception as error:  # noqa: BLE001 — booking works without them
        current_app.logger.warning("Couldn't load loyalty programs: %s", error)
        return []
    return loyalty_accounts_for(rows)


@duffel_api.route('/book', methods=['POST'])
@token_required()
def book():
    """
    Create a real flight order. Charges money on a live token.

    Every guard lives in ``create_order``; this endpoint just carries the
    request through and turns a refusal into a clean error. Both the attempt and
    the outcome are written to the audit log.
    """
    data = request.get_json(silent=True) or {}
    offer_id = (data.get("offerId") or data.get("offer_id") or "").strip()
    passengers = data.get("passengers")
    confirmed = bool(data.get("confirm") or data.get("confirmed"))
    three_ds = (data.get("threeDSecureSessionId") or data.get("three_d_secure_session_id") or "").strip() or None
    if routestack_flights.is_flight_id(offer_id):
        return jsonify({"error": "This flight is paid for on RouteStack's checkout.",
                        "code": "use_checkout"}), 400

    # A company Flyby invoices: no card, paid from Flyby's Duffel balance, and
    # billed to the company. Checked against its monthly limit before the
    # airline is asked. Everyone else is unchanged (card, or test balance).
    billed_to = None if three_ds else company_billing.billing_company(g.current_user)
    if billed_to is not None and confirmed:
        offer = get_offer(offer_id)
        if offer is None:
            return jsonify({"error": "That fare is no longer available — please search again.",
                            "code": "offer_expired"}), 409
        try:
            company_billing.check_limit(billed_to, to_cents(offer.get("totalAmount") or offer.get("price")))
        except company_billing.BillingRefused as refused:
            AuditLog.record(g.user_id, "flight_booking_refused", False, ip_address=_client_ip(),
                            reason=refused.code)
            return jsonify({"error": refused.message, "code": refused.code}), refused.status

    AuditLog.record(
        g.user_id, "flight_booking_attempt", True,
        ip_address=_client_ip(), offer_id=offer_id, confirmed=confirmed,
        payment="card" if three_ds else ("company_billing" if billed_to is not None else "balance"),
    )

    try:
        order = create_order(offer_id, passengers, confirmed=confirmed,
                             three_d_secure_session_id=three_ds,
                             loyalty_accounts=_loyalty_accounts(g.user_id),
                             pay_with_balance=billed_to is not None)
    except BookingError as error:
        AuditLog.record(g.user_id, "flight_booking_refused", False,
                        ip_address=_client_ip(), reason=error.code)
        return jsonify({"error": error.message, "code": error.code}), error.status

    AuditLog.record(
        g.user_id, "flight_booked", True, ip_address=_client_ip(),
        order_id=order.get("id"), booking_reference=order.get("booking_reference"),
    )
    billing = None
    if billed_to is not None:
        charge = company_billing.record_charge(billed_to, g.current_user, order)
        billing = {"method": "company_billing", "company": billed_to._name,
                   **company_billing.fee_note(billed_to, order.get("total_amount"))}
        if charge is not None:
            billing.update(fee=charge._fee_cents / 100, total=charge.due_cents / 100,
                           feePercent=charge._fee_percent)
    # The ticket exists and the card is charged; the confirmation email follows
    # on its own and can't affect either.
    notify.flight_booked(g.current_user, order)
    return jsonify({
        "billing": billing,
        "order": {
            "id": order.get("id"),
            "bookingReference": order.get("booking_reference"),
            "totalAmount": order.get("total_amount"),
            "totalCurrency": order.get("total_currency"),
            "passengers": order.get("passengers"),
            "documents": order.get("documents"),
        }
    }), 201


@duffel_api.route('/checkout', methods=['POST'])
@token_required()
def checkout():
    """
    RouteStack's hosted checkout link for one of its flights.

    Nothing is held or charged here. The traveler enters passenger details and
    pays on RouteStack's page.
    """
    data = request.get_json(silent=True) or {}
    flight_id = (data.get("flightId") or "").strip()
    if not routestack_flights.is_flight_id(flight_id):
        return jsonify({"checkout": None, "error": "missing_flight"}), 400
    trip_id = str(data.get("tripId") or "").strip()[:80]
    result, reason = routestack_flights.start_checkout(
        flight_id, user_id=g.user_id,
        metadata={"app": "flyby", **({"tripId": trip_id} if trip_id else {})},
    )
    AuditLog.record(g.user_id, "flight_checkout_started", result is not None,
                    ip_address=_client_ip(), provider="routestack", reason=reason)
    if result is None:
        return jsonify({"checkout": None, "error": reason}), 200
    return jsonify({"checkout": result}), 200


@duffel_api.route('/checkout/status', methods=['POST'])
@token_required()
def checkout_status():
    """Whether RouteStack has confirmed the booking for this flight yet."""
    data = request.get_json(silent=True) or {}
    flight_id = (data.get("flightId") or "").strip()
    if not routestack_flights.is_flight_id(flight_id):
        return jsonify({"order": None, "error": "missing_flight"}), 400
    surname = (data.get("travelerFamilyName") or "").strip()
    order, reason = routestack_flights.find_booking(flight_id, surname)
    if order:
        AuditLog.record(g.user_id, "flight_booked", True, ip_address=_client_ip(), provider="routestack",
                        order_id=order.get("id"), booking_reference=order.get("bookingReference"))
        billing = None
        company = company_billing.billing_company(g.current_user)
        # RouteStack's list is matched on the itinerary; the surname makes it
        # this traveler's booking, so only then does Flyby's fee go on the bill.
        if company is not None and surname:
            flight = routestack_flights.describe(flight_id) or {}
            words = [f"{flight.get('airline') or 'Flight'} {flight.get('flightNumber') or ''}".strip()]
            if flight.get("origin") and flight.get("destination"):
                words.append(f"{flight['origin']} → {flight['destination']}"
                             + (" (round trip)" if flight.get("tripType") == "round_trip" else ""))
            leaves = (flight.get("departingAt") or "")[:10] or None
            if leaves:
                words.append(leaves)
            guest = order.get("passengers") or []
            traveler = " ".join(x for x in [(guest[0].get("given_name") if guest else ""),
                                             (guest[0].get("family_name") if guest else "")] if x) or surname
            charge = company_billing.record_card_booking(
                company, g.current_user, order, kind="flight", provider="routestack",
                description=" · ".join(words), traveler=traveler, travel_date=leaves)
            if charge is not None:
                billing = {"method": "company_billing", "company": company._name,
                           "feePercent": charge._fee_percent, "fee": charge._fee_cents / 100,
                           "amount": charge._amount_cents / 100, "paidBy": "traveler"}
        return jsonify({"order": order, "billing": billing}), 200
    return jsonify({"order": None, "pending": reason is None, "error": reason}), 200
