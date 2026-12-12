"""
Flyby AI — manage sign-in portal logins from the server's terminal.

The console's only way in is the Flyby Authentication Service, and portal
logins are normally created in the console (Accounts → Google sign-in), which
emails the person a link to choose their own portal ID and password. This is
how the first admin gets one, or how an admin gets back in after a lockout, so
it generates the password and prints it instead of emailing. It needs a shell
on the server, so it's only for people who run Flyby.

    python sso_admin.py list
    python sso_admin.py link <flyby-account-email> <name@flybyai.net>
    python sso_admin.py reset <flyby-account-email>
    python sso_admin.py unlink <flyby-account-email>

In production (Docker):
    docker exec -it flyby-backend python /sso_admin.py link you@company.com you@flybyai.net

Passwords are printed once and stored only as a hash.
"""

import os
import sys

os.environ.setdefault("FLYBY_DISABLE_JOBS", "1")

from main import app  # noqa: E402  (starts the app: tables, columns, config)
from model.sso import SsoAccount  # noqa: E402
from model.user import User  # noqa: E402
from model.security import AuditLog  # noqa: E402
from api.sso_portal import PortalError, link_account, reset_password, unlink_account  # noqa: E402


def _user(email):
    # Sign-in name first, then the account's email: some accounts (made with
    # Google or Microsoft sign-in) have a sign-in name that isn't their email.
    from __init__ import db
    handle = (email or "").strip().lower()
    user = User.by_email(handle) or User.query.filter(db.func.lower(User._email) == handle).first()
    if user is None:
        sys.exit(f"No Flyby account with the email {email}.")
    return user


def _print_login(user, account, password):
    print()
    print(f"  Flyby account   {user.email}{'  (admin)' if user.is_admin() else ''}")
    print(f"  Google account  {account._google_email}")
    print(f"  Portal ID       {account._portal_id}")
    print(f"  Password        {password}")
    print()
    print("  Shown only now. Give it to them privately.")
    if not user.is_admin():
        print("  This account isn't a Flyby admin: it can sign in to Google, but not to the console.")
    print()


def main(argv):
    if not argv or argv[0] not in ("list", "link", "reset", "unlink"):
        sys.exit(__doc__)
    command = argv[0]
    with app.app_context():
        if command == "list":
            rows = SsoAccount.query.order_by(SsoAccount._created_at).all()
            if not rows:
                print("No portal logins yet.")
            for row in rows:
                user = User.by_uuid(row._user_id)
                info = row.read()
                # An employee's own login has no website account and may have no Google account yet.
                owner = user.email if user else ("employee" if not row._user_id else "?")
                print(f"{row._portal_id:<14}  {row._google_email or '(no Google account)':<32} {owner:<32} "
                      f"{'admin' if user and user.is_admin() else 'user ':<5}  "
                      + (f"setup emailed {(info['setupSentAt'] or '')[:10]}, not done yet" if info['pending'] else
                         f"last used {info['lastLoginAt'][:10] if info['lastLoginAt'] else 'never'}")
                      + f"{'  LOCKED' if info['locked'] else ''}")
            return
        if len(argv) < 2:
            sys.exit(__doc__)
        user = _user(argv[1])
        if command == "link":
            if len(argv) < 3:
                sys.exit("Usage: python sso_admin.py link <flyby-account-email> <name@flybyai.net>")
            try:
                account, password = link_account(user, argv[2])
            except PortalError as error:
                sys.exit(str(error))
            AuditLog.record(user.uuid, "sso_portal_linked", True, source="server_cli",
                            google_email=account._google_email)
            _print_login(user, account, password)
        elif command == "reset":
            account = SsoAccount.for_user(user.uuid)
            if account is None:
                sys.exit(f"{user.email} has no portal login. Use: python sso_admin.py link ...")
            password = reset_password(account)
            AuditLog.record(user.uuid, "sso_portal_password_reset", True, source="server_cli")
            _print_login(user, account, password)
        elif command == "unlink":
            account = SsoAccount.for_user(user.uuid)
            if account is None:
                sys.exit(f"{user.email} has no portal login.")
            email = account._google_email
            unlink_account(account)
            AuditLog.record(user.uuid, "sso_portal_unlinked", True, source="server_cli", google_email=email)
            print(f"Unlinked {email} from {user.email}.")


if __name__ == "__main__":
    main(sys.argv[1:])
