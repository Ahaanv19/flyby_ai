"""
Flyby AI — what the emails say.

Each function returns ``(subject, text, html)`` for one kind of email. They are
plain functions of their arguments — no database, no request — so an email can
be read, tested and changed without running anything else.

Two rules hold for every one of them:

* **Only facts.** A booking email states what the airline or hotel confirmed —
  the confirmation code, the flights, the amount charged — taken from their
  response. Nothing is filled in or estimated.
* **Every value is escaped.** Names, cities and anything else that came from
  outside are HTML-escaped before they reach the page, so a traveler named
  ``<script>`` gets an email addressed to ``<script>``, not one that runs it.

The HTML is deliberately old-fashioned (tables, inline styles): that is what
renders the same in Gmail, Outlook and Apple Mail. Every email also carries a
plain-text version saying the same thing.
"""

import os
from datetime import datetime
from html import escape

BRAND = "Flyby AI"
INK = "#0f172a"
MUTED = "#64748b"
LINE = "#e2e8f0"
ACCENT = "#2563eb"
PAPER = "#f1f5f9"
# The Flyby wordmark at the top of every email. Mail apps load images from a public
# address, so this is the live backend's copy (1228×392, shown at 120×38).
LOGO_URL = os.getenv("EMAIL_LOGO_URL", "https://api.flybyai.net/static/assets/flyby-logo.png?v=3")


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

def _button(label, url):
    return (f'<table role="presentation" cellspacing="0" cellpadding="0" style="margin:24px 0 4px;"><tr>'
            f'<td style="background:{ACCENT};border-radius:8px;">'
            f'<a href="{escape(url, quote=True)}" style="display:inline-block;padding:12px 22px;'
            f'font-size:15px;font-weight:600;color:#ffffff;text-decoration:none;">{escape(label)}</a>'
            f'</td></tr></table>')


def _rows(pairs):
    """A two-column table of facts. Pairs with an empty value are left out."""
    cells = "".join(
        f'<tr><td style="padding:9px 0;border-bottom:1px solid {LINE};color:{MUTED};font-size:14px;'
        f'vertical-align:top;width:38%;">{escape(str(label))}</td>'
        f'<td style="padding:9px 0;border-bottom:1px solid {LINE};color:{INK};font-size:14px;'
        f'font-weight:600;vertical-align:top;">{escape(str(value))}</td></tr>'
        for label, value in pairs if value not in (None, "")
    )
    return (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            f'style="margin:18px 0 6px;border-top:1px solid {LINE};">{cells}</table>') if cells else ""


def _paragraph(text, muted=False):
    return (f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;'
            f'color:{MUTED if muted else INK};">{escape(text)}</p>')


def _logo_row():
    """The logo row above the card. If images are off, the alt text shows "Flyby" in the brand blue."""
    return (f'<tr><td style="padding:0 4px 16px;"><img src="{escape(LOGO_URL, quote=True)}" width="120" height="38" '
            f'alt="Flyby" style="display:block;width:120px;height:38px;border:0;outline:none;text-decoration:none;'
            f'font-size:18px;font-weight:700;color:#4084E5;"></td></tr>')


