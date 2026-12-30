"""Refuse to start over an emptied trading database (Trade fork sidecar).

SQLite opens a zero-length file as a new database: a truncated ``sandbox.db`` would come back as fresh capital with no
positions, a truncated ``openalgo.db`` as an install with no settings and no queued orders.
"""

from __future__ import annotations

import os

_STORES = (("DATABASE_URL", "sqlite:///db/openalgo.db"), ("SANDBOX_DATABASE_URL", "sqlite:///db/sandbox.db"))


def refuse_empty_trading_stores() -> None:
    """Call before any engine connects. A missing file is a first run; a zero-length one raises ``RuntimeError``."""
    for variable, default in _STORES:
        url = os.getenv(variable, default)
        if not url.startswith("sqlite:///"):
            continue
        path = os.path.abspath(url.removeprefix("sqlite:///"))
        try:
            size = os.path.getsize(path)
        except FileNotFoundError:
            continue
        if size == 0:
            raise RuntimeError(
                f"{variable} is an empty file ({path}): it was truncated or a first start was killed. Restore it from "
                "a backup, or delete it to start with a new database"
            )
