#!/usr/bin/env python
"""
Historify Unknown Volume Migration for OpenAlgo

market_data.volume was NOT NULL, so a candle whose volume the source did not
give was stored as 0 and read like a real zero. This drops the NOT NULL, first
removing the unused indexes that would block the change (#1779). Stored rows are
left as they are: an old 0 cannot be told from a real one.

OpenAlgo applies the same step each time it starts (database/historify_db.py,
drop_volume_not_null); this makes it checkable with --status.

Usage:
    cd upgrade
    uv run migrate_historify_volume.py           # Apply migration
    uv run migrate_historify_volume.py --status  # Check status

Migration: 014
Created: 2026-12-30
"""

import argparse
import os
import sys

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

from utils.logging import get_logger

logger = get_logger(__name__)

# Load environment
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(parent_dir, ".env"))

# Database path
HISTORIFY_DB_PATH = os.getenv("HISTORIFY_DATABASE_PATH", "db/historify.duckdb")


def _run(apply):
    """Open the database and drop the constraint, or report whether it is still there."""
    import duckdb

    from database.historify_db import drop_volume_not_null

    db_path = HISTORIFY_DB_PATH
    if not os.path.isabs(db_path):
        db_path = os.path.join(parent_dir, db_path)

    # Most installs have never opened Historify - nothing to migrate.
    if not os.path.exists(db_path):
        logger.info(f"No Historify database at {db_path} - nothing to migrate")
        return True

    try:
        conn = duckdb.connect(db_path)
    except duckdb.IOException as e:
        logger.error(
            "Historify database is locked by another process (most likely a "
            "running OpenAlgo server). Stop OpenAlgo first, then re-run this "
            f"migration. Details: {e}"
        )
        return False

    try:
        if not drop_volume_not_null(conn, apply=apply):
            logger.info("Historify volume already accepts unknown values - nothing to do")
            return True
        if not apply:
            logger.info("Historify market_data.volume is still NOT NULL and needs the migration")
            return False
        logger.info("Historify market_data.volume now accepts unknown values")
        return True
    except Exception:
        logger.exception("Historify volume migration failed")
        return False
    finally:
        conn.close()


def upgrade():
    """Let market_data.volume hold an unknown value."""
    return _run(apply=True)


def status():
    """Report whether the migration is needed, without changing anything."""
    return _run(apply=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migration: historify unknown volume (014)")
    parser.add_argument("--status", action="store_true", help="Check migration status")

    args = parser.parse_args()
    success = status() if args.status else upgrade()
    sys.exit(0 if success else 1)