def _page(heading, body_html, footer=None):
    """Wrap a message body in the shared frame."""
    footer = footer or f"You're receiving this because you have a {BRAND} account."
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(heading)}</title></head>
<body style="margin:0;padding:0;background:{PAPER};">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{PAPER};">
<tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
{_logo_row()}
<tr><td style="background:#ffffff;border:1px solid {LINE};border-radius:14px;padding:30px 30px 26px;">
<h1 style="margin:0 0 16px;font-size:21px;line-height:1.3;font-weight:700;color:{INK};">{escape(heading)}</h1>
{body_html}
</td></tr>
<tr><td style="padding:18px 6px 0;font-size:12px;line-height:1.6;color:{MUTED};">{escape(footer)}</td></tr>
</table>
</td></tr></table>
</body></html>"""


def _first_name(name):
    return (name or "").strip().split(" ")[0] or "there"


def _money(amount, currency="USD"):
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    symbol = "$" if (currency or "USD").upper() == "USD" else f"{(currency or '').upper()} "
    return f"{symbol}{value:,.2f}"


def _moment(iso):
    """An ISO date-time as "Tue, Dec 8 · 7:40 AM"; a date as "Tue, Dec 8, 2026"."""
    text = (iso or "").strip()
    try:
        if "T" in text:
            when = datetime.fromisoformat(text[:19])
            hour = when.hour % 12 or 12
            return f"{when.strftime('%a, %b')} {when.day} · {hour}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}"
        when = datetime.fromisoformat(text[:10])
        return f"{when.strftime('%a, %b')} {when.day}, {when.year}"
    except ValueError:
        return text


def _day(value):
    """A trip date as just its day ("2026-12-15"): trips carry a time only so browsers keep the right day."""
    return str(value or "")[:10]


def _utc_stamp(when):
    hour = when.hour % 12 or 12
    return f"{when.strftime('%b')} {when.day}, {when.year} at {hour}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'} UTC"


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------

def welcome(name, app_url):
    subject = f"Welcome to {BRAND}"
    intro = f"Hi {_first_name(name)}, your account is ready."
    points = [
        "Type a trip the way you'd say it — \"Chicago next Tuesday for a 3 PM meeting\" — and Flyby finds and ranks real flights for it.",
        "Connect your Google or Outlook calendar and Flyby spots the meetings that need a trip.",
        "Booked trips file their own expenses.",
    ]
    text = "\n".join([intro, "", *[f"- {p}" for p in points], "", f"Open Flyby: {app_url}"])
    html = _page(f"Welcome to {BRAND}", _paragraph(intro) + "".join(_paragraph(p, muted=True) for p in points)
                 + _button("Open Flyby", app_url))
    return subject, text, html


def sign_in(name, when, browser=None, ip_address=None, app_url=None, method=None):
    subject = f"New sign-in to your {BRAND} account"
    stamp = _utc_stamp(when)
    how = {"oauth": "Google or Microsoft sign-in"}.get(method or "", "Email and password")
    intro = f"Hi {_first_name(name)}, your {BRAND} account was just signed in to."
    warning = ("If this was you, there's nothing to do. If it wasn't, change your password now "
               "and check the devices signed in to your account under Settings → Security.")
    facts = [("When", stamp), ("How", how), ("Browser", browser if browser and browser != "Unknown" else None),
             ("IP address", ip_address if ip_address and ip_address != "unknown" else None)]
    text = "\n".join([intro, "", *[f"{k}: {v}" for k, v in facts if v], "", warning]
                     + ([f"", f"Security settings: {app_url}/settings"] if app_url else []))
    html = _page("New sign-in to your account", _paragraph(intro) + _rows(facts) + _paragraph(warning, muted=True)
                 + (_button("Review security settings", f"{app_url}/settings") if app_url else ""),
                 footer="Sign-in alerts can be turned off in Settings → Notifications.")
    return subject, text, html


def password_changed(name, when, ip_address=None, app_url=None):
    subject = f"Your {BRAND} password was changed"
    intro = f"Hi {_first_name(name)}, the password for your {BRAND} account was changed."
    warning = ("If you made this change, you're all set. If you didn't, reset your password right away "
               "— someone else may have access to your account.")
    facts = [("When", _utc_stamp(when)), ("IP address", ip_address if ip_address and ip_address != "unknown" else None)]
    text = "\n".join([intro, "", *[f"{k}: {v}" for k, v in facts if v], "", warning])
    html = _page("Your password was changed", _paragraph(intro) + _rows(facts) + _paragraph(warning, muted=True)
                 + (_button("Reset password", f"{app_url}/forgot-password") if app_url else ""),
                 footer="Security notices like this one are always sent.")
    return subject, text, html


def password_reset(name, link, minutes=30):
    subject = f"Reset your {BRAND} password"
    intro = f"Hi {_first_name(name)}, we received a request to reset your {BRAND} password."
    expiry = f"This link works for {minutes} minutes and can be used once."
    ignore = "If you didn't ask for this, you can ignore this email — your password hasn't changed."
    text = "\n".join([intro, "", f"Reset your password: {link}", "", expiry, ignore])
    html = _page("Reset your password", _paragraph(intro) + _button("Choose a new password", link)
                 + _paragraph(expiry, muted=True) + _paragraph(ignore, muted=True),
                 footer="Security notices like this one are always sent.")
    return subject, text, html


def portal_setup(name, google_email, link, *, inviter_name=None, hours=72, console=False, website_password=True):
    """An admin linked a work Google account: choose the portal ID and password for it."""
    subject = f"Set up your {BRAND} sign-in for {google_email}"
    who = (inviter_name or "").strip() or f"A {BRAND} admin"
    intro = f"Hi {_first_name(name)}, {who} linked your Google account {google_email} to your {BRAND} account."
    where = f"Google and the {BRAND} console" if console else "Google"
    explain = (f"When you sign in to {where} with {google_email}, you'll use a portal ID and password. "
               "Choose them now.")
    expiry = (f"This link works for {hours // 24} days and can be used once. If it expires, ask your "
              f"{BRAND} admin to send a new one.")
    # Only accounts under a personal email have a website password; @flybyai.net ones don't.
    separate = f"Your {BRAND} website password doesn't change." if website_password else ""
    google = ("If Google emailed you a temporary password, you can ignore it. You sign in with this "
              "portal login.")
    ignore = f"If you weren't expecting this, don't use the link, and tell your {BRAND} admin."
    text = "\n".join([intro, "", explain, "", f"Choose your portal ID and password: {link}", "", google, "",
                      expiry] + ([separate] if separate else []) + [ignore])
    html = _page("Choose your portal login",
                 _paragraph(intro) + _paragraph(explain) + _button("Choose my portal ID and password", link)
                 + _paragraph(google) + _paragraph(expiry, muted=True)
                 + (_paragraph(separate, muted=True) if separate else "")
                 + _paragraph(ignore, muted=True),
                 footer="Security notices like this one are always sent.")
    return subject, text, html


def _message_paragraphs(message):
    return "".join(_paragraph(line) for line in message.splitlines() if line.strip())


def team_message(sender_name, sender_email, recipient_name, company_name, message, app_url=None):
    """A teammate wrote to this person from the Team page or a shared trip calendar."""
    first = _first_name(sender_name)
    subject = f"{sender_name} sent you a message on {BRAND}"
    intro = (f"Hi {_first_name(recipient_name)}, {sender_name}"
             + (f" from {company_name}" if company_name else "") + " sent you this on Flyby:")
    reply = f"Reply to this email to answer {first} ({sender_email})."
    text = "\n".join([intro, "", message, "", reply] + ([f"Open Flyby: {app_url}"] if app_url else []))
    quote = (f'<div style="margin:6px 0 18px;padding:14px 16px;border-left:3px solid {ACCENT};'
             f'background:{PAPER};border-radius:6px;">{_message_paragraphs(message)}</div>')
    html = _page(f"A message from {first}", _paragraph(intro) + quote + _paragraph(reply, muted=True)
                 + (_button("Open Flyby", app_url) if app_url else ""),
                 footer=f"Sent through {BRAND} by someone in your company.")
    return subject, text, html


def support_request(name, email, account_email, topic, message, page=None):
    """A person asked Flyby for help, from Settings."""
    subject = f"Support: {topic or 'Help request'} from {name or email}"
    rows = [("From", f"{name} <{email}>" if name else email), ("Flyby account", account_email),
            ("Topic", topic), ("Page", page)]
    text = "\n".join([f"{label}: {value}" for label, value in rows if value] + ["", message, "",
                      "Reply to this email to answer them."])
    html = _page("Support request", _rows(rows) + _message_paragraphs(message)
                 + _paragraph("Reply to this email to answer them.", muted=True),
                 footer="Sent from the Contact support form in Flyby.")
    return subject, text, html


def support_received(name, message):
    """The copy a person gets of what they sent to support."""
    subject = f"We got your message — {BRAND} support"
    intro = f"Hi {_first_name(name)}, thanks for writing. We'll reply to this address."
    text = "\n".join([intro, "", "What you sent:", "", message])
    html = _page("We got your message", _paragraph(intro) + _paragraph("What you sent:", muted=True)
                 + _message_paragraphs(message))
    return subject, text, html


def verification_code(name, code, minutes=10):
    """A two-step verification code, when texting isn't set up."""
    subject = f"{code} is your {BRAND} verification code"
    intro = f"Hi {_first_name(name)}, here's your {BRAND} verification code:"
    expiry = f"It works for {minutes} minutes. If you didn't just try to sign in or turn on two-step verification, change your password."
    text = "\n".join([intro, "", code, "", expiry])
    big = (f'<p style="margin:8px 0 18px;font-size:30px;font-weight:700;letter-spacing:6px;color:{INK};'
           f'font-family:ui-monospace,Menlo,monospace;">{escape(code)}</p>')
    html = _page("Your verification code", _paragraph(intro) + big + _paragraph(expiry, muted=True),
                 footer="Security notices like this one are always sent.")
    return subject, text, html


def two_factor_changed(name, enabled, when):
    state = "turned on" if enabled else "turned off"
    subject = f"Two-step verification was {state}"
    intro = f"Hi {_first_name(name)}, two-step verification on your {BRAND} account was {state}."
    warning = ("If this was you, there's nothing to do. If it wasn't, change your password now."
               if enabled else
               "Your account is now protected by your password alone. If you didn't do this, "
               "change your password now and turn two-step verification back on.")
    text = "\n".join([intro, "", f"When: {_utc_stamp(when)}", "", warning])
    html = _page(f"Two-step verification {state}", _paragraph(intro) + _rows([("When", _utc_stamp(when))])
                 + _paragraph(warning, muted=True), footer="Security notices like this one are always sent.")
    return subject, text, html


def test_message(name, sender):
    subject = f"{BRAND} email is working"
    intro = f"Hi {_first_name(name)}, this is a test from {BRAND}."
    detail = (f"It was sent from {sender}. Sign-in alerts, booking confirmations and password resets "
              "will arrive from the same address.")
    return subject, f"{intro}\n\n{detail}", _page("Email is working", _paragraph(intro) + _paragraph(detail, muted=True))


# ---------------------------------------------------------------------------
# Trips
# ---------------------------------------------------------------------------

def _order_journeys(order):
    """
    Each direction of a Duffel order as plain facts: route, times, flights.

    Read straight from the order the airline confirmed.
    """
    journeys = []
    for index, flight_slice in enumerate(order.get("slices") or []):
        segments = flight_slice.get("segments") or []
        if not segments:
            continue
        first, last = segments[0], segments[-1]
        flights = ", ".join(
            f"{(seg.get('marketing_carrier') or {}).get('iata_code') or ''}"
            f"{seg.get('marketing_carrier_flight_number') or ''}".strip()
            for seg in segments
        )
        via = [(seg.get("destination") or {}).get("iata_code") for seg in segments[:-1]]
        via = [code for code in via if code]
        journeys.append({
            "label": "Outbound" if index == 0 else ("Return" if index == 1 else f"Flight {index + 1}"),
            "route": f"{(first.get('origin') or {}).get('iata_code') or ''} → "
                     f"{(last.get('destination') or {}).get('iata_code') or ''}",
            "departs": _moment(first.get("departing_at")),
            "arrives": _moment(last.get("arriving_at")),
            "flights": flights,
            "stops": "Nonstop" if not via else f"{len(via)} stop{'s' if len(via) != 1 else ''} via {', '.join(via)}",
            "airline": (first.get("marketing_carrier") or {}).get("name") or "",
        })
    return journeys


