"""
Flyby AI — employees, for the console's Employees page (``/employees``).

The tables keep their original ``intern*`` names (renaming live tables isn't
worth the risk; nobody sees them).

``interns``: a row per employee: name, email, role, their signed onboarding
letter (a PDF kept privately under ``instance/interns/<id>/``, never in git or
a public folder) and whether the welcome email went out. Someone can be added
before their letter comes back; uploading it later sends the welcome email and
marks them processed.

``intern_hours``: the hours an admin certified for each week (1–30), one row
per employee and week. Saving a week emails the employee a certification.

``intern_certificates``: every work-experience certification letter (PDF)
issued, with the total it certified, so each letter stays on record.

``timecards`` (model/timecard.py): the CalTime-style timecard an employee
fills in on their company profile (``/me/timecard``), day by day. Submitting
one sends it to an admin: approving certifies the week (an ``intern_hours`` row
and the certification email); declining emails the employee why.

Every employee has a Flyby ID (8 digits, like a UCPath ID). The Employees page
emails them a link to claim a portal login with it; the login they choose is
``_portal_account_id`` (an ``sso_accounts`` row). Admins are on the list too,
with role "Admin", pointing at the portal logins they already had.

New tables are made by ``db.create_all()``; columns added to ``interns`` after
it first shipped are added by ``ensureInternColumns()`` on startup.
"""

import secrets

from __init__ import db
from model.base import iso, new_uuid, utcnow

DEFAULT_ROLE = "Intern"
ADMIN_ROLE = "Admin"
MAX_WEEK = 520             # the highest week number a timecard can have (about ten years from a start date)
UNDATED_WEEKS = 30         # weeks offered on a timecard while there's no start date
FLYBY_ID_DIGITS = 8


def format_hours(centihours):
    """1250 → '12.5', 1200 → '12', 1225 → '12.25'."""
    value = f"{(centihours or 0) / 100:.2f}".rstrip("0").rstrip(".")
    return value or "0"


