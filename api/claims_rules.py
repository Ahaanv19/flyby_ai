"""
Flyby AI — what an airline legally owes a traveler after a disruption.

Pure functions: the facts of one disruption go in, the money the law entitles
the traveler (or whoever paid) to comes out, each with the rule it comes from.
No database, no network, so every rule can be read and tested on its own.

The rules were checked in December 2026 against the primary texts:

US (Department of Transportation)
  14 CFR 250.5   Involuntary denied boarding ("bumping") on a flight departing a
                 US airport: 200% of the one-way fare up to $1,075 when the
                 alternate flight lands 1–2 h late (1–4 h international), 400% up
                 to $2,150 beyond that or with no alternate. Nothing when the
                 alternate lands within 1 h. Caps from 89 FR 84818 (Oct 2024).
  14 CFR 250.6   Exceptions: didn't meet check-in/ticketing rules, smaller aircraft
                 swapped in for operational/safety reasons (or 60 seats or fewer
                 and weight/balance), seated elsewhere on the plane at no charge.
  14 CFR 260.6   A full refund of fare, taxes and fees when the airline cancels
                 or significantly changes the flight and the traveler doesn't fly
                 it (or doesn't accept the rebooking or a voucher).
  14 CFR 260.2   "Significantly changed": departs 3 h+ earlier or arrives 3 h+
                 later (6 h international), a different airport, more
                 connections, or a lower class of service. Prompt refund: 7
                 business days to a card, 20 days otherwise.
  14 CFR 260.5   The checked-bag fee back when a bag is lost or significantly
                 delayed: not delivered within 12 h (domestic), 15 h
                 (international, segments of 12 h or less) or 30 h (longer).
  14 CFR 254.4   Domestic liability for lost, damaged or delayed bags is at least
                 $4,700 per passenger.
  91 FR 41556    DOT is not enforcing refunds when a flight is only renumbered
                 (no significant change), through July 7, 2027.

EU Regulation 261/2004 (Art. 3, 4, 5, 6, 7) and Sturgeon (C-402/07)
  Applies to flights departing the EU/EEA/Switzerland on any airline, and to
  flights into the EU on an EU airline. EUR 250 (1,500 km or less), 400
  (intra-EU over 1,500 km, or 1,500–3,500 km), 600 (longer), for arriving 3 h+
  late, a cancellation with under 14 days' notice (with the Art. 5(1)(c)
  rerouting exceptions), or being bumped. Halved when a rerouting lands within
  2/3/4 h (Art. 7(2)); Sturgeon applies the same halving to long-haul delays of
  3–4 h. Not owed when the airline proves extraordinary circumstances
  (Art. 5(3)). A 5 h+ delay also gives the right to a refund (Art. 6, 8).

UK261 (the retained version, legislation.gov.uk)
  Departing the UK on any airline; into the UK on a UK or EU airline; into the
  EU on a UK airline. GBP 220 / 350 / 520 (no separate intra-EU band).

Canada, Air Passenger Protection Regulations (Canadian Transportation Agency)
  Flights to, from and within Canada. Delay or cancellation within the
  airline's control and not required for safety, told 14 days or less ahead,
  arriving 3 h+ late: CAD 400 / 700 / 1,000 (large airlines) or 125 / 250 / 500
  (small) for 3–6 h / 6–9 h / 9 h+. Bumping: CAD 900 / 1,800 / 2,400 for under
  6 h / 6–9 h / 9 h+. Claim within a year; the airline has 30 days to answer.

Montreal Convention, Art. 22(2), 31
  International trips: up to 1,519 SDR per passenger for lost, damaged or
  delayed bags (since 28 Dec 2024; it was 1,288). Written complaint within 7
  days for damage and 21 days for delay.

Only one compensation scheme pays for the same event, so when several cover a
flight the best one is chosen and the others are named. Refunds are different:
they're owed only if the traveler didn't fly, so they're shown as a choice and
never added to compensation.
"""

import json
import math
import os
from datetime import datetime

CHECKED = "December 2026"

# ---------------------------------------------------------------------------
# Places and airlines
# ---------------------------------------------------------------------------

_AIRPORTS = None


def _airports():
    global _AIRPORTS
    if _AIRPORTS is None:
        path = os.path.join(os.path.dirname(__file__), "data", "airports.json")
        try:
            with open(path, encoding="utf-8") as handle:
                _AIRPORTS = {k: v for k, v in json.load(handle).items() if not k.startswith("_")}
        except (OSError, ValueError):
            _AIRPORTS = {}
    return _AIRPORTS


def airport(code):
    """(latitude, longitude, ISO country) for an IATA airport code, or None."""
    found = _airports().get(str(code or "").strip().upper())
    return tuple(found) if found else None


def country_of(code):
    found = airport(code)
    return found[2] if found else None


def distance_km(origin, destination):
    """Great-circle distance between two airports (the method Art. 7(4) prescribes), or None."""
    a, b = airport(origin), airport(destination)
    if not a or not b:
        return None
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return round(2 * 6371.0 * math.asin(math.sqrt(h)))


