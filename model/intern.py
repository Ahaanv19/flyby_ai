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

New tables are made by ``db.create_all()``; columns added to ``interns`` after
it first shipped are added by ``ensureInternColumns()`` on startup.
"""

from __init__ import db
from model.base import iso, new_uuid, utcnow

DEFAULT_ROLE = "Intern"
MAX_WEEK = 30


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

    @property
    def role(self):
        return (self._role or "").strip() or DEFAULT_ROLE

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
            "processed": bool(self._letter_path and self._email_sent_at),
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


def ensureInternColumns():
    """Add ``interns`` columns introduced after the table first shipped.
    create_all() never alters an existing table; this adds what's missing and
    touches nothing else (safe on every startup)."""
    from flask import current_app
    from sqlalchemy import inspect, text

    added = {"_role": "VARCHAR(80)"}
    with current_app.app_context():
        inspector = inspect(db.engine)
        if "interns" not in inspector.get_table_names():
            return  # create_all will build it with every column
        existing = {column["name"] for column in inspector.get_columns("interns")}
        for name, sql_type in added.items():
            if name not in existing:
                with db.engine.begin() as connection:
                    connection.execute(text(f"ALTER TABLE interns ADD COLUMN {name} {sql_type}"))
                print(f"Added column interns.{name}")
