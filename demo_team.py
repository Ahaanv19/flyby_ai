"""
Flyby AI — five demo teammates for showing the Team page.

Adds two people at the office and three traveling right now (flight, hotel,
flight status, expenses so far, one of them over the travel policy and over
budget) to the one active company portal, each with an illustrated avatar, so
the Team page has something to show a prospect.
They're ordinary rows, so the page shows them the way it shows real people.

    python demo_team.py add       add them, or move their trips to around today
    python demo_team.py list      show them
    python demo_team.py remove    delete them and everything they own

In production (Docker):
    docker exec -it flyby-backend python /demo_team.py add

Safe by design:
* Only the single active company is touched. With more than one, pass
  --company "<name>".
* Their addresses are on example.com, where nothing can be delivered, so no
  email ever goes to anyone. Their passwords are random and never shown, so
  nobody can sign in as them.
* `remove` deletes exactly these five accounts (found by their addresses) and
  what they own. It touches nothing else.
* Trips are dated around the day `add` runs. Run `add` again before a demo
  if the trips have ended; it rebuilds the trips and expenses with new dates.
"""

import os
import secrets
import shutil
import sys
from datetime import date, datetime, timedelta

os.environ.setdefault("FLYBY_DISABLE_JOBS", "1")

from main import app  # noqa: E402  (starts the app: tables, columns, config)
from __init__ import db  # noqa: E402
from model.company import Company, TravelPolicy  # noqa: E402
from model.expense import Expense  # noqa: E402
from model.trip import Trip  # noqa: E402
from model.user import Profile, User  # noqa: E402

DOMAIN = "example.com"

# (email, name, job title, trip or None)
PEOPLE = [
    ("priya.shah.demo@example.com", "Priya Shah", "Sales Director", {
        "destination": "Chicago, IL", "purpose": "Quarterly business review with Northwind Health",
        "start": -1, "days": 5, "status": "On time",
        "flight": {"airline": "United Airlines", "flightNumber": "UA 1542", "returnFlightNumber": "UA 2381",
                   "from": "SFO", "to": "ORD", "out": ("07:05", "13:22"), "back": ("17:40", "20:15"),
                   "price": 486.0},
        "hotel": {"name": "Hyatt Regency Chicago", "location": "151 E Wacker Dr, Chicago, IL", "nightly": 229.0},
        "extras": [("meals", "Girl & the Goat", 84.60), ("transportation", "Uber", 41.25)],
    }),
    ("marcus.reed.demo@example.com", "Marcus Reed", "Account Executive", {
        "destination": "New York, NY", "purpose": "Contract signing with Hudson Diagnostics",
        "start": -2, "days": 7, "status": "Delayed 40 min",
        "flight": {"airline": "JetBlue", "flightNumber": "B6 916", "returnFlightNumber": "B6 1115",
                   "from": "SFO", "to": "JFK", "out": ("06:30", "15:02"), "back": ("19:10", "22:41"),
                   "price": 612.0},
        "hotel": {"name": "The Langham, New York, Fifth Avenue", "location": "400 5th Ave, New York, NY",
                  "nightly": None},  # set above the company's nightly limit
        "budget": 2000.0,  # set for this trip, and he's already past it
        "extras": [("meals", "Carbone", 212.40), ("transportation", "Yellow Cab", 68.90),
                   ("meals", "Joe's Pizza", 18.50)],
    }),
    ("elena.torres.demo@example.com", "Elena Torres", "Solutions Engineer", {
        "destination": "Boston, MA", "purpose": "On-site scanner integration at Beacon Pathology Lab",
        "start": 0, "days": 4, "status": "On time",
        "flight": {"airline": "Alaska Airlines", "flightNumber": "AS 8", "returnFlightNumber": "AS 9",
                   "from": "SFO", "to": "BOS", "out": ("08:15", "16:49"), "back": ("18:05", "21:47"),
                   "price": 438.0},
        "hotel": {"name": "Omni Parker House", "location": "60 School St, Boston, MA", "nightly": 249.0},
        "extras": [("transportation", "Lyft", 36.80)],
    }),
    ("jordan.kim.demo@example.com", "Jordan Kim", "Product Manager", None),
    ("aisha.bello.demo@example.com", "Aisha Bello", "Finance Controller", None),
]
EMAILS = [person[0] for person in PEOPLE]
# Illustrated avatars drawn for these five (no real person's photo), in demo_assets/avatars.
AVATARS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_assets", "avatars")


