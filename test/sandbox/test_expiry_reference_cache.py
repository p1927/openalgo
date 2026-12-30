"""The one-second "now" cache never serves a stamp from another clock."""

import time
from datetime import datetime

from broker.stock_simulator.api import expiry_reference as er


def test_a_stamp_ahead_of_the_clock_is_not_served(monkeypatch):
    stale = datetime(1969, 12, 16, tzinfo=er._IST)
    monkeypatch.setattr(er, "_broker_is_stock_simulator", lambda _key: False)
    monkeypatch.setitem(er._NOW_CACHE, "k", (time.monotonic() + 1e6, stale, False))
    assert er.expiry_reference_now("k").year >= 2026


def test_a_replay_instant_is_asked_each_time(monkeypatch):
    """A replay pauses and seeks: an instant remembered and aged by the wall clock is not its clock's."""
    ticks = iter(
        [
            datetime(2026, 6, 29, 9, 15, tzinfo=er._IST),
            datetime(2026, 6, 29, 15, 30, tzinfo=er._IST),
        ]
    )
    monkeypatch.setattr(er, "_NOW_CACHE", {})
    monkeypatch.setattr(er, "_broker_is_stock_simulator", lambda _key: True)
    monkeypatch.setattr(er, "simulator_now", lambda: next(ticks))
    assert er.expiry_reference_now("k").hour == 9
    assert er.expiry_reference_now("k").hour == 15