# EU member states, their outermost regions that have their own codes, and the
# EEA states and Switzerland, where Regulation 261/2004 also applies.
EU_TERRITORY = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT",
    "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",
    "GF", "GP", "MQ", "RE", "YT", "MF",
    "IS", "LI", "NO", "CH",
}
UK_TERRITORY = {"GB"}
CANADA = {"CA"}
US_TERRITORY = {"US", "PR", "VI", "GU", "MP", "AS"}

# Airlines licensed in the EU/EEA/Switzerland ("Community carriers").
EU_CARRIERS = {
    "LH", "LX", "OS", "SN", "EW", "4Y", "EN", "WK", "2L", "VL", "DE", "X3",
    "AF", "KL", "HV", "TO", "WX", "OR", "TB",
    "IB", "I2", "VY", "UX", "YW", "V7", "NT",
    "AZ", "NO", "TP", "S4", "SP",
    "EI", "FR", "AL", "D8", "DY", "WF", "SK", "DX", "AY", "FI", "OG",
    "LO", "OK", "A3", "OA", "BT", "LG", "RO", "FB", "OU", "CY", "KM", "W6", "W4", "EC", "DS",
}
# Airlines licensed in the UK.
UK_CARRIERS = {"BA", "VS", "LS", "BY", "U2", "W9", "LM", "T3", "RK"}
# Canada's large airlines, as the Canadian Transportation Agency lists them
# (Air Canada with Jazz and Rouge, WestJet, Sunwing, Air Transat, Porter, Flair).
CANADA_LARGE = {"AC", "QK", "RV", "WS", "WR", "WG", "TS", "PD", "F8"}
# Canadian airlines that are small under the regulations.
CANADA_SMALL = {"5T", "8P", "PB", "MO", "YN", "4N", "3H"}

EXTRAORDINARY = {"weather", "atc", "security", "airport", "safety"}
CAUSE_LABELS = {
    "airline": "a problem on the airline's side (technical, crew, staffing or overbooking)",
    "weather": "weather",
    "atc": "air traffic control restrictions",
    "security": "a security risk",
    "airport": "an airport closure or a strike by airport staff",
    "safety": "a safety issue",
    "unknown": "a reason the airline hasn't given",
}

# Only for choosing the larger of two schemes in different currencies; amounts
# shown to the traveler are always in the scheme's own currency.
_ROUGH_USD = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "CAD": 0.73, "CHF": 1.12}


def carrier_code(value):
    """The two-character airline code from "LH", "LH457" or "lh 457"."""
    text = str(value or "").strip().upper().replace(" ", "")
    return text[:2] if len(text) >= 2 else ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _num(value, default=None):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _flag(value):
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return None
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def hours_label(minutes):
    if minutes is None:
        return "an unknown time"
    minutes = int(round(minutes))
    h, m = divmod(abs(minutes), 60)
    if h and m:
        return f"{h} h {m} min"
    if h:
        return f"{h} h"
    return f"{m} min"


def money(amount, currency):
    symbols = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$"}
    if amount is None:
        return ""
    value = f"{amount:,.0f}" if float(amount).is_integer() else f"{amount:,.2f}"
    sign = symbols.get((currency or "").upper())
    return f"{sign}{value}" if sign else f"{value} {currency}"


def _entitlement(**fields):
    fields.setdefault("conditions", [])
    fields.setdefault("cash", True)
    fields.setdefault("payTo", "traveler")
    fields.setdefault("amountType", "fixed")
    return fields


# ---------------------------------------------------------------------------
# Which rules cover a flight
# ---------------------------------------------------------------------------

def regimes_for(origin, destination, carrier):
    """The passenger-rights schemes that cover a flight, from its airports and operating airline."""
    o, d = country_of(origin), country_of(destination)
    code = carrier_code(carrier)
    regimes = []
    if o in EU_TERRITORY or (d in EU_TERRITORY and code in EU_CARRIERS):
        regimes.append("EU261")
    if o in UK_TERRITORY or (d in UK_TERRITORY and (code in UK_CARRIERS or code in EU_CARRIERS)) \
            or (d in EU_TERRITORY and code in UK_CARRIERS):
        regimes.append("UK261")
    if o in CANADA or d in CANADA:
        regimes.append("APPR")
    if o in US_TERRITORY or d in US_TERRITORY:
        regimes.append("US")
    return regimes


def is_domestic_us(origin, destination):
    return country_of(origin) in US_TERRITORY and country_of(destination) in US_TERRITORY


def is_international(origin, destination):
    o, d = country_of(origin), country_of(destination)
    return bool(o and d and o != d)


# ---------------------------------------------------------------------------
# EU261 / UK261
# ---------------------------------------------------------------------------

def _eu_band(distance, intra, uk):
    """(amount, currency, halving window in minutes) for a distance."""
    if uk:
        if distance <= 1500:
            return 220, "GBP", 120
        if distance <= 3500:
            return 350, "GBP", 180
        return 520, "GBP", 240
    if distance <= 1500:
        return 250, "EUR", 120
    if intra or distance <= 3500:
        return 400, "EUR", 180
    return 600, "EUR", 240


