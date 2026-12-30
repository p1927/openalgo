#!/usr/bin/env python3
"""
Migration: order idempotency keys

Adds the order_idempotency_keys table to the main database. It is new, so there is nothing to
backfill, and the app also creates it at startup.

This migration is idempotent - safe to run multiple times.

Usage:
    cd upgrade
    uv run migrate_order_idempotency.py           # Apply migration
    uv run migrate_order_idempotency.py --status  # Report without changing anything
"""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, PROJECT_ROOT)
# The app's SQLite pragmas, so a locked database is waited for as the app does.
import _pragmas  # noqa: F401,E402

PREFIX = "sqlite:///"


def database_url() -> str:
    """This instance's database, a relative sqlite path made absolute against the project root."""
    from dotenv import load_dotenv

    load_dotenv(os.path.join(PROJECT_ROOT, ".env"))
    url = os.getenv("DATABASE_URL", "sqlite:///db/openalgo.db")
    path = url[len(PREFIX) :] if url.startswith(PREFIX) else ""
    if path and path != ":memory:" and not os.path.isabs(path):
        url = PREFIX + os.path.join(PROJECT_ROOT, path)
    return url


def main() -> int:
    """Create the table. Returns 0 on success, 1 on failure."""
    parser = argparse.ArgumentParser(description="Add the order idempotency table")
    parser.add_argument("--status", action="store_true", help="Report without changing anything")
    args = parser.parse_args()

    url = database_url()
    if url.startswith(PREFIX) and not os.path.exists(url[len(PREFIX) :]):
        print("No database yet. The app creates this table on first start.")
        return 0

    # The database module builds its engine from DATABASE_URL at import.
    os.environ["DATABASE_URL"] = url
    from sqlalchemy import inspect
    from sqlalchemy.exc import SQLAlchemyError

    from database import idempotency_db

    try:
        table = idempotency_db.IdempotencyRecord.__tablename__
        present = inspect(idempotency_db.engine).has_table(table)
        if args.status:
            print(f"{table}: {'present' if present else 'missing'}")
        elif present:
            print(f"  [SKIP] {table} already exists")
        else:
            idempotency_db.init_db()
            print(f"  [OK] Created {table}")
        return 0
    except (SQLAlchemyError, OSError) as exc:
        print(f"  [FAIL] Could not create the table: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
