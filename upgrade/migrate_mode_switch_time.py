#!/usr/bin/env python3
"""
Migration: time of the last Analyze/Live switch

Adds the nullable settings.analyze_mode_changed_at column to the main database. NULL means no
switch has been recorded. The app also adds it at startup, so this script is not required.

This migration is idempotent - safe to run multiple times.

Usage:
    cd upgrade
    uv run migrate_mode_switch_time.py           # Apply migration
    uv run migrate_mode_switch_time.py --status  # Report without changing anything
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
    """Add the column. Returns 0 on success, 1 on failure."""
    parser = argparse.ArgumentParser(description="Add the mode switch time column")
    parser.add_argument("--status", action="store_true", help="Report without changing anything")
    args = parser.parse_args()

    url = database_url()
    if url.startswith(PREFIX) and not os.path.exists(url[len(PREFIX) :]):
        print("No database yet. The app creates this column on first start.")
        return 0

    # The database module builds its engine from DATABASE_URL at import.
    os.environ["DATABASE_URL"] = url
    from sqlalchemy import inspect
    from sqlalchemy.exc import SQLAlchemyError

    from database import settings_db

    try:
        inspector = inspect(settings_db.engine)
        if not inspector.has_table("settings"):
            print("  [SKIP] No settings table yet. The app creates it on first start.")
        elif args.status:
            names = {c["name"] for c in inspector.get_columns("settings")}
            state = "present" if "analyze_mode_changed_at" in names else "missing"
            print(f"analyze_mode_changed_at: {state}")
        elif settings_db.ensure_mode_switch_column():
            print("  [OK] Added settings.analyze_mode_changed_at")
        else:
            print("  [SKIP] settings.analyze_mode_changed_at already exists")
        return 0
    except (SQLAlchemyError, OSError) as exc:
        print(f"  [FAIL] Could not add the column: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
