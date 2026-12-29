#!/usr/bin/env python
"""
Sandbox replay ownership: add ``replay_run_id`` to the sandbox order, position, GTT and holding tables.

The column records which pass made a row (sandbox/replay_pass.py). Existing rows stay NULL, which
means live market time: there is nothing to backfill them from, and NULL is never cancelled or sold.

The SQL lives in ``database.sandbox_db`` and is also run at startup; this script calls the same
function, so there is one migration.

Usage:
    cd upgrade
    uv run migrate_replay_run_id.py           # Apply migration
    uv run migrate_replay_run_id.py --status  # Check status without changing
"""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)  # the default database path and .env are relative to it

import _pragmas  # noqa: F401,E402

from database.sandbox_db import (  # noqa: E402
    migrate_add_replay_run_id,
    tables_missing_replay_run_id,
)


def main():
    parser = argparse.ArgumentParser(description="Add sandbox replay_run_id columns")
    parser.add_argument("--status", action="store_true", help="report without changing anything")
    args = parser.parse_args()

    if not args.status and not migrate_add_replay_run_id():
        return 1
    missing = tables_missing_replay_run_id()
    print(f"Migration needed: {', '.join(missing)}" if missing else "All changes applied.")
    return 1 if missing and not args.status else 0


if __name__ == "__main__":
    sys.exit(main())