def flight_booked(name, order, app_url=None):
    """Confirmation for a flight the airline has just ticketed."""
    reference = order.get("booking_reference") or ""
    journeys = _order_journeys(order)
    travelers = ", ".join(
        " ".join(part for part in (p.get("given_name"), p.get("family_name")) if part)
        for p in (order.get("passengers") or [])
    )
    total = _money(order.get("total_amount"), order.get("total_currency"))
    airline = ((order.get("owner") or {}).get("name")) or (journeys[0]["airline"] if journeys else "")
    route = journeys[0]["route"] if journeys else "your trip"

    subject = f"Flight booked: {route}" + (f" · confirmation {reference}" if reference else "")
    intro = f"Hi {_first_name(name)}, your flight is booked and ticketed."
    facts = [("Airline confirmation", reference), ("Airline", airline), ("Travelers", travelers), ("Total charged", total)]
    reminder = (f"Use confirmation {reference} to check in or manage the booking on the airline's website."
                if reference else "")

    text_lines = [intro, "", *[f"{k}: {v}" for k, v in facts if v]]
    blocks = _paragraph(intro) + _rows(facts)
    for journey in journeys:
        text_lines += ["", f"{journey['label']}: {journey['route']}", f"  Departs {journey['departs']}",
                       f"  Arrives {journey['arrives']}", f"  {journey['flights']} · {journey['stops']}"]
        blocks += (f'<p style="margin:20px 0 0;font-size:13px;font-weight:700;letter-spacing:.04em;'
                   f'text-transform:uppercase;color:{MUTED};">{escape(journey["label"])} · {escape(journey["route"])}</p>'
                   + _rows([("Departs", journey["departs"]), ("Arrives", journey["arrives"]),
                            ("Flights", journey["flights"]), ("Stops", journey["stops"])]))
    if reminder:
        text_lines += ["", reminder]
        blocks += _paragraph(reminder, muted=True)
    if app_url:
        text_lines += ["", f"View your trip: {app_url}/trips"]
        blocks += _button("View your trip", f"{app_url}/trips")
    return subject, "\n".join(text_lines), _page("Your flight is booked", blocks,
                                                 footer="Booking confirmations are always sent.")


def hotel_reserved(name, booking, app_url=None):
    """Confirmation for a hotel reservation the hotel has just accepted."""
    hotel = booking.get("hotelName") or "your hotel"
    reference = booking.get("reference") or ""
    subject = f"Hotel reserved: {hotel}" + (f" · confirmation {reference}" if reference else "")
    intro = f"Hi {_first_name(name)}, your room at {hotel} is reserved."
    facts = [("Hotel confirmation", reference), ("Hotel", booking.get("hotelName")),
             ("Check-in", _moment(booking.get("checkInDate"))), ("Check-out", _moment(booking.get("checkOutDate"))),
             ("Total", _money(booking.get("totalAmount") or booking.get("totalPrice"), booking.get("currency")))]
    keys = (booking.get("keyCollection") or "").strip()
    text_lines = [intro, "", *[f"{k}: {v}" for k, v in facts if v]] + (["", f"Getting your key: {keys}"] if keys else [])
    blocks = _paragraph(intro) + _rows(facts) + (_paragraph(f"Getting your key: {keys}", muted=True) if keys else "")
    if app_url:
        text_lines += ["", f"View your trip: {app_url}/trips"]
        blocks += _button("View your trip", f"{app_url}/trips")
    return subject, "\n".join(text_lines), _page("Your hotel is reserved", blocks,
                                                 footer="Booking confirmations are always sent.")


def trip_added(name, trip, app_url=None):
    """A flight the traveler booked on an airline's own site and added to Flyby."""
    flight = trip.get("flight") or {}
    site = flight.get("bookedVia") or "the airline's site"
    destination = trip.get("destination") or "your trip"
    reference = flight.get("bookingReference") or ""
    subject = f"Trip saved: {destination}"
    intro = (f"Hi {_first_name(name)}, the flight you booked on {site} is now saved in {BRAND} "
             f"with your trip and expenses.")
    note = f"Flyby didn't book or charge this — changes and cancellations are made on {site}."
    facts = [("Destination", destination), ("Airline", flight.get("airline")), ("Confirmation", reference),
             ("Departs", _moment(_day(trip.get("startDate")))), ("Returns", _moment(_day(trip.get("endDate")))),
             ("Amount you entered", _money(flight.get("price")) if flight.get("price") else None)]
    text_lines = [intro, "", *[f"{k}: {v}" for k, v in facts if v], "", note]
    blocks = _paragraph(intro) + _rows(facts) + _paragraph(note, muted=True)
    if app_url:
        text_lines += ["", f"View your trip: {app_url}/trips"]
        blocks += _button("View your trip", f"{app_url}/trips")
    return subject, "\n".join(text_lines), _page("Trip saved", blocks,
                                                 footer="Trip emails can be turned off in Settings → Notifications.")


def trip_cancelled(name, trip, app_url=None):
    """A trip marked cancelled in Flyby. Says plainly what that does and doesn't do."""
    flight = trip.get("flight") or {}
    destination = trip.get("destination") or "your trip"
    reference = flight.get("bookingReference") or ""
    subject = f"Trip cancelled in {BRAND}: {destination}"
    intro = f"Hi {_first_name(name)}, your trip to {destination} was marked as cancelled in {BRAND}."
    warning = (f"This does not cancel the ticket with the airline. If you hold a booking"
               f"{f' (confirmation {reference})' if reference else ''}, cancel or change it with the airline "
               f"to get any refund or credit you're due."
               if reference else
               "No airline booking was recorded on this trip, so there is nothing further to cancel.")
    facts = [("Destination", destination), ("Airline", flight.get("airline")), ("Confirmation", reference),
             ("Was departing", _moment(_day(trip.get("startDate"))))]
    text_lines = [intro, "", *[f"{k}: {v}" for k, v in facts if v], "", warning]
    blocks = _paragraph(intro) + _rows(facts) + _paragraph(warning, muted=True)
    if app_url:
        blocks += _button("View your trips", f"{app_url}/trips")
    return subject, "\n".join(text_lines), _page("Trip cancelled", blocks,
                                                 footer="Trip emails can be turned off in Settings → Notifications.")


# ---------------------------------------------------------------------------
# Company portals
# ---------------------------------------------------------------------------

def intern_welcome():
    """
    Sent to a new intern once their signed onboarding letter is uploaded on the
    console's Interns page. The text Ahaan wrote for the first one (Gabriela).
    """
    subject = f"Welcome to the {BRAND} team"
    paras = [
        "Greetings,",
        f"If you\u2019ve received this email, your onboarding letter has been processed. Welcome to the {BRAND} team! "
        "We are so excited to work with you!",
        "Please make sure you\u2019re in contact with Ahaan, our Work Experience Program Director. He\u2019ll be your "
        "supervisor, working closely with you throughout your internship, and your main point of contact for any "
        "questions. You can reach him at ahaan@flybyai.net or via his number.",
        "Welcome aboard!",
    ]
    sign = (f'<p style="margin:18px 0 0;font-size:15px;line-height:1.6;color:{INK};">'
            f"Best regards,<br>The {escape(BRAND)} Team</p>")
    html = _page(f"Welcome to the {BRAND} team", "".join(_paragraph(p) for p in paras) + sign,
                 footer=f"Sent by the {BRAND} team. Reply to this email to reach Ahaan.")
    text = "\n\n".join(paras) + f"\n\nBest regards,\nThe {BRAND} Team"
    return subject, text, html


