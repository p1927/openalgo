#!/usr/bin/env python
"""
Sandbox holdings: add ``sandbox_holdings.split_adjusted_through``, the ex-date up to which a
holding's quantity and average count every split and bonus. Existing rows stay NULL: nothing past is
applied to them.

The SQL lives in ``database.sandbox_db`` and is also run at startup; this script calls the same
function, so there is one migration.

Usage:
    cd upgrade
    uv run migrate_split_adjusted_through.py [--status]
"""

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)  # the default database path and .env are relative to it

import _pragmas  # noqa: F401,E402
from sqlalchemy import inspect  # noqa: E402

from database.sandbox_db import engine, migrate_add_split_adjusted_through  # noqa: E402

if __name__ == "__main__":
    if "--status" in sys.argv:
        inspector = inspect(engine)
        missing = inspector.has_table("sandbox_holdings") and "split_adjusted_through" not in {
            c["name"] for c in inspector.get_columns("sandbox_holdings")
        }
        print("split_adjusted_through: " + ("to be added" if missing else "nothing to do"))
        sys.exit(0)
    sys.exit(0 if migrate_add_split_adjusted_through() else 1)
