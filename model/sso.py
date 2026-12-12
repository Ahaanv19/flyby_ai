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

Employee portal logins (2026-12): an employee claims a portal login from the
link the Employees page emails them (``/sso/claim``), before they have any
Google account or Flyby website account. So ``_user_id`` and
``_google_email`` may be empty: the login opens only their company profile
(``/me``) until an admin links their @flybyai.net Google account on the
Employees page. The employee row points at its login
(``interns._portal_account_id``).
"""

from __init__ import app, db
from model.base import new_uuid, utcnow


class SsoAccount(db.Model):
    __tablename__ = 'sso_accounts'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    # The Flyby website account this login belongs to (one each way). Empty
    # for an employee's portal login, which has no website account.
    _user_id = db.Column(db.String(36), db.ForeignKey('users._uuid'), unique=True, nullable=True, index=True)
    # Lower-cased; the NameID Google receives is this exact address. Empty
    # until an admin links the employee's @flybyai.net Google account.
    _google_email = db.Column(db.String(255), unique=True, nullable=True)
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
        email = (email or "").strip().lower()
        return SsoAccount.query.filter_by(_google_email=email).first() if email else None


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
        if _sso_columns_required(inspect(db.engine)):   # a fresh look: columns may have just been added
            _allow_employee_logins()


def _sso_columns_required(inspector):
    """True while _user_id or _google_email is still NOT NULL (databases made before employee logins)."""
    columns = {column["name"]: column for column in inspector.get_columns("sso_accounts")}
    return any(not columns[name].get("nullable", True) for name in ("_user_id", "_google_email") if name in columns)


def _allow_employee_logins():
    """
    Let _user_id and _google_email be empty, once, keeping every row exactly as
    it is. SQLite can't drop NOT NULL in place, so the table is rebuilt the way
    SQLite documents (https://sqlite.org/lang_altertable.html#otheralter): in a
    single transaction, create the new table, copy every row, check each copied
    row matches the original column for column, and only then drop the old
    one. Any difference rolls the whole thing back and leaves the table as it
    was. MySQL just changes the two columns.
    """
    from sqlalchemy import inspect
    from sqlalchemy.schema import CreateIndex, CreateTable

    engine = db.engine
    if engine.dialect.name == "mysql":
        with engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE sso_accounts MODIFY _user_id VARCHAR(36) NULL")
            connection.exec_driver_sql("ALTER TABLE sso_accounts MODIFY _google_email VARCHAR(255) NULL")
        print("sso_accounts: _user_id and _google_email may now be empty")
        return
    if engine.dialect.name != "sqlite":
        print(f"sso_accounts: leaving NOT NULL in place on {engine.dialect.name}")
        return

    table = SsoAccount.__table__
    new_columns = [column.name for column in table.columns]
    old_columns = [column["name"] for column in inspect(engine).get_columns("sso_accounts")]
    missing = [name for name in old_columns if name not in new_columns]
    if missing:
        raise RuntimeError(f"sso_accounts has columns the model doesn't know ({missing}); not rebuilding it")
    shared = [name for name in new_columns if name in old_columns]
    columns_sql = ", ".join(f'"{name}"' for name in shared)
    create_table = str(CreateTable(table).compile(dialect=engine.dialect)).strip()
    create_indexes = [str(CreateIndex(index).compile(dialect=engine.dialect)).strip() for index in table.indexes]

    raw = engine.raw_connection()
    connection = raw.driver_connection
    previous_isolation = connection.isolation_level
    try:
        connection.isolation_level = None          # this function runs the transaction itself
        cursor = connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            before = cursor.execute(f'SELECT {columns_sql} FROM sso_accounts ORDER BY id').fetchall()
            old_indexes = [row[0] for row in cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='sso_accounts' "
                "AND sql IS NOT NULL").fetchall()]
            cursor.execute("ALTER TABLE sso_accounts RENAME TO sso_accounts_before_employee_logins")
            for name in old_indexes:               # their names are needed for the new table's indexes
                cursor.execute(f'DROP INDEX "{name}"')
            cursor.execute(create_table)
            for statement in create_indexes:
                cursor.execute(statement)
            cursor.execute(f'INSERT INTO sso_accounts ({columns_sql}) SELECT {columns_sql} '
                           'FROM sso_accounts_before_employee_logins')
            after = cursor.execute(f'SELECT {columns_sql} FROM sso_accounts ORDER BY id').fetchall()
            if after != before or len(after) != len(before):
                raise RuntimeError("copied rows don't match the originals")
            cursor.execute("DROP TABLE sso_accounts_before_employee_logins")
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
    finally:
        connection.isolation_level = previous_isolation   # the pooled connection goes back as it was
        raw.close()
    print(f"sso_accounts: _user_id and _google_email may now be empty ({len(before)} logins kept unchanged)")
