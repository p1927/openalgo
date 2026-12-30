"""Expiry reference date for the stock_simulator broker.

Why this file exists
---------------------
``services.expiry_service.get_expiry_dates`` filters out expired
contracts by comparing each expiry against "today". For a real broker
that's just wall-clock today; for stock_simulator it must be the day the
simulator's own clock is on, or a replay of a past trading day loses
every expiry before the current calendar date. Keeping that
broker-specific date resolution here, rather than inline in
expiry_service.py, keeps the shared expiry-filtering logic broker-agnostic.

The simulator's clock is read from the stock_simulator service itself
(the one "live or replay?" call, ``GET /data/mode``, D248), never from ``NSE_REPLAY_DATE``: that value
is whatever replay date was last persisted in the sandbox DB, and it went
stale while the service replayed a different day (dev: anchor 2026-08-21
while the service replayed 2026-09-22, so the nearest "live" NIFTY expiry
came back as 25-AUG-26).

To remove stock_simulator support: delete this file and the
``expiry_reference_date`` call site in expiry_service.py (revert it
to ``datetime.now().date()``).
"""

import os
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from cachetools import TTLCache

from utils import real_threading

_IST = ZoneInfo("Asia/Kolkata")


def _broker_is_stock_simulator(api_key: str | None) -> bool:
    if os.getenv("STOCK_SIMULATOR_MODE", "").strip().lower() == "replay":
        return True
    from flask import has_request_context, session

    from database.auth_db import get_broker_name, get_first_available_api_key

    if has_request_context() and session.get("broker") == "stock_simulator":
        return True
    # No key and no browser session (the sandbox's own position/expiry sweeps): the
    # single-user install's logged-in broker decides.
    key = api_key or get_first_available_api_key()
    return bool(key) and get_broker_name(key) == "stock_simulator"


def simulator_now() -> datetime:
    """The IST instant the stock_simulator service's clock is on. Raises if the service cannot
    be asked: a stale guess here serves expired contracts as live, or settles live ones."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.integration import simulator_status
    from trade_integrations.stock_simulator.run_identity import simulator_now as _from_status

    return _from_status(simulator_status())


def expiry_reference_now(api_key: str | None = None) -> datetime:
    """IST-aware "now" for contract expiry: the wall clock for live brokers, the simulator's
    own instant for stock_simulator. The sandbox settled contracts that were live on the
    replayed day because it compared their expiry against the wall clock
    (Trade backlog 2026-09-23-entry-fills-expired-contract).

    ponytail: the broker lookup is memoised for 1 s; the simulator is a loopback HTTP call per ask
    (D248), to be memoised by run id and clock anchor only if a measurement shows it is slow.
    """
    return _reference(api_key)[0]


def _reference(api_key: str | None) -> tuple[datetime, bool]:
    """(now, whether it is the simulator's), one broker lookup per key per second.

    The simulator's instant is asked every time: a replay pauses, seeks and runs at other speeds,
    so an instant remembered and aged by the wall clock is one its clock is not at.
    """
    with _NOW_LOCK:
        cached = _NOW_CACHE.get(api_key)
    age = None if cached is None else time.monotonic() - cached[0]
    # A negative age is a stamp from another clock (a test's), never a fresh answer.
    if age is not None and 0 <= age < 1.0:
        replaying = cached[1]
    else:
        replaying = _broker_is_stock_simulator(api_key)
        with _NOW_LOCK:
            _NOW_CACHE[api_key] = (time.monotonic(), replaying)
    return (simulator_now() if replaying else datetime.now(_IST)), replaying


#: api key -> (when looked up, whether the broker is the simulator)
_NOW_CACHE: TTLCache = TTLCache(maxsize=64, ttl=1.0)
_NOW_LOCK = real_threading.Lock()


def replay_now(api_key: str | None = None) -> datetime | None:
    """The simulator's instant when stock_simulator is the broker, else None (a live broker: the
    caller's own wall clock). For the option pricing paths, which measure time to expiry."""
    now, replaying = _reference(api_key)
    return now if replaying else None


def expiry_reference_date(api_key: str | None) -> date:
    """Wall-clock today (IST) for live brokers; the simulator's own day for stock_simulator."""
    return expiry_reference_now(api_key).date()