def _eu_compensation(facts, regime):
    """EU261 or UK261 compensation for this disruption, or (None, reason)."""
    uk = regime == "UK261"
    law = "UK261" if uk else "EU261"
    law_name = "UK Regulation 261/2004 (UK261)" if uk else "EU Regulation 261/2004 (EU261)"
    kind = facts["kind"]
    origin, final = facts["journeyOrigin"], facts["finalDestination"]
    distance = distance_km(origin, final)
    if distance is None:
        return None, f"{law}: Flyby couldn't measure the distance from {origin} to {final}."
    o, d = country_of(origin), country_of(final)
    intra = o in EU_TERRITORY and d in EU_TERRITORY
    amount, currency, window = _eu_band(distance, intra, uk)
    delay = facts.get("arrivalDelayMinutes")
    cause = facts.get("cause") or "unknown"
    article = "Art. 4 and 7" if kind == "denied_boarding" else ("Art. 5 and 7" if kind == "cancellation" else "Art. 6 and 7")
    conditions = []

    if kind in ("delay", "cancellation", "schedule_change") and cause in EXTRAORDINARY:
        return None, (f"{law}: no compensation is owed when the cause is {CAUSE_LABELS[cause]}, an "
                      "extraordinary circumstance — but only if the airline can prove it. Ask for the proof.")

    if kind == "delay":
        if delay is None:
            return None, f"{law}: Flyby needs the time the flight actually arrived."
        if delay < 180:
            return None, f"{law}: arriving {hours_label(delay)} late is under the 3-hour threshold."
        reduced = (not uk and not intra and distance > 3500 or uk and distance > 3500) and delay < 240
        why = (f"The flight reached {final} {hours_label(delay)} late. Under {law}, as the EU Court of Justice "
               f"ruled in Sturgeon (C-402/07), arriving 3 hours or more late is compensated like a cancellation: "
               f"{money(amount, currency)} for a {distance:,} km trip.")
        if reduced:
            conditions.append("On a trip this long, the airline may halve it when the delay is between 3 and 4 hours.")
        citation = f"{law_name}, Art. 6 and 7; CJEU Sturgeon (C-402/07, C-432/07)"
    elif kind in ("cancellation", "schedule_change"):
        notice = facts.get("noticeDays")
        earlier_by = -(facts.get("departureShiftMinutes") or 0)
        if kind == "schedule_change" and not facts.get("cancelledLeg") and (delay is None or delay < 180) \
                and earlier_by <= 60:
            return None, f"{law}: a schedule change that lands under 3 hours later isn't compensated."
        if kind == "schedule_change" and earlier_by > 60:
            conditions.append("A flight moved more than an hour earlier counts as a cancellation (CJEU Azurair, C-146/20).")
        if notice is not None and notice >= 14:
            return None, f"{law}: the airline gave {int(notice)} days' notice; 14 days or more means no compensation."
        early = facts.get("rerouteDepartEarlierMinutes") or 0
        if facts.get("rerouted") and delay is not None and notice is not None:
            if 7 <= notice < 14 and early <= 120 and delay < 240:
                return None, (f"{law}: told {int(notice)} days ahead and rerouted to land under 4 hours late, "
                              "so no compensation is owed (Art. 5(1)(c)(ii)).")
            if notice < 7 and early <= 60 and delay < 120:
                return None, (f"{law}: told {int(notice)} days ahead and rerouted to land under 2 hours late, "
                              "so no compensation is owed (Art. 5(1)(c)(iii)).")
        if facts.get("rerouted") and delay is not None and delay <= window:
            amount = amount / 2
            conditions.append(f"Halved because the new flight landed within {window // 60} hours of the original time (Art. 7(2)).")
        notice_text = (f"with {int(notice)} days' notice" if notice is not None else "without 14 days' notice")
        why = (f"The airline cancelled or replaced the flight {notice_text}. Under {law} that is "
               f"{money(amount, currency)} for a {distance:,} km trip, on top of a refund or a new flight.")
        if notice is None:
            conditions.append("Owed if the airline told you less than 14 days before departure.")
        citation = f"{law_name}, Art. 5 and 7"
    elif kind == "denied_boarding":
        if facts.get("volunteered"):
            return None, f"{law}: volunteers get whatever they agreed with the airline instead."
        if facts.get("rerouted") and delay is not None and delay <= window:
            amount = amount / 2
            conditions.append(f"Halved because the new flight landed within {window // 60} hours of the original time (Art. 7(2)).")
        why = (f"You were bumped against your will. Under {law} the airline must pay "
               f"{money(amount, currency)} right away for a {distance:,} km trip, and give you a new flight or a refund.")
        citation = f"{law_name}, Art. 4 and 7"
    else:
        return None, None

    if cause == "unknown" and kind != "denied_boarding":
        conditions.append("The airline can refuse only if it proves extraordinary circumstances (weather, air traffic "
                          "control, security). Technical faults and the airline's own staff strikes don't count.")
    conditions.append("Paid in cash, bank transfer or cheque; travel vouchers only if you agree in writing (Art. 7(3)).")
    return _entitlement(
        id=f"{law.lower()}_{kind}", law=law, lawName=law_name, kind="compensation", group="compensation",
        title=f"{money(amount, currency)} compensation",
        amount=amount, currency=currency, why=why, citation=citation, conditions=conditions,
        deadline="No deadline in the regulation; national limits apply (often 2–6 years). Claim soon.",
        article=article, distanceKm=distance,
    ), None


