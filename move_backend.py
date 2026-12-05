"""
Move day: point saved links at the backend's new address.

Uploaded profile photos, receipts and documents are saved with the full
address of the server that stored them, for example
https://hungerheros.opencodingsociety.com/storage/v1/object/public/avatars/...
Once the backend runs somewhere else, those links still point at the old
server. This rewrites them to PUBLIC_BACKEND_URL (the new address, from .env)
and tells Plaid to send new-charge notices for every linked card there too.

Run it on the NEW server, after copying instance/ over and setting
PUBLIC_BACKEND_URL in .env:

    docker exec -it flyby-backend python /move_backend.py https://hungerheros.opencodingsociety.com
        shows what would change; changes nothing

    docker exec -it flyby-backend python /move_backend.py https://hungerheros.opencodingsociety.com --apply
        saves a copy of the database, then makes the changes

Running --apply a second time is harmless: it finds nothing left to change.
Audit and security logs are left exactly as they were written.
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime

os.environ.setdefault("FLYBY_DISABLE_JOBS", "1")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main import app  # noqa: E402  (starts the app: tables, columns, config)
from __init__ import db  # noqa: E402

# History stays as it was written.
SKIP_TABLES = {"audit_logs", "security_alerts", "two_factor_audit_log"}


def _clean(url):
    return (url or "").strip().rstrip("/")


def _db_path():
    url = db.engine.url
    if url.get_backend_name() != "sqlite" or not url.database:
        sys.exit("This only handles the SQLite database.")
    return url.database


def find_links(conn, old):
    """Every text column that mentions the old address: [(table, column, rows)]."""
    found = []
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        if table in SKIP_TABLES or table.startswith("sqlite_"):
            continue
        for column in [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]:
            rows = conn.execute(
                f'SELECT COUNT(*) FROM "{table}" '
                f'WHERE typeof("{column}") = \'text\' AND instr("{column}", ?) > 0',
                (old,),
            ).fetchone()[0]
            if rows:
                found.append((table, column, rows))
    return found


def rewrite_links(path, conn, found, old, new):
    stem, ext = os.path.splitext(path)
    backup = f"{stem}-before-move-{datetime.now():%Y%m%d-%H%M%S}{ext or '.db'}"
    copy = sqlite3.connect(backup)
    conn.backup(copy)
    copy.close()
    print(f"Saved a copy of the database first: {backup}")
    with conn:
        for table, column, _ in found:
            conn.execute(
                f'UPDATE "{table}" SET "{column}" = replace("{column}", ?, ?) '
                f'WHERE typeof("{column}") = \'text\' AND instr("{column}", ?) > 0',
                (old, new, old),
            )
    left = sum(rows for _, _, rows in find_links(conn, old))
    print("Links updated." if not left else f"{left} row(s) still mention the old address.")


def update_plaid(new, apply):
    """Tell Plaid the new address for new-charge notices. Returns how many failed."""
    from api import plaid
    from model.plaid import PlaidItem

    items = PlaidItem.query.all()
    webhook = f"{new}/api/plaid/webhook"
    if not items:
        print("Plaid: no linked cards.")
        return 0
    if not plaid.is_configured():
        print(f"Plaid: {len(items)} linked card(s), but PLAID_CLIENT_ID / PLAID_SECRET aren't set "
              "here, so they weren't updated.")
        return 0
    if not apply:
        print(f"Plaid: {len(items)} linked card(s) would send new-charge notices to {webhook}")
        return 0

    failed = 0
    for item in items:
        _, error = plaid._post("/item/webhook/update", {"access_token": item._access_token, "webhook": webhook})
        name = item._institution or "Connected card"
        if error:
            failed += 1
            print(f"  {name}: not updated ({error}). It still syncs when the person opens the app.")
        else:
            print(f"  {name}: updated")
    print(f"Plaid: {len(items) - failed} of {len(items)} linked card(s) now notify {webhook}")
    return failed


def main(argv=None):
    parser = argparse.ArgumentParser(description="Point saved links at the backend's new address.")
    parser.add_argument("old", help="the old backend address, e.g. https://hungerheros.opencodingsociety.com")
    parser.add_argument("--apply", action="store_true", help="make the changes (without it, only shows them)")
    args = parser.parse_args(argv)
    old = _clean(args.old)
    if not old.startswith(("http://", "https://")):
        sys.exit(f"Give the old address with https://, for example https://hungerheros.opencodingsociety.com")

    with app.app_context():
        new = _clean(app.config.get("PUBLIC_BACKEND_URL"))
        if new == old:
            sys.exit("PUBLIC_BACKEND_URL is still the old address. Set it to the new one in .env, "
                     "run `docker-compose up -d`, then run this again.")
        if not new.startswith("https://"):
            sys.exit(f"PUBLIC_BACKEND_URL must be the new https address (it is {new or 'not set'}). "
                     "Set it in .env, run `docker-compose up -d`, then run this again.")

        path = _db_path()
        print(f"Database:    {path}\nOld address: {old}\nNew address: {new}\n")
        conn = sqlite3.connect(path)
        try:
            found = find_links(conn, old)
            if found:
                print("Saved links to the old address:")
                for table, column, rows in found:
                    print(f"  {table}.{column}: {rows} row(s)")
            else:
                print("No saved links to the old address.")
            if args.apply and found:
                rewrite_links(path, conn, found, old, new)
        finally:
            conn.close()

        print()
        failed = update_plaid(new, args.apply)
        if not args.apply:
            print("\nNothing was changed. Run again with --apply to make these changes.")
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