def _avatar_folder(user_uuid):
    return os.path.join(app.config["STORAGE_FOLDER"], "avatars", user_uuid)


def _set_avatar(user, profile, email):
    """Put their picture where an uploaded avatar goes, and point the profile at it."""
    source = os.path.join(AVATARS, email.split(".demo@")[0].replace(".", "-") + ".png")
    if not os.path.isfile(source):
        return
    folder = _avatar_folder(user.uuid)
    os.makedirs(folder, exist_ok=True)
    shutil.copyfile(source, os.path.join(folder, "avatar.png"))
    base = (app.config.get("PUBLIC_BACKEND_URL") or "").rstrip("/")
    profile._avatar_url = f"{base}/storage/v1/object/public/avatars/{user.uuid}/avatar.png?v=demo"


def _company(argv):
    name = None
    if "--company" in argv:
        index = argv.index("--company")
        name = argv[index + 1] if index + 1 < len(argv) else None
    query = Company.query.filter_by(_status="active")
    if name:
        query = query.filter(db.func.lower(Company._name) == name.strip().lower())
    companies = query.all()
    if not companies:
        sys.exit("No active company portal found" + (f" named {name}." if name else "."))
    if len(companies) > 1:
        names = ", ".join(c._name for c in companies)
        sys.exit(f"More than one active company ({names}). Pick one: --company \"<name>\"")
    return companies[0]


def _limits(company):
    """The company's nightly hotel and fare limits, without creating a policy (defaults as the planner's)."""
    policy = TravelPolicy.query.filter_by(_company_id=company.id).first()
    nightly = policy._max_nightly_hotel_rate if policy and policy._max_nightly_hotel_rate else 350.0
    fare = policy._max_flight_price if policy and policy._max_flight_price else 1200.0
    return nightly, fare


def _at(day, clock):
    hour, minute = clock.split(":")
    return f"{day.isoformat()}T{hour}:{minute}:00"


def _clear(user_uuid):
    Expense.query.filter_by(_user_id=user_uuid).delete()
    Trip.query.filter_by(_user_id=user_uuid).delete()
    db.session.commit()


def _trip(user, company, spec, limits, today):
    start = today + timedelta(days=spec["start"])
    end = start + timedelta(days=spec["days"])
    nights = (end - start).days
    f, h = spec["flight"], spec["hotel"]
    nightly_limit, fare_limit = limits
    fare = f["price"] if f["price"] <= fare_limit else round(fare_limit * 0.8)
    # In policy: well under the limit. Marcus: over it, whatever the limit is.
    nightly = h["nightly"] if h["nightly"] is not None else max(389.0, round(nightly_limit + 90))
    if h["nightly"] is not None and nightly > nightly_limit:
        nightly = round(nightly_limit * 0.8)
    client_id = f"trip_demo_{secrets.token_hex(6)}"
    flight = {
        "airline": f["airline"], "flightNumber": f["flightNumber"],
        "departureAirport": f["from"], "arrivalAirport": f["to"],
        "departTime": _at(start, f["out"][0]), "arrivalTime": _at(start, f["out"][1]),
        "returnFlightNumber": f["returnFlightNumber"],
        "returnDepartTime": _at(end, f["back"][0]), "returnArrivalTime": _at(end, f["back"][1]),
        "returnTime": _at(end, f["back"][0]),
        "tripType": "round_trip", "stops": 0, "cabinClass": "economy", "price": fare,
        "bookingReference": secrets.token_hex(3).upper(),
    }
    hotel = {
        "name": h["name"], "location": h["location"], "pricePerNight": nightly, "nights": nights,
        "totalPrice": round(nightly * nights, 2), "currency": "USD", "reserved": True,
        "bookingReference": f"H{secrets.token_hex(4).upper()}",
    }
    trip = Trip(id=client_id, _user_id=user.uuid, _company_id=company.id)
    trip.apply_client({
        "destination": spec["destination"], "purpose": spec["purpose"],
        "startDate": f"{start.isoformat()}T12:00:00.000Z", "endDate": f"{end.isoformat()}T12:00:00.000Z",
        "status": "confirmed", "flight": flight, "hotel": hotel,
        "estimatedCost": round(fare + nightly * nights, 2),
        "flightStatus": spec["status"], "demo": True,
        **({"budget": spec["budget"]} if spec.get("budget") else {}),
    })
    db.session.add(trip)

    # Spent so far: the flight, the hotel nights already stayed, and a few extras.
    stayed = max(1, min(nights, (today - start).days + 1))
    lines = [("flight", f["airline"], fare, start),
             ("hotel", h["name"], round(nightly * stayed, 2), min(today, end))]
    lines += [(category, merchant, amount, today) for category, merchant, amount in spec["extras"]]
    for index, (category, merchant, amount, day) in enumerate(lines):
        expense = Expense(id=f"exp_demo_{secrets.token_hex(6)}", _user_id=user.uuid, _company_id=company.id)
        expense.apply_client({
            "merchant": merchant, "description": merchant, "amount": amount, "currency": "USD",
            "category": category, "status": "pending", "date": day.isoformat(), "tripId": client_id,
            "tripName": spec["destination"], "location": spec["destination"], "paymentMethod": "Corporate card",
            "reimbursable": False, "demo": True,
        })
        db.session.add(expense)
    db.session.commit()
    return trip, nightly