def _eu_extras(facts, regime):
    """Refund (5 h+ delays, cancellations, bumping) and meal/hotel costs under EU261/UK261."""
    uk = regime == "UK261"
    law = "UK261" if uk else "EU261"
    law_name = "UK Regulation 261/2004 (UK261)" if uk else "EU Regulation 261/2004 (EU261)"
    out = []
    kind, delay = facts["kind"], facts.get("arrivalDelayMinutes")
    departure_delay = facts.get("departureDelayMinutes")
    if departure_delay is None:
        departure_delay = delay
    if kind in ("cancellation", "denied_boarding") or (kind == "delay" and (departure_delay or 0) >= 300):
        if facts.get("traveled") is not True:
            out.append(_entitlement(
                id=f"{law.lower()}_refund", law=law, lawName=law_name, kind="refund", group="refund",
                title="Full ticket refund if you didn't fly",
                amount=facts.get("ticketTotal"), currency=facts.get("ticketCurrency") or "USD",
                amountType="fare_refund", payTo="payer", cash=False,
                why=("If you chose not to travel, the airline must refund the full ticket within seven days "
                     "(and fly you back to where you started if you were partway through)."),
                citation=f"{law_name}, Art. 6(1)(iii) and 8(1)(a)",
                conditions=["Instead of a new flight, not as well as one."],
                deadline="The airline must pay within 7 days of your request."))
    expenses = _num(facts.get("expenses"))
    if expenses and expenses > 0:
        out.append(_entitlement(
            id=f"{law.lower()}_care", law=law, lawName=law_name, kind="reimbursement", group="care",
            title=f"{money(expenses, facts.get('expensesCurrency') or 'USD')} in meals, hotel and transport",
            amount=expenses, currency=facts.get("expensesCurrency") or "USD", amountType="receipts",
            why=("While you wait the airline must provide meals, refreshments and, overnight, a hotel and transfers. "
                 "When it doesn't, it must pay back what you reasonably spent."),
            citation=f"{law_name}, Art. 9", conditions=["Keep the receipts."],
            deadline="Claim with your compensation."))
    return out


# ---------------------------------------------------------------------------
# Canada
# ---------------------------------------------------------------------------

def _appr(facts):
    kind, delay = facts["kind"], facts.get("arrivalDelayMinutes")
    code = carrier_code(facts.get("carrier"))
    small = code in CANADA_SMALL
    cause = facts.get("cause") or "unknown"
    law_name = "Canada's Air Passenger Protection Regulations (APPR)"
    if kind not in ("delay", "cancellation", "schedule_change", "denied_boarding"):
        return None, None
    if cause in EXTRAORDINARY:
        return None, (f"APPR: no compensation when the disruption is outside the airline's control or required "
                      f"for safety ({CAUSE_LABELS[cause]}). Rebooking or a refund is still owed.")
    if delay is None:
        return None, "APPR: Flyby needs how late you reached your final destination."
    conditions = ["Only when the cause was within the airline's control and not required for safety."]
    if kind == "denied_boarding":
        amount = 900 if delay < 360 else 1800 if delay < 540 else 2400
        why = (f"You were bumped and reached your destination {hours_label(delay)} late. Canada's rules set "
               f"CA$900 under 6 hours, CA$1,800 for 6–9 hours and CA$2,400 for 9 hours or more.")
        conditions = ["Only when the bumping was within the airline's control and not related to safety."]
    else:
        notice = facts.get("noticeDays")
        if notice is not None and notice > 14:
            return None, f"APPR: you were told {int(notice)} days ahead; compensation needs 14 days' notice or less."
        if delay < 180:
            return None, f"APPR: arriving {hours_label(delay)} late is under the 3-hour threshold."
        bands = (125, 250, 500) if small else (400, 700, 1000)
        amount = bands[0] if delay < 360 else bands[1] if delay < 540 else bands[2]
        size = "a small airline" if small else "a large airline"
        why = (f"You reached your destination {hours_label(delay)} late. For {size} Canada's rules set "
               f"CA${bands[0]:,} for 3–6 hours, CA${bands[1]:,} for 6–9 hours and CA${bands[2]:,} for 9 hours or more.")
        if code not in CANADA_LARGE and code not in CANADA_SMALL:
            conditions.append("Flyby assumed a large airline (2 million passengers a year or more).")
    return _entitlement(
        id=f"appr_{kind}", law="APPR", lawName=law_name, kind="compensation", group="compensation",
        title=f"{money(amount, 'CAD')} compensation", amount=amount, currency="CAD", why=why,
        citation="Air Passenger Protection Regulations, SOR/2019-150, s. 19–20", conditions=conditions,
        deadline="Claim in writing within 1 year. The airline has 30 days to pay or explain why not.",
    ), None


