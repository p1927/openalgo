"""The one-second "now" cache never serves a stamp from another clock."""

import time
from datetime import datetime

from broker.stock_simulator.api import expiry_reference as er


def test_a_stamp_ahead_of_the_clock_is_not_served(monkeypatch):
    stale = datetime(1969, 12, 16, tzinfo=er._IST)
    monkeypatch.setattr(er, "_broker_is_stock_simulator", lambda _key: False)
    monkeypatch.setitem(er._NOW_CACHE, "k", (time.monotonic() + 1e6, stale, False))
    assert er.expiry_reference_now("k").year >= 2026