class Intern(db.Model):
    __tablename__ = 'interns'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _name = db.Column(db.String(120), nullable=False)
    _email = db.Column(db.String(255), nullable=False, index=True)
    _role = db.Column(db.String(80), nullable=True)               # shown on certification letters
    _letter_filename = db.Column(db.String(255), nullable=True)   # as uploaded, for downloads
    _letter_path = db.Column(db.String(255), nullable=True)       # relative to the instance folder
    _letter_size = db.Column(db.Integer, nullable=True)
    _uploaded_by = db.Column(db.String(36), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _email_sent_at = db.Column(db.DateTime, nullable=True)
    _emails_sent = db.Column(db.Integer, default=0, nullable=False)
    _email_error = db.Column(db.String(255), nullable=True)
    # Their Flyby ID: 8 digits, never reused, what they claim a portal login with.
    _flyby_id = db.Column(db.String(16), nullable=True, unique=True)
    # Their portal login (sso_accounts.id), once claimed (or, for admins, the one they had).
    _portal_account_id = db.Column(db.String(36), nullable=True, unique=True)
    # The claim link emailed to them: a fresh nonce each send, so older links stop working.
    _portal_invite_nonce = db.Column(db.String(64), nullable=True)
    _portal_invite_sent_at = db.Column(db.DateTime, nullable=True)
    _portal_invites_sent = db.Column(db.Integer, default=0, nullable=False)
    _portal_invite_error = db.Column(db.String(255), nullable=True)
    _portal_claimed_at = db.Column(db.DateTime, nullable=True)
    # When an admin linked their @flybyai.net Google account, and the email telling them.
    _google_linked_at = db.Column(db.DateTime, nullable=True)
    _google_notice_sent_at = db.Column(db.DateTime, nullable=True)
    _google_notice_error = db.Column(db.String(255), nullable=True)
    # Their first day: Week 1 of their timecard starts on it.
    _start_date = db.Column(db.Date, nullable=True)
    # Their profile photo (a square JPEG made on upload), under instance/interns/<id>/.
    _photo_path = db.Column(db.String(255), nullable=True)
    _photo_updated_at = db.Column(db.DateTime, nullable=True)

    @property
    def role(self):
        return (self._role or "").strip() or DEFAULT_ROLE

    @property
    def is_admin_row(self):
        """A Flyby admin on the list (role "Admin"): no letter, hours or portal link to send."""
        return self.role.lower() == ADMIN_ROLE.lower()

    @property
    def processed(self):
        return bool(self._letter_path and self._email_sent_at)

    def portal_account(self):
        from model.sso import SsoAccount
        return db.session.get(SsoAccount, self._portal_account_id) if self._portal_account_id else None

    @staticmethod
    def for_portal_account(account_id):
        return Intern.query.filter_by(_portal_account_id=account_id).first() if account_id else None

    @staticmethod
    def by_flyby_id(flyby_id):
        digits = "".join(ch for ch in str(flyby_id or "") if ch.isdigit())
        return Intern.query.filter_by(_flyby_id=digits).first() if digits else None

    def hours(self):
        return InternHours.query.filter_by(_intern_id=self.id).order_by(InternHours._week).all()

    def total_centihours(self):
        return sum(entry._centihours or 0 for entry in self.hours())

    def read(self):
        return {
            "id": self.id,
            "name": self._name,
            "email": self._email,
            "role": self.role,
            "hasLetter": bool(self._letter_path),
            "letterFilename": self._letter_filename,
            "letterSize": self._letter_size,
            # Processed = signed letter on file and the welcome email went out.
            "processed": self.processed,
            "flybyId": self._flyby_id,
            "isAdmin": self.is_admin_row,
            "portalInviteSentAt": iso(self._portal_invite_sent_at),
            "portalInvitesSent": self._portal_invites_sent or 0,
            "portalInviteError": self._portal_invite_error,
            "portalClaimedAt": iso(self._portal_claimed_at),
            "googleLinkedAt": iso(self._google_linked_at),
            "googleNoticeSentAt": iso(self._google_notice_sent_at),
            "googleNoticeError": self._google_notice_error,
            "startDate": self._start_date.isoformat() if self._start_date else None,
            "hasPhoto": bool(self._photo_path),
            "photoVersion": int(self._photo_updated_at.timestamp()) if self._photo_updated_at else 0,
            "createdAt": iso(self._created_at),
            "emailSentAt": iso(self._email_sent_at),
            "emailsSent": self._emails_sent or 0,
            "emailError": self._email_error,
        }


class InternHours(db.Model):
    """Hours certified for one employee in one week. Stored in hundredths of an
    hour (12.5 h → 1250) so totals add up exactly."""
    __tablename__ = 'intern_hours'
    __table_args__ = (db.UniqueConstraint('_intern_id', '_week', name='uq_intern_hours_week'),)

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _week = db.Column(db.Integer, nullable=False)
    _centihours = db.Column(db.Integer, nullable=False, default=0)
    _certified_by = db.Column(db.String(36), nullable=True)
    _certified_at = db.Column(db.DateTime, default=utcnow, nullable=False)   # last saved
    _email_sent_at = db.Column(db.DateTime, nullable=True)
    _email_error = db.Column(db.String(255), nullable=True)

    def read(self):
        return {
            "week": self._week,
            "hours": format_hours(self._centihours),
            "centihours": self._centihours,
            "certifiedAt": iso(self._certified_at),
            "emailSentAt": iso(self._email_sent_at),
            "emailError": self._email_error,
        }


class InternCertificate(db.Model):
    """A work-experience certification letter that was issued (and its PDF)."""
    __tablename__ = 'intern_certificates'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _number = db.Column(db.String(32), nullable=False, unique=True)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _role = db.Column(db.String(80), nullable=True)
    _total_centihours = db.Column(db.Integer, nullable=False, default=0)
    _weeks_logged = db.Column(db.Integer, nullable=False, default=0)
    _file_path = db.Column(db.String(255), nullable=True)        # relative to the instance folder
    _issued_by = db.Column(db.String(36), nullable=True)
    _issued_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _email_sent_at = db.Column(db.DateTime, nullable=True)
    _email_error = db.Column(db.String(255), nullable=True)

    def read(self):
        return {
            "id": self.id,
            "number": self._number,
            "totalHours": format_hours(self._total_centihours),
            "weeksLogged": self._weeks_logged,
            "issuedAt": iso(self._issued_at),
            "emailSentAt": iso(self._email_sent_at),
            "emailError": self._email_error,
        }


class InternDocument(db.Model):
    """A PDF kept in someone's Documents on their company profile, such as a copy
    of an offer email. Only that person (or an admin viewing as them) can open it."""
    __tablename__ = 'intern_documents'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _title = db.Column(db.String(120), nullable=False)
    _detail = db.Column(db.String(160), nullable=True)
    _filename = db.Column(db.String(120), nullable=False)
    _file_path = db.Column(db.String(255), nullable=False)       # relative to the instance folder
    _added_by = db.Column(db.String(36), nullable=True)
    _added_at = db.Column(db.DateTime, default=utcnow, nullable=False)


def new_flyby_id():
    """A random 8-digit Flyby ID no one has (never starts with 0)."""
    low = 10 ** (FLYBY_ID_DIGITS - 1)
    for _ in range(50):
        candidate = str(low + secrets.randbelow(9 * low))
        if not Intern.query.filter_by(_flyby_id=candidate).first():
            return candidate
    raise RuntimeError("Couldn't find an unused Flyby ID")


def assign_flyby_ids():
    """Give everyone on the list without a Flyby ID one. Changes nothing else on their row."""
    from sqlalchemy import update
    missing = Intern.query.filter(Intern._flyby_id.is_(None)).order_by(Intern._created_at).all()
    for intern in missing:
        # A targeted UPDATE of this one column, so no other field is rewritten.
        db.session.execute(update(Intern).where(Intern.id == intern.id, Intern._flyby_id.is_(None))
                           .values(_flyby_id=new_flyby_id()))
        db.session.commit()
    return len(missing)


def ensureInternColumns():
    """Add ``interns`` columns introduced after the table first shipped.
    create_all() never alters an existing table; this adds what's missing and
    touches nothing else (safe on every startup)."""
    from flask import current_app
    from sqlalchemy import inspect, text

    added = {
        "_role": "VARCHAR(80)",
        "_flyby_id": "VARCHAR(16)",
        "_portal_account_id": "VARCHAR(36)",
        "_portal_invite_nonce": "VARCHAR(64)",
        "_portal_invite_sent_at": "DATETIME",
        "_portal_invites_sent": "INTEGER NOT NULL DEFAULT 0",
        "_portal_invite_error": "VARCHAR(255)",
        "_portal_claimed_at": "DATETIME",
        "_google_linked_at": "DATETIME",
        "_google_notice_sent_at": "DATETIME",
        "_google_notice_error": "VARCHAR(255)",
        "_start_date": "DATE",
        "_photo_path": "VARCHAR(255)",
        "_photo_updated_at": "DATETIME",
    }
    # ALTER TABLE can't add a UNIQUE column in SQLite; a unique index does the same job
    # (several empty values are still allowed).
    unique = {"_flyby_id": "uq_interns_flyby_id", "_portal_account_id": "uq_interns_portal_account_id"}
    with current_app.app_context():
        inspector = inspect(db.engine)
        if "interns" not in inspector.get_table_names():
            return  # create_all will build it with every column
        existing = {column["name"] for column in inspector.get_columns("interns")}
        for name, sql_type in added.items():
            if name not in existing:
                with db.engine.begin() as connection:
                    connection.execute(text(f"ALTER TABLE interns ADD COLUMN {name} {sql_type}"))
                    if name in unique:
                        connection.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {unique[name]} "
                                                f"ON interns ({name})"))
                print(f"Added column interns.{name}")
        assigned = assign_flyby_ids()
        if assigned:
            print(f"Gave {assigned} employee(s) a Flyby ID")