# ---------------------------------------------------------------------------
# Employees: work-hour certifications (console Employees page)
# ---------------------------------------------------------------------------

BRAND_BLUE = "#4084E5"     # the Flyby wordmark colour
CERT_GREEN = "#166534"
CERT_GREEN_BG = "#dcfce7"
PROGRAM = "Work Experience Program"


def _banner_page(eyebrow, heading, body_html, footer):
    """Like ``_page`` but the card opens with a Flyby-blue banner. Kept separate
    so every other email's layout stays exactly as it is."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(heading)}</title></head>
<body style="margin:0;padding:0;background:{PAPER};">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{PAPER};">
<tr><td align="center" style="padding:32px 16px;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
{_logo_row()}
<tr><td style="background:#ffffff;border:1px solid {LINE};border-radius:14px;overflow:hidden;">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0">
<tr><td style="background:{BRAND_BLUE};background-image:linear-gradient(135deg,{BRAND_BLUE},{ACCENT});padding:24px 30px 22px;border-radius:14px 14px 0 0;">
<div style="font-size:11px;font-weight:700;letter-spacing:0.14em;text-transform:uppercase;color:#dbeafe;">{escape(eyebrow)}</div>
<div style="margin-top:6px;font-size:22px;line-height:1.3;font-weight:700;color:#ffffff;">{escape(heading)}</div>
</td></tr>
<tr><td style="padding:24px 30px 26px;">
{body_html}
</td></tr>
</table>
</td></tr>
<tr><td style="padding:18px 6px 0;font-size:12px;line-height:1.6;color:{MUTED};">{escape(footer)}</td></tr>
</table>
</td></tr></table>
</body></html>"""


def _certified_badge(label="Officially certified"):
    return (f'<div style="margin:0 0 16px;"><span style="display:inline-block;padding:6px 12px;border-radius:999px;'
            f'background:{CERT_GREEN_BG};color:{CERT_GREEN};font-size:12px;font-weight:700;letter-spacing:0.06em;'
            f'text-transform:uppercase;">&#10003; {escape(label)}</span></div>')


def _summary_card(title, pairs):
    """A bordered card of facts with a small title, for certification emails."""
    rows = "".join(
        f'<tr><td style="padding:9px 16px;border-top:1px solid {LINE};color:{MUTED};font-size:14px;width:44%;">'
        f'{escape(str(label))}</td><td style="padding:9px 16px;border-top:1px solid {LINE};color:{INK};'
        f'font-size:14px;font-weight:700;">{escape(str(value))}</td></tr>'
        for label, value in pairs if value not in (None, ""))
    return (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:18px 0 18px;'
            f'border:1px solid {LINE};border-radius:12px;border-collapse:separate;background:#f8fafc;">'
            f'<tr><td colspan="2" style="padding:11px 16px;font-size:11px;font-weight:700;letter-spacing:0.12em;'
            f'text-transform:uppercase;color:{BRAND_BLUE};">{escape(title)}</td></tr>{rows}</table>')


def _certified_by(signer_name, signer_title):
    return (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:8px;'
            f'border-top:1px solid {LINE};"><tr><td style="padding-top:14px;font-size:13px;line-height:1.6;color:{MUTED};">'
            f'<span style="font-weight:700;color:{INK};">Certified by {BRAND}</span> &middot; {PROGRAM}<br>'
            f'{escape(signer_name)}, {escape(signer_title)}</td></tr></table>')


def _plural_hours(hours):
    return f"{hours} hour" if hours == "1" else f"{hours} hours"


def hours_certified(name, week, hours, total_hours, certified_on, signer_name, signer_title, updated=False):
    """
    To an employee when an admin saves their hours for a week on the console's
    Employees page. ``hours`` / ``total_hours`` are display strings ("12.5");
    ``certified_on`` is a display date ("December 10, 2026").
    """
    subject = (f"Week {week} hours {'updated and ' if updated else ''}certified: {_plural_hours(hours)}")
    intro = (f"Your hours for Week {week} have been {'updated, ' if updated else ''}processed and officially "
             f"certified by {BRAND}.")
    facts = [("Employee", name), ("Week", f"Week {week}"), ("Certified hours", _plural_hours(hours)),
             ("Total hours to date", _plural_hours(total_hours)), ("Date certified", certified_on)]
    closing = (f"These hours are now part of your official work experience record with {BRAND}. "
               "If anything looks wrong, reply to this email.")
    body = (_certified_badge() + _paragraph(f"Hi {_first_name(name)},") + _paragraph(intro)
            + _summary_card("Certification summary", facts) + _paragraph(closing, muted=True)
            + _certified_by(signer_name, signer_title))
    html = _banner_page(PROGRAM, f"Week {week} hours certified", body,
                        footer=f"Sent by the {BRAND} team. Reply to this email to reach {signer_name.split()[0]}.")
    text = "\n".join([
        f"Hi {_first_name(name)},", "", intro, "",
        *(f"{label}: {value}" for label, value in facts), "",
        closing, "",
        f"Certified by {BRAND} · {PROGRAM}", f"{signer_name}, {signer_title}",
    ])
    return subject, text, html


def certificate_issued(name, role, total_hours, weeks_logged, issued_on, number, signer_name, signer_title):
    """To an employee with their work-experience certification letter (PDF) attached."""
    subject = f"Your {BRAND} work experience certification letter"
    intro = (f"Attached is your official work experience certification letter from {BRAND}. It certifies "
             f"{_plural_hours(total_hours)} of work experience completed as of {issued_on}.")
    facts = [("Employee", name), ("Role", role), ("Total certified hours", _plural_hours(total_hours)),
             ("Weeks logged", str(weeks_logged)), ("Date issued", issued_on), ("Certificate no.", number)]
    closing = "Keep the attached PDF as formal proof of your work experience. Reply to this email with any questions."
    body = (_certified_badge("Certification letter issued") + _paragraph(f"Hi {_first_name(name)},")
            + _paragraph(intro) + _summary_card("Certificate details", facts) + _paragraph(closing, muted=True)
            + _certified_by(signer_name, signer_title))
    html = _banner_page(PROGRAM, "Your certification letter", body,
                        footer=f"Sent by the {BRAND} team. Reply to this email to reach {signer_name.split()[0]}.")
    text = "\n".join([
        f"Hi {_first_name(name)},", "", intro, "",
        *(f"{label}: {value}" for label, value in facts), "",
        closing, "",
        f"Certified by {BRAND} · {PROGRAM}", f"{signer_name}, {signer_title}",
    ])
    return subject, text, html


# ---------------------------------------------------------------------------
# Employees: portal logins, Google accounts and timesheets
# ---------------------------------------------------------------------------

def _big_value(label, value):
    """A labelled value set large, like a Flyby ID someone has to type."""
    return (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:6px 0 18px;'
            f'border:1px solid {LINE};border-radius:12px;background:#f8fafc;"><tr><td style="padding:14px 18px;">'
            f'<div style="font-size:11px;font-weight:700;letter-spacing:0.12em;text-transform:uppercase;'
            f'color:{BRAND_BLUE};">{escape(label)}</div>'
            f'<div style="margin-top:4px;font-size:28px;font-weight:700;letter-spacing:0.12em;color:{INK};'
            f'font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;">{escape(value)}</div>'
            f'</td></tr></table>')