# ---------------------------------------------------------------------------
# United States
# ---------------------------------------------------------------------------

def _us_bumping(facts):
    if facts["kind"] != "denied_boarding":
        return None, None
    origin, destination = facts["origin"], facts["destination"]
    if country_of(origin) not in US_TERRITORY:
        return None, "US rules: bumping pay covers flights departing a US airport."
    if facts.get("volunteered"):
        return None, "US rules: volunteers get whatever they agreed with the airline."
    delay = facts.get("arrivalDelayMinutes")
    fare = _num(facts.get("oneWayFare"))
    domestic = is_domestic_us(origin, destination)
    if delay is not None and delay <= 60:
        return None, "US rules: no bumping pay when the new flight lands within 1 hour of the original time."
    long_after = 120 if domestic else 240
    percent, cap = (200, 1075) if delay is not None and delay <= long_after else (400, 2150)
    amount, amount_type = (min(fare * percent / 100, cap), "fixed") if fare else (cap, "up_to")
    band = (f"{'1–2' if domestic else '1–4'} hours late" if percent == 200
            else f"more than {long_after // 60} hours late (or no new flight offered)")
    why = (f"You were bumped from a {'domestic' if domestic else 'international'} flight and your new flight landed "
           f"{band}. US rules require {percent}% of your one-way fare, up to {money(cap, 'USD')}, paid in cash or by "
           f"check — you don't have to accept a voucher.")
    conditions = ["Not owed if you missed the check-in deadline, or a smaller plane was swapped in for safety or "
                  "operational reasons."]
    if not fare:
        conditions.append(f"Flyby didn't have the one-way fare, so this shows the {money(cap, 'USD')} cap.")
    elif amount_type == "fixed" and fare:
        conditions.append(f"Based on a one-way fare of {money(fare, 'USD')}.")
    conditions.append("You also get back any fees for services you didn't use (seat, bag).")
    return _entitlement(
        id="us_denied_boarding", law="US-DOT", lawName="US DOT denied boarding rules (14 CFR 250)",
        kind="compensation", group="compensation", title=f"{money(round(amount, 2), 'USD')} bumping pay",
        amount=round(amount, 2), currency="USD", amountType=amount_type, why=why,
        citation="14 CFR 250.5 and 250.6", conditions=conditions,
        deadline="The airline must pay on the day you're bumped; ask for it in writing if it didn't."), None


def significant_us_change(facts):
    """Whether a change counts as "significant" under 14 CFR 260.2, and why."""
    international = is_international(facts["origin"], facts["destination"])
    limit = 360 if international else 180
    arrival = facts.get("arrivalDelayMinutes")
    earlier = -(facts.get("departureShiftMinutes") or 0)
    if facts["kind"] == "cancellation" or facts.get("cancelledLeg"):
        return True, "the airline cancelled the flight"
    if arrival is not None and arrival >= limit:
        return True, f"it arrives {hours_label(arrival)} later ({limit // 60} h or more counts)"
    if facts.get("departureDelayMinutes") is not None and facts["departureDelayMinutes"] >= limit:
        return True, f"it departs {hours_label(facts['departureDelayMinutes'])} late ({limit // 60} h or more counts)"
    if earlier >= limit:
        return True, f"it departs {hours_label(earlier)} earlier ({limit // 60} h or more counts)"
    if facts.get("airportChanged"):
        return True, "it uses a different airport"
    if facts.get("moreConnections"):
        return True, "it adds a connection"
    if facts.get("downgraded"):
        return True, "it's in a lower class of service"
    return False, None


def _us_refund(facts):
    if facts["kind"] not in ("cancellation", "schedule_change", "delay"):
        return None, None
    significant, reason = significant_us_change(facts)
    if not significant:
        return None, None
    if facts.get("renumberedOnly"):
        return None, ("US rules: the flight was only renumbered, and DOT isn't enforcing refunds for that "
                      "until July 7, 2027.")
    if facts.get("traveled") is True:
        return None, "US rules: the refund is for not flying; you took the flight, so it isn't owed."
    return _entitlement(
        id="us_refund", law="US-DOT", lawName="US DOT refund rule (14 CFR 260)", kind="refund", group="refund",
        title="Full refund, including taxes and fees, if you don't fly",
        amount=facts.get("ticketTotal"), currency=facts.get("ticketCurrency") or "USD",
        amountType="fare_refund", payTo="payer", cash=False,
        why=(f"The change is significant: {reason}. If you don't take the new flight (or the rebooking or a voucher), "
             "the airline must refund the fare, taxes and fees in money to the card or account that paid."),
        citation="14 CFR 260.2 and 260.6",
        conditions=["Not owed once you accept the new flight, a rebooking or a voucher.",
                    "A voucher counts as accepted only if you agree to it (14 CFR 260.7)."],
        deadline="Within 7 business days to a card; 20 days for other payments."), None


# ---------------------------------------------------------------------------
# Bags
# ---------------------------------------------------------------------------