def add(argv):
    company = _company(argv)
    limits = _limits(company)
    today = date.today()
    print(f"Company: {company._name}  (limits: hotel ${limits[0]:,.0f}/night, flight ${limits[1]:,.0f})")
    for email, name, title, spec in PEOPLE:
        user = User.query.filter_by(_uid=email).first()
        if user is None:
            user = User(name=name, uid=email, password=secrets.token_urlsafe(32), role="User")
            db.session.add(user)
            db.session.commit()
        profile = user.ensure_profile()
        profile._full_name = name
        profile._job_title = title
        profile._company_id = company.id
        profile._company_role = "member"
        profile._company_joined_at = profile._company_joined_at or datetime.utcnow()
        profile._notify_trip_updates = False
        profile._notify_weekly_summary = False
        profile._trips_seeded_at = profile._trips_seeded_at or datetime.utcnow()
        _set_avatar(user, profile, email)
        db.session.commit()
        _clear(user.uuid)
        if spec:
            trip, nightly = _trip(user, company, spec, limits, today)
            print(f"  {name:<14} traveling  {spec['destination']:<14} {trip._start_date} to {trip._end_date}  "
                  f"{spec['flight']['flightNumber']} / {spec['flight']['returnFlightNumber']}  "
                  f"{spec['hotel']['name']} ${nightly:,.0f}/night  ({spec['status']})")
        else:
            print(f"  {name:<14} at the office")
    print("Done. They show on the Team page for everyone in this company. Spend and policy show to company admins.")


def remove(_argv):
    users = User.query.filter(User._uid.in_(EMAILS)).all()
    if not users:
        print("No demo teammates to remove.")
        return
    from model.roles import UserRole
    for user in users:
        _clear(user.uuid)
        UserRole.query.filter_by(_user_id=user.uuid).delete()
        Profile.query.filter_by(_user_id=user.uuid).delete()
        db.session.commit()
        folder = _avatar_folder(user.uuid)
        if os.path.isdir(folder) and len(user.uuid) == 36:
            shutil.rmtree(folder)
        name = user.name
        user.delete()
        print(f"  removed {name}")
    print("Done.")


def show(_argv):
    users = User.query.filter(User._uid.in_(EMAILS)).all()
    if not users:
        print("No demo teammates.")
    for user in users:
        profile = Profile.query.filter_by(_user_id=user.uuid).first()
        company = Company.query.get(profile._company_id) if profile and profile._company_id else None
        trip = Trip.query.filter_by(_user_id=user.uuid).first()
        where = f"{trip._destination} {trip._start_date} to {trip._end_date}" if trip else "at the office"
        print(f"  {user.name:<14} {company._name if company else 'no company':<24} {where}")


def main(argv):
    commands = {"add": add, "remove": remove, "list": show}
    if not argv or argv[0] not in commands:
        sys.exit(__doc__)
    with app.app_context():
        commands[argv[0]](argv[1:])


if __name__ == "__main__":
    main(sys.argv[1:])