def _steps(items):
    """A numbered list of steps (the order matters)."""
    rows = "".join(
        f'<tr><td style="width:30px;padding:6px 0;vertical-align:top;"><span style="display:inline-block;width:22px;'
        f'height:22px;border-radius:999px;background:{BRAND_BLUE};color:#ffffff;font-size:12px;font-weight:700;'
        f'line-height:22px;text-align:center;">{number}</span></td>'
        f'<td style="padding:7px 0;font-size:15px;line-height:1.5;color:{INK};">{escape(item)}</td></tr>'
        for number, item in enumerate(items, start=1))
    return (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin:4px 0 14px;">'
            f'{rows}</table>')


def portal_invite(name, flyby_id, link, sign_in_url, days=7, google_domain="flybyai.net", google_email=None,
                  console=False):
    """
    To an employee's personal email from the Employees page: their Flyby ID and
    the link to claim their portal login with it. ``google_email``: their Flyby
    Google account is already linked to the login they're setting up.
    ``console``: they're an admin, so the login opens the console too.
    """
    subject = f"Set up your {BRAND} portal login (Flyby ID {flyby_id})"
    intro = (f"You've been set up in the {BRAND} employee system. Your Flyby ID is your employee number: use it "
             "to claim your portal login, the portal ID and password you'll sign in to Flyby with.")
    steps = [
        "Open the link below.",
        f"Enter your Flyby ID, {flyby_id}.",
        "Choose a portal ID and a password (at least 12 characters). Keep them private.",
        (f"Sign in any time at {sign_in_url} to open the console and your company profile, where you log your "
         "weekly hours." if console else
         f"Sign in any time at {sign_in_url} to open your company profile, where you log your weekly hours "
         "and see your information."),
    ]
    if google_email:
        google = (f"Your {BRAND} Google account, {google_email}, is already linked: once you're set up, sign in to "
                  "Google with this same portal ID and password.")
    else:
        google = (f"When your @{google_domain} Google account is ready, we'll email you here. You'll sign in to it "
                  "with this same portal ID and password.")
    expiry = (f"This link works for {days} days and only once. If it expires, ask Ahaan to send a new one. "
              "Flyby will never ask you for your password by email.")
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _big_value("Your Flyby ID", flyby_id)
            + _steps(steps) + _button("Claim my portal login", link) + _paragraph(google)
            + _paragraph(expiry, muted=True))
    html = _banner_page("Employee portal", "Claim your portal login", body,
                        footer=f"Sent by the {BRAND} team. Reply to this email to reach Ahaan.")
    text = "\n".join([
        f"Hi {_first_name(name)},", "", intro, "", f"Your Flyby ID: {flyby_id}", "",
        *(f"{number}. {item}" for number, item in enumerate(steps, start=1)), "",
        f"Claim your portal login: {link}", "", google, "", expiry,
    ])
    return subject, text, html


def google_account_ready(name, google_email, portal_id, sign_in_url):
    """To an employee's personal email once an admin links their @flybyai.net Google account."""
    subject = f"Your {BRAND} Google account is ready: {google_email}"
    intro = (f"Your {BRAND} Google account, {google_email}, has been set up and activated, and it's linked to your "
             "portal login.")
    steps = [
        f"Go to accounts.google.com (or Gmail) and enter {google_email}.",
        "Google sends you to the Flyby sign-in page.",
        "Sign in with your portal ID and password. That's all: there's no separate Google password.",
    ]
    google = ("If Google emailed you a temporary password, you can ignore it. Your portal login is the only one "
              "you need.")
    profile = f"Your company profile is still at {sign_in_url}, with the same portal login."
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro)
            + _summary_card("Your sign-in", [("Flyby Google account", google_email), ("Portal ID", portal_id)])
            + _steps(steps) + _button("Sign in to Google", "https://accounts.google.com/")
            + _paragraph(google) + _paragraph(profile, muted=True))
    html = _banner_page("Employee portal", "Your Flyby Google account is ready", body,
                        footer=f"Sent by the {BRAND} team. Reply to this email to reach Ahaan.")
    text = "\n".join([
        f"Hi {_first_name(name)},", "", intro, "",
        f"Flyby Google account: {google_email}", f"Portal ID: {portal_id}", "",
        *(f"{number}. {item}" for number, item in enumerate(steps, start=1)), "",
        google, "", profile,
    ])
    return subject, text, html


def hours_submitted(employee_name, week, hours, note, review_url, correction=False, days=(), week_label=None,
                    reflection=()):
    """To the approver when an employee submits a timecard on their company profile.
    ``days`` is [(day label, shifts text, day total), ...] for the days worked; ``reflection`` is
    [(question, answer), ...] from their weekly reflection, if they wrote one."""
    kind = "a corrected timecard for" if correction else "their timecard for"
    label = week_label or f"Week {week}"
    subject = f"Approve timecard: {employee_name}, Week {week} ({_plural_hours(hours)})"
    intro = f"{employee_name} submitted {kind} {label}. It's waiting for your approval."
    facts = [("Employee", employee_name), ("Week", label), ("Total", _plural_hours(hours)), ("Note", note or None)]
    after = "Approving certifies the week's total and emails them the certification, as before."
    body = (_paragraph(intro) + _summary_card("Waiting for approval", facts)
            + (_summary_card("Day by day", [(day, f"{shifts} · {total}") for day, shifts, total in days]) if days else "")
            + (_summary_card("Their reflection", list(reflection)) if reflection else "")
            + _button("Review on the Employees page", review_url) + _paragraph(after, muted=True))
    html = _banner_page(PROGRAM, "Timecard waiting for approval", body,
                        footer=f"Sent to {BRAND} admins who approve timecards.")
    text = "\n".join([intro, "", *(f"{name}: {value}" for name, value in facts if value), "",
                      *(f"{day}: {shifts} ({total})" for day, shifts, total in days), "",
                      *([f"{question}: {answer}" for question, answer in reflection] + [""] if reflection else []),
                      f"Review: {review_url}", "", after])
    return subject, text, html


def hours_declined(name, week, hours, reason, profile_url):
    """To an employee when an admin declines hours they submitted."""
    subject = f"Week {week} timecard not approved"
    intro = (f"Your Week {week} timecard ({_plural_hours(hours)}) wasn't approved, so those hours aren't "
             "certified yet.")
    after = "Fix your Week {week} timecard and submit it again from your company profile.".format(week=week)
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro)
            + _summary_card("Reason", [("From your reviewer", reason)]) + _paragraph(after)
            + _button("Open my timecard", profile_url))
    html = _banner_page(PROGRAM, f"Week {week} hours need another look", body,
                        footer=f"Sent by the {BRAND} team. Reply to this email to reach Ahaan.")
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "", f"Reason: {reason}", "", after, profile_url])
    return subject, text, html


# ---------------------------------------------------------------------------
# Company profile: time off, questions, announcements, evaluations
# ---------------------------------------------------------------------------

PROFILE = "Company profile"
TEAM_FOOTER = f"Sent by the {BRAND} team. Reply to this email to reach Ahaan."


def _days_label(days):
    return f"{days} day" if days == 1 else f"{days} days"


def time_off_requested(employee_name, range_text, days, kind, note, review_url):
    """To the approver when an employee asks for time off on their company profile."""
    subject = f"Time off request: {employee_name}, {range_text}"
    intro = f"{employee_name} asked for time off: {range_text} ({_days_label(days)})."
    facts = [("Employee", employee_name), ("Dates", range_text), ("Days", _days_label(days)), ("Type", kind),
             ("Note", note or None)]
    body = (_paragraph(intro) + _summary_card("Waiting for a decision", facts)
            + _button("Review on the Requests page", review_url))
    html = _banner_page(PROFILE, "Time off waiting for a decision", body,
                        footer=f"Sent to {BRAND} admins who approve time off.")
    text = "\n".join([intro, "", *(f"{label}: {value}" for label, value in facts if value), "", f"Review: {review_url}"])
    return subject, text, html