def _bags(facts):
    kind = facts["kind"]
    if kind not in ("bag_delayed", "bag_lost", "bag_damaged"):
        return []
    out = []
    origin, destination = facts["journeyOrigin"], facts["finalDestination"]
    international = is_international(origin, destination)
    us_trip = country_of(origin) in US_TERRITORY or country_of(destination) in US_TERRITORY
    fee = _num(facts.get("bagFee"))
    hours = _num(facts.get("bagDelayHours"))
    segment = _num(facts.get("longestSegmentHours"))
    if us_trip and kind in ("bag_delayed", "bag_lost"):
        limit = 12 if not international else (30 if segment and segment > 12 else 15)
        late_enough = kind == "bag_lost" or (hours is not None and hours > limit)
        if late_enough:
            out.append(_entitlement(
                id="us_bag_fee", law="US-DOT", lawName="US DOT refund rule (14 CFR 260)", kind="fee_refund",
                group="bag_fee", title=(f"{money(fee, 'USD')} bag fee back" if fee else "Your checked-bag fee back"),
                amount=fee, currency="USD", amountType="fixed" if fee else "fare_refund", payTo="payer",
                why=(f"The bag was {'lost' if kind == 'bag_lost' else f'{int(hours)} hours late'}; "
                     f"US rules call a bag significantly delayed after {limit} hours, and the fee must be refunded."),
                citation="14 CFR 260.2 and 260.5",
                conditions=["You need a mishandled baggage report filed with the airline (the one from the airport desk)."],
                deadline="Refunded automatically once the report is filed; ask if it wasn't.",
                cash=bool(fee)))
    claimed = _num(facts.get("bagValue") if kind != "bag_delayed" else facts.get("bagExpenses"))
    currency = facts.get("bagCurrency") or "USD"
    if international:
        cap_text = "1,519 SDR (the IMF's Special Drawing Rights, roughly $2,000)"
        citation = "Montreal Convention, Art. 17, 19, 22(2) and 31 (limits revised 28 Dec 2024)"
        law, law_name = "Montreal", "Montreal Convention"
        deadline = {"bag_damaged": "Complain to the airline in writing within 7 days of getting the bag back.",
                    "bag_delayed": "Complain in writing within 21 days of getting the bag back.",
                    "bag_lost": "A bag still missing after 21 days counts as lost. Sue within 2 years if refused."}[kind]
    else:
        cap_text = "$4,700 per passenger"
        citation = "14 CFR 254.4"
        law, law_name = "US-DOT", "US DOT baggage liability (14 CFR 254)"
        deadline = "Claim with the airline as soon as possible; airlines set their own deadlines (often 21–45 days)."
    what = {"bag_delayed": "what you had to buy while the bag was missing (toiletries, clothes)",
            "bag_lost": "the value of the bag and what was in it",
            "bag_damaged": "the repair, or replacement if it can't be repaired"}[kind]
    out.append(_entitlement(
        id=f"bag_{kind}", law=law, lawName=law_name, kind="bag_liability", group="bag",
        title=(f"{money(claimed, currency)} for your bag" if claimed else "Costs for your bag"),
        amount=claimed, currency=currency, amountType="receipts" if claimed else "up_to",
        why=f"The airline must pay {what}, up to {cap_text}.",
        citation=citation, conditions=["Keep receipts, and photos for damage."], deadline=deadline,
        cash=bool(claimed)))
    return out


# ---------------------------------------------------------------------------
# Putting it together
# ---------------------------------------------------------------------------

KINDS = {
    "delay": "Delayed flight",
    "cancellation": "Cancelled flight",
    "schedule_change": "Schedule change",
    "denied_boarding": "Bumped from the flight",
    "bag_delayed": "Delayed bag",
    "bag_lost": "Lost bag",
    "bag_damaged": "Damaged bag",
}


def normalize(raw):
    """Clean, typed facts from whatever the caller sent."""
    raw = dict(raw or {})
    kind = str(raw.get("kind") or "").strip().lower()
    origin = str(raw.get("origin") or "").strip().upper()
    destination = str(raw.get("destination") or "").strip().upper()
    facts = {
        "kind": kind,
        "origin": origin,
        "destination": destination,
        "journeyOrigin": str(raw.get("journeyOrigin") or origin).strip().upper(),
        "finalDestination": str(raw.get("finalDestination") or destination).strip().upper(),
        "carrier": carrier_code(raw.get("carrier") or raw.get("flightNumber")),
        "airline": str(raw.get("airline") or "").strip(),
        "flightNumber": str(raw.get("flightNumber") or "").strip().upper().replace(" ", ""),
        "flightDate": str(raw.get("flightDate") or "").strip()[:10],
        "cause": str(raw.get("cause") or "unknown").strip().lower(),
        "ticketCurrency": str(raw.get("ticketCurrency") or "USD").strip().upper()[:3],
        "expensesCurrency": str(raw.get("expensesCurrency") or raw.get("ticketCurrency") or "USD").strip().upper()[:3],
        "bagCurrency": str(raw.get("bagCurrency") or raw.get("ticketCurrency") or "USD").strip().upper()[:3],
    }
    if facts["cause"] not in CAUSE_LABELS:
        facts["cause"] = "unknown"
    for key in ("arrivalDelayMinutes", "departureDelayMinutes", "departureShiftMinutes", "noticeDays",
                "rerouteDepartEarlierMinutes", "ticketTotal", "oneWayFare", "bagFee", "bagDelayHours",
                "bagExpenses", "bagValue", "expenses", "longestSegmentHours"):
        facts[key] = _num(raw.get(key))
    for key in ("rerouted", "traveled", "volunteered", "airportChanged", "moreConnections", "downgraded",
                "renumberedOnly", "cancelledLeg"):
        facts[key] = _flag(raw.get(key))
    if facts["oneWayFare"] is None and facts["ticketTotal"] is not None:
        # A round trip's fare per direction isn't on the ticket; half is the honest estimate.
        facts["oneWayFare"] = facts["ticketTotal"] / 2 if _flag(raw.get("roundTrip")) else facts["ticketTotal"]
        facts["oneWayFareEstimated"] = bool(_flag(raw.get("roundTrip")))
    return facts


