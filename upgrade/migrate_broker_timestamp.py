#!/usr/bin/env python
"""
Sandbox DAY orders: add ``sandbox_orders.broker_timestamp``, the placement instant on the broker's
clock (the replay clock under stock_simulator). Existing rows stay NULL and are read from
``order_timestamp``.

The SQL lives in ``database.sandbox_db`` and is also run at startup; this script calls the same
function, so there is one migration.

Usage:
    cd upgrade
    uv run migrate_broker_timestamp.py
"""

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)  # the default database path and .env are relative to it

import _pragmas  # noqa: F401,E402

from database.sandbox_db import migrate_add_broker_timestamp  # noqa: E402

if __name__ == "__main__":
    sys.exit(0 if migrate_add_broker_timestamp() else 1)
