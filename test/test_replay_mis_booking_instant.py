"""A level a finished replay day traded places its order as of that bar, not of the current clock."""

from datetime import datetime

import pytz

from broker.stock_simulator.api import expiry_reference
from sandbox import order_manager
from sandbox.book_day import booking_at

IST = pytz.timezone("Asia/Kolkata")


def test_the_mis_cutoff_is_judged_at_the_replayed_bar(monkeypatch):
    # The replay clock is past the square-off on 30 Dec; the bar traded at 10:00 on 29 Dec.
    clock = IST.localize(datetime(2026, 12, 30, 16, 0))
    monkeypatch.setattr(expiry_reference, "expiry_reference_now", lambda: clock)

    class _NothingHeld:
        class query:
            @staticmethod
            def filter_by(**_):
                return _NothingHeld.query

            @staticmethod
            def filter(*_):
                return _NothingHeld.query

            @staticmethod
            def first():
                return None

        quantity = order_manager.SandboxPositions.quantity

    monkeypatch.setattr(order_manager, "SandboxPositions", _NothingHeld)
    manager = order_manager.OrderManager.__new__(order_manager.OrderManager)
    manager.user_id = "u"
    refusal = manager._mis_after_square_off_refusal

    assert "square-off" in refusal("SBIN", "NSE", "BUY", 1)  # today, after the square-off
    with booking_at(IST.localize(datetime(2026, 12, 29, 10, 0))):
        assert refusal("SBIN", "NSE", "BUY", 1) is None