def evaluate(raw):
    """
    What is owed for one disruption.

    Returns ``{"facts", "regimes", "entitlements", "alternatives", "notOwed",
    "owed", "needs", "summary"}``. ``owed`` lists the cash the traveler can
    claim without giving anything up, per currency; refunds (which mean not
    flying) are in ``entitlements`` but not in ``owed``.
    """
    facts = normalize(raw)
    kind = facts["kind"]
    needs, not_owed = [], []
    if kind not in KINDS:
        return {"facts": facts, "regimes": [], "entitlements": [], "alternatives": [], "notOwed": [],
                "owed": [], "needs": ["What happened"], "summary": "Tell Flyby what happened."}
    if not facts["origin"] or not facts["destination"]:
        needs.append("The flight's airports")
    regimes = regimes_for(facts["journeyOrigin"], facts["finalDestination"], facts["carrier"]) \
        if facts["origin"] and facts["destination"] else []
    # The flight's own airports matter too (a connection inside the EU on a trip that starts in the US).
    for regime in regimes_for(facts["origin"], facts["destination"], facts["carrier"]):
        if regime not in regimes:
            regimes.append(regime)

    compensation = []
    extras = []
    if kind in ("delay", "cancellation", "schedule_change", "denied_boarding"):
        for regime in ("EU261", "UK261"):
            if regime in regimes:
                found, reason = _eu_compensation(facts, regime)
                if found:
                    compensation.append(found)
                elif reason:
                    not_owed.append(reason)
                extras.extend(_eu_extras(facts, regime))
        if "APPR" in regimes:
            found, reason = _appr(facts)
            if found:
                compensation.append(found)
            elif reason:
                not_owed.append(reason)
        if "US" in regimes:
            found, reason = _us_bumping(facts)
            if found:
                compensation.append(found)
            elif reason:
                not_owed.append(reason)
            found, reason = _us_refund(facts)
            if found:
                extras.append(found)
            elif reason:
                not_owed.append(reason)
        if kind == "delay" and "US" in regimes and not compensation and not any(
                r in regimes for r in ("EU261", "UK261", "APPR")):
            not_owed.append("US law sets no cash payment for a delay you flew. If the delay was the airline's fault, "
                            "its customer service plan usually covers meals and a hotel — send the receipts.")
        if facts.get("arrivalDelayMinutes") is None and kind in ("delay", "denied_boarding"):
            needs.append("How late you arrived" if kind == "delay" else "When your new flight landed")
    else:
        extras.extend(_bags(facts))
        if kind == "bag_delayed" and facts.get("bagDelayHours") is None:
            needs.append("How many hours the bag was late")

    # One compensation scheme per event: keep the largest, name the rest.
    compensation.sort(key=lambda e: -(e["amount"] or 0) * _ROUGH_USD.get(e["currency"], 1.0))
    chosen, alternatives = compensation[:1], compensation[1:]
    if chosen and alternatives:
        chosen[0]["conditions"].append(
            "Also covered by " + ", ".join(a["lawName"] for a in alternatives)
            + "; you can be paid under one of these, not both — this is the largest.")
    # Refunds under two schemes are the same money: keep one.
    seen_groups, merged = set(), []
    for item in extras:
        if item["group"] == "refund" and "refund" in seen_groups:
            continue
        seen_groups.add(item["group"])
        merged.append(item)
    entitlements = chosen + merged

    owed = {}
    for item in entitlements:
        if item.get("cash") and item.get("amount"):
            owed[item["currency"]] = round(owed.get(item["currency"], 0) + float(item["amount"]), 2)
    owed_list = [{"amount": amount, "currency": currency} for currency, amount in owed.items()]

    if owed_list:
        summary = "You're owed " + " and ".join(money(o["amount"], o["currency"]) for o in owed_list) + "."
    elif any(e["kind"] == "refund" for e in entitlements):
        summary = "You're owed a full refund if you don't take the flight."
    elif entitlements:
        summary = "The airline owes you your costs; add the amounts to claim them."
    elif needs:
        summary = "Flyby needs a little more to check this."
    else:
        summary = "No money is owed under the rules that cover this flight."
    return {
        "facts": facts,
        "regimes": regimes,
        "entitlements": entitlements,
        "alternatives": alternatives,
        "notOwed": not_owed,
        "owed": owed_list,
        "needs": needs,
        "summary": summary,
        "checked": CHECKED,
    }