def time_off_decided(name, approved, range_text, days, kind, note, decided_by, profile_url):
    """To an employee when an admin approves or denies their time off."""
    word = "approved" if approved else "not approved"
    subject = f"Time off {word}: {range_text}"
    intro = f"Your time off for {range_text} ({_days_label(days)}) was {word}" + (f" by {decided_by}." if decided_by else ".")
    facts = [("Dates", range_text), ("Type", kind), ("Decision", "Approved" if approved else "Not approved"),
             ("Note", note or None)]
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _summary_card("Time off", facts)
            + _button("Open my time off", profile_url))
    html = _banner_page(PROFILE, f"Time off {word}", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "",
                      *(f"{label}: {value}" for label, value in facts if value), "", profile_url])
    return subject, text, html


def question_received(employee_name, employee_email, topic, subject_line, message, review_url):
    """To the supervisor when an employee asks a question from their company profile."""
    subject = f"Question from {employee_name}: {subject_line}"
    intro = f"{employee_name} asked a question on their company profile. Reply to this email or answer it on the Requests page."
    body = (_paragraph(intro) + _summary_card("Question", [("From", f"{employee_name} · {employee_email}"),
                                                            ("About", topic), ("Subject", subject_line)])
            + _message_paragraphs(message) + _button("Answer on the Requests page", review_url))
    html = _banner_page(PROFILE, "New question", body, footer=f"Sent to {BRAND} admins.")
    text = "\n".join([intro, "", f"From: {employee_name} ({employee_email})", f"About: {topic}",
                      f"Subject: {subject_line}", "", message, "", f"Answer: {review_url}"])
    return subject, text, html


def question_answered(name, subject_line, answer, answered_by, help_url, updated=False):
    """To an employee when an admin answers their question."""
    subject = f"{'Updated answer' if updated else 'Answer'}: {subject_line}"
    intro = (f"{answered_by or 'Your admin'} {'updated the answer to' if updated else 'answered'} "
             f"your question “{subject_line}”.")
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _message_paragraphs(answer)
            + _button("See it on my profile", help_url))
    html = _banner_page(PROFILE, "Your question was answered", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "", answer, "", help_url])
    return subject, text, html


def announcement_posted(name, title, body_text, author, url):
    """To everyone on the Employees list when an admin posts an announcement."""
    subject = f"{BRAND} announcement: {title}"
    byline = f"From {author}" if author else f"From the {BRAND} team"
    body = (_paragraph(f"Hi {_first_name(name)},") + _message_paragraphs(body_text) + _paragraph(byline, muted=True)
            + _button("Open my company profile", url))
    html = _banner_page(PROFILE, title, body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", title, "", body_text, "", byline, "", url])
    return subject, text, html


def evaluation_shared(name, kind_label, evaluator, url):
    """To an employee when an admin shares an evaluation with them."""
    subject = f"Your {kind_label.lower()} is ready"
    intro = (f"{evaluator or 'Your admin'} shared your {kind_label.lower()} with you. Read it, and print or save it, "
             "from your company profile.")
    body = _paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _button("Read my evaluation", url)
    html = _banner_page(PROFILE, f"Your {kind_label.lower()} is ready", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "", url])
    return subject, text, html


def document_added(name, title, url):
    """To an employee when an admin adds a PDF to the Documents on their company profile."""
    subject = f"New in your Documents: {title}"
    intro = f"“{title}” was added to the Documents on your company profile. Open it there any time."
    body = _paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _button("Open my Documents", url)
    html = _banner_page(PROFILE, "Something new in your Documents", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "", url])
    return subject, text, html


def timecard_reminder(name, week_label, has_draft, url):
    """Friday afternoon, to an employee whose timecard for this week isn't submitted yet."""
    subject = f"Reminder: submit your {week_label.split(' (')[0]} timecard"
    intro = (f"Your timecard for {week_label} is saved as a draft but isn't submitted yet." if has_draft
             else f"Your timecard for {week_label} has no hours on it yet.")
    after = ("If you're done for the week, add your shifts and submit it so it can be approved. "
             "If you didn't work this week, you can ignore this.")
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _paragraph(after)
            + _button("Open my timecard", url))
    html = _banner_page(PROGRAM, "Your timecard isn't submitted yet", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "", after, "", url])
    return subject, text, html


def photo_reminder(name, starts_on, days_left, url):
    """A few days before someone starts, if their profile photo is still missing."""
    when = "tomorrow" if days_left == 1 else ("today" if days_left == 0 else f"in {days_left} days")
    subject = "Add your profile photo before you start"
    intro = (f"You start at {BRAND} {when} ({starts_on}). Your company profile still needs a photo: your timecard "
             "stays locked until it's there, and it goes on your staff ID card.")
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro)
            + _paragraph("It takes a minute: sign in, then choose Upload a photo next to your name.")
            + _button("Add my photo", url))
    html = _banner_page(PROFILE, "Add your profile photo", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "",
                      "Sign in, then choose Upload a photo next to your name.", "", url])
    return subject, text, html


def admin_digest(sections, url):
    """Monday morning, to the approver: everything waiting. ``sections`` is [(title, [line, ...]), ...]."""
    count = sum(len(lines) for _title, lines in sections)
    subject = f"Waiting for you on FlybyPath: {count} item{'' if count == 1 else 's'}"
    intro = "Here's what's waiting on the Employees page this week."
    body = _paragraph(intro)
    for title, lines in sections:
        if lines:
            body += _summary_card(f"{title} ({len(lines)})", [(line[0], line[1]) for line in lines])
    body += _button("Open the Employees page", url)
    html = _banner_page(PROGRAM, "Monday check-in", body, footer=f"Sent to {BRAND} admins every Monday when "
                                                                 "something is waiting.")
    text_lines = [intro, ""]
    for title, lines in sections:
        if lines:
            text_lines += [f"{title} ({len(lines)})", *(f"  {who}: {what}" for who, what in lines), ""]
    text = "\n".join(text_lines + [url])
    return subject, text, html


def reflection_replied(name, week_label, replier, reply, url):
    """To an employee when an admin replies to their weekly reflection."""
    subject = f"{replier or 'Your admin'} replied to your {week_label.split(' (')[0]} reflection"
    intro = f"{replier or 'Your admin'} replied to what you wrote for {week_label}:"
    body = (_paragraph(f"Hi {_first_name(name)},") + _paragraph(intro) + _message_paragraphs(reply)
            + _button("See it on my timecard", url))
    html = _banner_page(PROGRAM, "A reply to your reflection", body, footer=TEAM_FOOTER)
    text = "\n".join([f"Hi {_first_name(name)},", "", intro, "", reply, "", url])
    return subject, text, html


def portal_requested(company_name, domain, requester_name, requester_email, console_url):
    """To whoever reviews portals at Flyby: a new request is waiting."""
    subject = f"Company portal to verify: {company_name}"
    intro = f"{requester_name} ({requester_email}) asked for a company portal."
    facts = [("Company", company_name), ("Website", domain), ("Requested by", f"{requester_name} · {requester_email}")]
    text = "\n".join([intro, "", *[f"{k}: {v}" for k, v in facts if v], "", f"Review it: {console_url}"])
    html = _page("A company portal is waiting for review", _paragraph(intro) + _rows(facts)
                 + _button("Review in the console", console_url),
                 footer="Sent to the address set as PORTAL_REVIEW_EMAIL on the Flyby server.")
    return subject, text, html


