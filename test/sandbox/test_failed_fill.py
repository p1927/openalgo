"""A fill whose position update fails leaves no trade, no position change and no reserved margin."""

from datetime import datetime
from decimal import Decimal

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from sandbox import execution_engine as ee
from sandbox import session_boundary
from sandbox.fund_manager import FundManager

USER = "failed-fill-user"


@pytest.fixture(autouse=True)
def open_market(monkeypatch):
    """The fills here happen in market hours, whatever the hour this runs at."""
    monkeypatch.setattr(session_boundary, "market_closed", lambda *a: False)


def _placed_now():
    """IST, as the order path stamps a row; the column default is UTC, which reads as placed 5.5 h ago and lapses."""
    return datetime.now(session_boundary.IST).replace(tzinfo=None)


def _wipe():
    for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def test_failed_position_update_rolls_the_whole_fill_back(monkeypatch):
    _wipe()
    try:
        funds = FundManager(USER)
        funds.initialize_funds()
        assert funds.block_margin(Decimal("500"), "open position")[0]
        db_session.add(SandboxPositions(
            user_id=USER, symbol="ZEEL", exchange="NSE", product="MIS", quantity=5,
            average_price=Decimal("100"), ltp=Decimal("100"), margin_blocked=Decimal("500"),
            accumulated_realized_pnl=Decimal("0"),
        ))
        order = SandboxOrders(
            orderid="failed-fill-1", user_id=USER, symbol="ZEEL", exchange="NSE", action="SELL",
            quantity=5, price=Decimal("110"), price_type="LIMIT", product="MIS",
            order_status="open", filled_quantity=0, pending_quantity=5, order_timestamp=_placed_now(), margin_blocked=Decimal("0"),
        )
        db_session.add(order)
        db_session.commit()

        real_release = FundManager.stage_release_margin

        def release_then_fail(self, *args, **kwargs):
            real_release(self, *args, **kwargs)
            raise RuntimeError("boom")

        monkeypatch.setattr(FundManager, "stage_release_margin", release_then_fail)
        ee.ExecutionEngine()._execute_order(order, Decimal("110"))

        db_session.remove()
        assert SandboxTrades.query.filter_by(orderid="failed-fill-1").count() == 0
        assert SandboxOrders.query.filter_by(orderid="failed-fill-1").one().order_status == "rejected"
        assert SandboxPositions.query.filter_by(user_id=USER).one().quantity == 5
        row = SandboxFunds.query.filter_by(user_id=USER).one()
        assert (row.used_margin, row.realized_pnl) == (Decimal("500"), Decimal("0"))
    finally:
        _wipe()


def test_an_error_after_the_fill_committed_leaves_it_complete(monkeypatch):
    _wipe()
    try:
        funds = FundManager(USER)
        funds.initialize_funds()
        assert funds.block_margin(Decimal("500"), "order")[0]
        order = SandboxOrders(
            orderid="failed-fill-2", user_id=USER, symbol="ZEEL", exchange="NSE", action="BUY",
            quantity=5, price=Decimal("100"), price_type="LIMIT", product="MIS",
            order_status="open", filled_quantity=0, pending_quantity=5, order_timestamp=_placed_now(), margin_blocked=Decimal("500"),
        )
        db_session.add(order)
        db_session.commit()

        def fail(self, *args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(ee.ExecutionEngine, "_publish_fill_event", fail)
        ee.ExecutionEngine()._execute_order(order, Decimal("100"))

        db_session.remove()
        assert SandboxOrders.query.filter_by(orderid="failed-fill-2").one().order_status == "complete"
        # 5 shares of MIS equity need 100; the fill's true-up gives back the rest of the 500
        assert SandboxFunds.query.filter_by(user_id=USER).one().used_margin == Decimal("100")
    finally:
        _wipe()


def test_a_refused_margin_release_still_books_the_realized_pnl():
    _wipe()
    try:
        funds = FundManager(USER)
        funds.initialize_funds()
        assert funds.block_margin(Decimal("100"), "open position")[0]
        db_session.add(SandboxPositions(
            user_id=USER, symbol="ZEEL", exchange="NSE", product="MIS", quantity=5,
            average_price=Decimal("100"), ltp=Decimal("100"), margin_blocked=Decimal("500"),
            accumulated_realized_pnl=Decimal("0"),
        ))
        order = SandboxOrders(
            orderid="failed-fill-3", user_id=USER, symbol="ZEEL", exchange="NSE", action="SELL",
            quantity=5, price=Decimal("110"), price_type="LIMIT", product="MIS",
            order_status="open", filled_quantity=0, pending_quantity=5, order_timestamp=_placed_now(), margin_blocked=Decimal("0"),
        )
        db_session.add(order)
        db_session.commit()

        ee.ExecutionEngine()._execute_order(order, Decimal("110"))

        db_session.remove()
        assert SandboxPositions.query.filter_by(user_id=USER).one().quantity == 0
        row = SandboxFunds.query.filter_by(user_id=USER).one()
        # reconcile_margin frees the stuck margin after the fill; the profit is not lost with the refusal
        assert (row.used_margin, row.realized_pnl) == (Decimal("0"), Decimal("50"))
        assert row.available_balance == row.total_capital + Decimal("50")
    finally:
        _wipe()