# ---------------------------------------------------------------------------
# Facts from a Duffel airline-initiated change
# ---------------------------------------------------------------------------

def _parse(moment):
    try:
        return datetime.fromisoformat(str(moment).replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def facts_from_airline_change(change, flight=None):
    """
    The facts of a Duffel airline-initiated change, journey by journey.

    Duffel lists the slices it removed and the slices that replace them. Each
    removed slice is matched to the added slice between the same cities; a
    removed slice with no replacement is a cancellation. Times are compared as
    the airline wrote them (local at each airport), which is what the rules use.
    Returns a list of fact dicts (one per affected journey), possibly empty.
    """
    flight = flight or {}
    removed = [s for s in (change or {}).get("removed") or [] if isinstance(s, dict)]
    added = [s for s in (change or {}).get("added") or [] if isinstance(s, dict)]
    created = _parse((change or {}).get("created_at"))
    out = []
    for old in removed:
        old_segments = old.get("segments") or []
        if not old_segments:
            continue
        o = ((old_segments[0].get("origin") or {}).get("iata_code") or (old.get("origin") or {}).get("iata_code") or "")
        d = ((old_segments[-1].get("destination") or {}).get("iata_code")
             or (old.get("destination") or {}).get("iata_code") or "")
        match = None
        for new in added:
            new_segments = new.get("segments") or []
            if not new_segments:
                continue
            no = (new_segments[0].get("origin") or {}).get("iata_code") or (new.get("origin") or {}).get("iata_code")
            nd = ((new_segments[-1].get("destination") or {}).get("iata_code")
                  or (new.get("destination") or {}).get("iata_code"))
            if no == o and nd == d:
                match = new
                break
        if match is None:
            for new in added:  # same final destination from a different airport: an airport change
                new_segments = new.get("segments") or []
                nd = ((new_segments[-1].get("destination") or {}).get("iata_code") if new_segments else None)
                if new_segments and (nd == d or (new_segments[0].get("origin") or {}).get("iata_code") == o):
                    match = new
                    break
        first = old_segments[0]
        carrier = ((first.get("operating_carrier") or {}).get("iata_code")
                   or (first.get("marketing_carrier") or {}).get("iata_code") or carrier_code(flight.get("flightNumber")))
        number = f"{(first.get('marketing_carrier') or {}).get('iata_code') or carrier}" \
                 f"{first.get('marketing_carrier_flight_number') or first.get('operating_carrier_flight_number') or ''}"
        old_dep, old_arr = _parse(first.get("departing_at")), _parse(old_segments[-1].get("arriving_at"))
        facts = {
            "origin": o, "destination": d, "journeyOrigin": o, "finalDestination": d,
            "carrier": carrier, "airline": flight.get("airline") or "", "flightNumber": number,
            "flightDate": (first.get("departing_at") or "")[:10],
            "scheduledDeparture": first.get("departing_at"), "scheduledArrival": old_segments[-1].get("arriving_at"),
            "noticeDays": round((old_dep - created).total_seconds() / 86400, 1) if old_dep and created else None,
            "ticketTotal": flight.get("price"), "ticketCurrency": flight.get("currency") or "USD",
            "roundTrip": flight.get("tripType") == "round_trip",
            "source": "duffel_change", "changeId": (change or {}).get("id"),
        }
        if match is None:
            facts.update(kind="cancellation")
        else:
            new_segments = match.get("segments") or []
            new_dep, new_arr = _parse(new_segments[0].get("departing_at")), _parse(new_segments[-1].get("arriving_at"))
            facts.update(
                kind="schedule_change",
                newDeparture=new_segments[0].get("departing_at"), newArrival=new_segments[-1].get("arriving_at"),
                departureShiftMinutes=round((new_dep - old_dep).total_seconds() / 60) if new_dep and old_dep else None,
                arrivalDelayMinutes=round((new_arr - old_arr).total_seconds() / 60) if new_arr and old_arr else None,
                airportChanged=((new_segments[0].get("origin") or {}).get("iata_code") != o
                                or (new_segments[-1].get("destination") or {}).get("iata_code") != d),
                moreConnections=len(new_segments) > len(old_segments),
                rerouted=True,
            )
            if facts.get("departureShiftMinutes") is not None and facts["departureShiftMinutes"] < 0:
                facts["rerouteDepartEarlierMinutes"] = -facts["departureShiftMinutes"]
            same_times = facts.get("departureShiftMinutes") == 0 and facts.get("arrivalDelayMinutes") == 0
            new_number = (f"{(new_segments[0].get('marketing_carrier') or {}).get('iata_code') or ''}"
                          f"{new_segments[0].get('marketing_carrier_flight_number') or ''}")
            if same_times and not facts["airportChanged"] and not facts["moreConnections"] and new_number != number:
                facts["renumberedOnly"] = True
        out.append(facts)
    return out