def portal_verified(name, company_name, join_code, app_url=None):
    subject = f"{company_name} is live on {BRAND}"
    intro = f"Hi {_first_name(name)}, {company_name}'s company portal is verified, and you're its admin."
    how = ("Share the join code with your team. Anyone who joins with it becomes a member, and as an admin "
           "you can see their trips and expenses.")
    keep = "Treat the code like a password: anyone with it can join. You can replace it at any time."
    facts = [("Company", company_name), ("Join code", join_code)]
    text_lines = [intro, "", *[f"{k}: {v}" for k, v in facts], "", how, keep]
    blocks = _paragraph(intro) + _rows(facts) + _paragraph(how) + _paragraph(keep, muted=True)
    if app_url:
        text_lines += ["", f"Open your company dashboard: {app_url}/company"]
        blocks += _button("Open your company dashboard", f"{app_url}/company")
    return subject, "\n".join(text_lines), _page(f"{company_name} is verified", blocks,
                                                 footer="Company portal emails are always sent.")


def portal_rejected(name, company_name, note):
    subject = f"Your {BRAND} company portal request"
    intro = f"Hi {_first_name(name)}, Flyby couldn't verify the company portal you asked for, {company_name}."
    reason = f"Reason: {note}" if note else ""
    again = "You can send a new request from Settings with the details corrected."
    text = "\n".join([intro, "", reason, "", again]).replace("\n\n\n", "\n\n")
    html = _page("We couldn't verify your company", _paragraph(intro) + (_paragraph(reason) if reason else "")
                 + _paragraph(again, muted=True), footer="Company portal emails are always sent.")
    return subject, text, html


def member_joined(admin_name, company_name, member_name, member_email, app_url=None):
    subject = f"{member_name} joined {company_name} on {BRAND}"
    intro = f"Hi {_first_name(admin_name)}, {member_name} ({member_email}) joined {company_name} with your join code."
    note = ("If you don't know them, remove them from your company dashboard and replace the join code "
            "so the old one stops working.")
    text_lines = [intro, "", note] + ([f"", f"Company dashboard: {app_url}/company"] if app_url else [])
    blocks = _paragraph(intro) + _paragraph(note, muted=True) + (
        _button("Open company dashboard", f"{app_url}/company") if app_url else "")
    return subject, "\n".join(text_lines), _page("Someone joined your company", blocks,
                                                 footer="Sent to every admin of the company.")


# ---------------------------------------------------------------------------
# Expense approval
# ---------------------------------------------------------------------------

def _expense_rows(expense, note=None, note_label="Note"):
    """The facts about an expense a manager or traveler needs to recognise it."""
    category = (expense.get("category") or "").strip()
    return [
        ("Expense", expense.get("merchant") or expense.get("description")),
        ("Amount", _money(expense.get("amount"), expense.get("currency") or "USD")),
        ("Date", _moment(str(expense.get("date") or ""))),
        ("Trip", expense.get("tripName")),
        ("Category", category[:1].upper() + category[1:] if category else ""),
        (note_label, (note or "").strip()),
    ]


def expense_submitted(approver_name, member_name, company_name, expense, note=None, app_url=None):
    subject = f"{member_name} sent you an expense to approve"
    intro = f"Hi {_first_name(approver_name)}, {member_name} sent you an expense to review for {company_name}."
    rows = _expense_rows(expense, note, f"Note from {_first_name(member_name)}")
    text_lines = [intro, ""] + [f"{label}: {value}" for label, value in rows if value] + (
        ["", f"Review it: {app_url}/company"] if app_url else [])
    blocks = _paragraph(intro) + _rows(rows) + (
        _button("Review in Flyby", f"{app_url}/company") if app_url else "")
    return subject, "\n".join(text_lines), _page("An expense is waiting for you", blocks,
                                                 footer=f"Sent because you're an admin of {company_name} on {BRAND}.")


def expense_report_submitted(approver_name, member_name, company_name, report, expenses, note=None,
                             app_url=None):
    """One email for a whole report: the totals, then the line items (the first 25)."""
    title = (report or {}).get("title") or "Expense report"
    count = len(expenses or [])
    subject = f"{member_name} sent you an expense report to approve"
    intro = (f"Hi {_first_name(approver_name)}, {member_name} sent you an expense report to review for "
             f"{company_name}: {count} expense{'s' if count != 1 else ''}.")
    rows = [
        ("Report", title),
        ("Total", _money((report or {}).get("total"))),
        ("Expenses", str(count)),
        (f"Note from {_first_name(member_name)}", (note or "").strip()),
    ]
    shown = list(expenses or [])[:25]

    def line(expense):
        merchant = expense.get("merchant") or expense.get("description") or "Expense"
        return (_moment(str(expense.get("date") or "")) or "", merchant,
                _money(expense.get("amount"), expense.get("currency") or "USD"))

    items = "".join(
        f'<tr><td style="padding:7px 0;border-bottom:1px solid {LINE};color:{MUTED};font-size:13px;'
        f'width:34%;">{escape(when)}</td>'
        f'<td style="padding:7px 0;border-bottom:1px solid {LINE};color:{INK};font-size:13px;">{escape(merchant)}</td>'
        f'<td style="padding:7px 0;border-bottom:1px solid {LINE};color:{INK};font-size:13px;font-weight:600;'
        f'text-align:right;white-space:nowrap;">{escape(amount)}</td></tr>'
        for when, merchant, amount in (line(e) for e in shown))
    more = count - len(shown)
    items_html = (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
                  f'style="margin:6px 0;border-top:1px solid {LINE};">{items}</table>') if items else ""
    if more > 0:
        items_html += _paragraph(f"And {more} more in Flyby.", muted=True)

    text_lines = [intro, ""] + [f"{label}: {value}" for label, value in rows if value] + [""] + [
        f"  {when} — {merchant} — {amount}" for when, merchant, amount in (line(e) for e in shown)
    ] + ([f"  …and {more} more"] if more > 0 else []) + (["", f"Review it: {app_url}/company"] if app_url else [])
    blocks = _paragraph(intro) + _rows(rows) + items_html + (
        _button("Review in Flyby", f"{app_url}/company") if app_url else "")
    return subject, "\n".join(text_lines), _page("An expense report is waiting for you", blocks,
                                                 footer=f"Sent because you're an admin of {company_name} on {BRAND}.")


def expense_decided(member_name, expense, decision, reviewer_name, note=None, app_url=None):
    merchant = expense.get("merchant") or expense.get("description") or "your"
    amount = _money(expense.get("amount"), expense.get("currency") or "USD")
    if decision == "approved":
        subject = f"{reviewer_name} approved your {merchant} expense"
        heading = "Expense approved"
        intro = f"Hi {_first_name(member_name)}, {reviewer_name} approved your {merchant} expense ({amount})."
    else:
        subject = f"{reviewer_name} sent back your {merchant} expense"
        heading = "Expense sent back"
        intro = (f"Hi {_first_name(member_name)}, {reviewer_name} sent back your {merchant} expense ({amount}). "
                 "You can change it and send it again from Expenses.")
    rows = _expense_rows(expense, note, f"Note from {_first_name(reviewer_name)}")
    text_lines = [intro, ""] + [f"{label}: {value}" for label, value in rows if value] + (
        ["", f"Your expenses: {app_url}/expenses"] if app_url else [])
    blocks = _paragraph(intro) + _rows(rows) + (
        _button("Open expenses", f"{app_url}/expenses") if app_url else "")
    return subject, "\n".join(text_lines), _page(heading, blocks)


