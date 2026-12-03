"""
Flyby AI — sign-in portal accounts for @flybyai.net Google accounts.

Each row ties one Flyby account to the @flybyai.net Google account an admin
linked to it, plus the separate portal ID and password that Google's sign-in
sends that person to (see ``api/sso_portal.py``). The portal password is not
the Flyby website password, and it's stored only as a hash.

Linking from the console emails the person a one-time link to choose their own
portal ID and password; until they do, the row is ``_setup_pending`` with a
placeholder ID and an unusable password. ``sso_admin.py link`` and the
console's New password button still generate a password and show it once.
"""

from __init__ import app, db
from model.base import new_uuid, utcnow


class SsoAccount(db.Model):
    __tablename__ = 'sso_accounts'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    # The Flyby account this Google account belongs to (one each way).
    _user_id = db.Column(db.String(36), db.ForeignKey('users._uuid'), unique=True, nullable=False, index=True)
    # Lower-cased; the NameID Google receives is this exact address.
    _google_email = db.Column(db.String(255), unique=True, nullable=False)
    # What the person types on the portal ("FLY-7K3M-Q9TD"), never their email.
    _portal_id = db.Column(db.String(32), unique=True, nullable=False)
    _password_hash = db.Column(db.String(255), nullable=False)
    _password_set_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    # Wrong passwords in a row, and when the account opens again after too many.
    _failed_attempts = db.Column(db.Integer, default=0, nullable=False)
    _locked_until = db.Column(db.DateTime, nullable=True)
    _last_login_at = db.Column(db.DateTime, nullable=True)
    _created_by = db.Column(db.String(36), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    # Waiting for the person to choose their portal ID and password from the
    # emailed link, and when that email last went out.
    _setup_pending = db.Column(db.Boolean, default=False, nullable=False)
    _setup_sent_at = db.Column(db.DateTime, nullable=True)

    def read(self):
        """What the admin console shows. Never the hash."""
        return {
            "userId": self._user_id,
            "googleEmail": self._google_email,
            "portalId": self._portal_id,
            "passwordSetAt": self._password_set_at.isoformat() + "Z" if self._password_set_at else None,
            "lastLoginAt": self._last_login_at.isoformat() + "Z" if self._last_login_at else None,
            "locked": bool(self._locked_until and self._locked_until > utcnow()),
            "pending": bool(self._setup_pending),
            "setupSentAt": self._setup_sent_at.isoformat() + "Z" if self._setup_sent_at else None,
        }

    @staticmethod
    def for_user(user_uuid):
        return SsoAccount.query.filter_by(_user_id=user_uuid).first() if user_uuid else None

    @staticmethod
    def by_portal_id(portal_id):
        return SsoAccount.query.filter_by(_portal_id=(portal_id or "").strip().upper()).first()

    @staticmethod
    def by_google_email(email):
        return SsoAccount.query.filter_by(_google_email=(email or "").strip().lower()).first()


def initSso():
    """Create the table."""
    with app.app_context():
        db.create_all()


def ensureSsoColumns():
    """
    Add sso_accounts columns introduced after a database was first created.

    create_all() never alters an existing table (see
    ``model.preferences.ensurePreferenceColumns``). Adds what's missing and
    touches nothing else: safe on every startup, SQLite or MySQL.
    """
    from sqlalchemy import inspect, text

    added = {
        "_setup_pending": "BOOLEAN NOT NULL DEFAULT 0",
        "_setup_sent_at": "DATETIME",
    }
    with app.app_context():
        inspector = inspect(db.engine)
        if "sso_accounts" not in inspector.get_table_names():
            return  # create_all will build it with every column
        existing = {column["name"] for column in inspector.get_columns("sso_accounts")}
        for name, sql_type in added.items():
            if name not in existing:
                with db.engine.begin() as connection:
                    connection.execute(text(f"ALTER TABLE sso_accounts ADD COLUMN {name} {sql_type}"))
                print(f"Added column sso_accounts.{name}")
