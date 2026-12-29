#!/usr/bin/env python
"""
Sandbox average price precision: keep 6 decimals on position and holding average prices.

At 2 decimals BUY 75 @ 100.05 + 150 @ 100.10 was read back as 100.08 instead of 100.083333,
and a sell at 100.10 booked 4.50 instead of 3.75.

SQLite does not enforce a declared precision (the stored value already has it; only the
model's read was rounding), so only a server database has columns to alter. Rows already
rounded there cannot be recovered and are left as they are.

Usage:
    cd upgrade
    uv run migrate_sandbox_average_price.py           # Apply migration
    uv run migrate_sandbox_average_price.py --status  # Check status without changing
"""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)  # the default database path and .env are relative to it

import _pragmas  # noqa: F401,E402
from sqlalchemy import inspect, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from database.sandbox_db import engine  # noqa: E402

TABLES = ("sandbox_positions", "sandbox_holdings")


def narrow_tables(bind: Engine) -> list[str]:
    """Tables whose average_price column rounds what is stored in it."""
    if bind.dialect.name == "sqlite":
        return []
    inspector = inspect(bind)
    return [
        table
        for table in TABLES
        if inspector.has_table(table)
        for column in inspector.get_columns(table)
        if column["name"] == "average_price" and (getattr(column["type"], "scale", 6) or 0) < 6
    ]


def migrate(bind: Engine) -> None:
    for table in narrow_tables(bind):
        with bind.begin() as conn:
            conn.execute(
                text(f"ALTER TABLE {table} ALTER COLUMN average_price TYPE DECIMAL(16, 6)")
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Widen sandbox average_price columns")
    parser.add_argument("--status", action="store_true", help="report without changing anything")
    args = parser.parse_args()

    if not args.status:
        migrate(engine)
    narrow = narrow_tables(engine)
    print(f"Migration needed: {', '.join(narrow)}" if narrow else "All changes applied.")
    return 1 if narrow and not args.status else 0


if __name__ == "__main__":
    sys.exit(main())