# ---------------------------------------------------------------------------
# Flight changes and the weekly summary
# ---------------------------------------------------------------------------

def _segment_line(segment):
    """One flight of an airline's new schedule: "UA 1234 SFO → EWR · Tue, Dec 8 · 7:40 AM"."""
    carrier = (segment.get("marketing_carrier") or {}).get("iata_code") or ""
    number = segment.get("marketing_carrier_flight_number") or ""
    origin = (segment.get("origin") or {}).get("iata_code") or ""
    destination = (segment.get("destination") or {}).get("iata_code") or ""
    flight = f"{carrier} {number}".strip()
    route = f"{origin} → {destination}" if origin and destination else ""
    return " · ".join(part for part in (flight, route, _moment(segment.get("departing_at"))) if part)


def flight_changed(name, trip, change, app_url=None, claims=None):
    """The airline changed (or cancelled) a flight Flyby booked. ``claims``: what the change entitles them to."""
    flight = trip.get("flight") or {}
    destination = trip.get("destination") or "your trip"
    reference = flight.get("bookingReference") or ""
    added = [seg for piece in change.get("added") or [] for seg in (piece.get("segments") or [])]
    removed = [seg for piece in change.get("removed") or [] for seg in (piece.get("segments") or [])]
    cancelled = bool(removed) and not added
    subject = (f"Flight {'cancelled' if cancelled else 'changed'} by the airline: {destination}"
               + (f" · {reference}" if reference else ""))
    intro = (f"Hi {_first_name(name)}, {flight.get('airline') or 'the airline'} "
             f"{'cancelled' if cancelled else 'changed'} your flight for the trip to {destination}.")
    text_lines = [intro, ""]
    blocks = _paragraph(intro)
    if removed:
        text_lines += ["Was:", *[f"  {_segment_line(s)}" for s in removed], ""]
        blocks += _rows([("Was", _segment_line(s)) for s in removed])
    if added:
        text_lines += ["Now:", *[f"  {_segment_line(s)}" for s in added], ""]
        blocks += _rows([("Now", _segment_line(s)) for s in added])
    advice = (f"If the new times don't work, contact the airline with confirmation {reference} "
              f"about another flight or a refund." if reference else
              "If the new times don't work, contact the airline about another flight or a refund.")
    owed_lines = [c.get("summary") for c in claims or [] if c.get("summary")]
    if owed_lines:
        owed_text = ("Flyby checked what the airline owes you for this: " + " ".join(owed_lines)
                     + " Your claim is ready on the Claims page.")
        text_lines += [owed_text, ""]
        blocks += _paragraph(owed_text)
    text_lines.append(advice)
    blocks += _paragraph(advice, muted=True)
    if app_url and owed_lines:
        text_lines += ["", f"See your claim: {app_url}/claims"]
        blocks += _button("See your claim", f"{app_url}/claims")
    elif app_url:
        text_lines += ["", f"View your trips: {app_url}/trips"]
        blocks += _button("View your trips", f"{app_url}/trips")
    return subject, "\n".join(text_lines), _page(
        "Flight cancelled" if cancelled else "Your flight changed", blocks,
        footer="Flight change alerts can be turned off in Settings → Travel Preferences → Notifications.")


def claim_found(name, claim, trip, app_url=None):
    """Flyby found money an airline owes the traveler (a late landing, a cancellation)."""
    airline = claim.get("airline") or "The airline"
    number = claim.get("flightNumber") or "your flight"
    when = _moment(claim.get("flightDate")) if claim.get("flightDate") else ""
    owed = claim.get("owed") or []
    entitlements = (claim.get("result") or {}).get("entitlements") or []

    def amount(item):
        value, currency = item.get("amount"), (item.get("currency") or "").upper()
        sign = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$"}.get(currency)
        text = f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"
        return f"{sign}{text}" if sign else f"{text} {currency}"

    total = " and ".join(amount(o) for o in owed if o.get("amount"))
    flight = " ".join(part for part in (number, when) if part)
    subject = (f"{airline} owes you {total}: {flight}" if total
               else f"You can get a full refund: {flight}")
    intro = f"Hi {_first_name(name)}, " + ((claim.get("result") or {}).get("summary") or "the airline owes you money.")
    facts = claim.get("facts") or {}
    what = {"delay": "landed late", "cancellation": "was cancelled", "schedule_change": "was changed by the airline"}
    happened = (f"{number} from {facts.get('origin')} to {facts.get('destination')}"
                f"{f' on {when}' if when else ''} {what.get(claim.get('kind'), 'was disrupted')}"
                + (f", {_minutes(facts.get('arrivalDelayMinutes'))} after its scheduled time."
                   if claim.get("kind") == "delay" and facts.get("arrivalDelayMinutes") else "."))
    rows = [(e.get("lawName") or e.get("law"), e.get("title")) for e in entitlements]
    next_step = ("Flyby wrote the claim with the rules it relies on. Open it, then send it on the airline's form "
                 "in a couple of minutes; Flyby keeps track until the airline pays.")
    text_lines = [intro, "", happened, "", *[f"  {label}: {title}" for label, title in rows], "", next_step]
    blocks = _paragraph(intro) + _paragraph(happened, muted=True) + _rows(rows) + _paragraph(next_step)
    if app_url:
        link = f"{app_url}/claims" + (f"?id={claim['id']}" if claim.get("id") else "")
        text_lines += ["", f"See your claim: {link}"]
        blocks += _button("See your claim", link)
    return subject, "\n".join(text_lines), _page(
        "Money the airline owes you", blocks,
        footer="Flight alerts can be turned off in Settings → Travel Preferences → Notifications.")


def _minutes(value):
    try:
        minutes = int(round(float(value)))
    except (TypeError, ValueError):
        return ""
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if hours and rest else (f"{hours} h" if hours else f"{rest} min")


def weekly_summary(name, summary, app_url=None):
    """The week ahead: upcoming trips, anything left to finish, and expenses."""
    trips = summary.get("trips") or []
    unfinished = summary.get("unfinished") or []
    expenses = summary.get("expenses") or {}
    subject = (f"Your week in {BRAND}: {len(trips)} upcoming trip{'s' if len(trips) != 1 else ''}"
               if trips else f"Your week in {BRAND}")
    intro = f"Hi {_first_name(name)}, here's your travel for the next two weeks and your expenses from the last one."
    text_lines = [intro, ""]
    blocks = _paragraph(intro)
    if trips:
        rows = [(trip["dates"], trip["line"]) for trip in trips]
        text_lines += ["Upcoming trips:", *[f"  {d}: {l}" for d, l in rows], ""]
        blocks += _rows(rows)
    else:
        text_lines += ["No trips in the next two weeks.", ""]
        blocks += _paragraph("No trips in the next two weeks.", muted=True)
    if unfinished:
        text_lines += ["Still to do:", *[f"  {line}" for line in unfinished], ""]
        blocks += _paragraph("Still to do:") + _rows([("", line) for line in unfinished]).replace(
            "width:38%;", "width:0;")
    if expenses.get("count"):
        facts = [("Expenses added", f"{expenses['count']} · {_money(expenses.get('total'), 'USD')}"),
                 ("Not yet submitted", str(expenses.get("draft") or 0))]
        text_lines += [f"{k}: {v}" for k, v in facts]
        blocks += _rows(facts)
    if app_url:
        text_lines += ["", f"Open {BRAND}: {app_url}/trips"]
        blocks += _button("Open your trips", f"{app_url}/trips")
    return subject, "\n".join(text_lines), _page(
        "Your week ahead", blocks,
        footer="The weekly summary can be turned off in Settings → Travel Preferences → Notifications.")
