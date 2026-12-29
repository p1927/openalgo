"""Paper fills only at prices available at that instant.

Trade D671 and backlog 2026-12-29-replay-stale-price-fills, 2026-12-29-paper-market-fills-at-ltp.
"""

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
from sandbox.fund_manager import FundManager
from sandbox.order_manager import OrderManager

USER = "fill-realism-user"
#: LTP 100 with a two-rupee book around it
QUOTE = {"ltp": 100.0, "bid": 99.0, "ask": 101.0, "high": 102.0, "low": 98.0}


@pytest.fixture(autouse=True)
def book(monkeypatch):
    from broker.stock_simulator.api import expiry_reference
    from sandbox import execution_engine

    # inside market hours: MIS orders are refused after 15:15 on the wall clock
    monkeypatch.setattr(expiry_reference, "expiry_reference_now", lambda: datetime(2026, 9, 22, 11, 0))
    monkeypatch.setattr(execution_engine.ExecutionEngine, "_fetch_quote", lambda *a: None)

    def wipe():
        for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()

    wipe()
    FundManager(USER).initialize_funds()
    yield
    wipe()


def _place(action, price_type, quote, **prices):
    order = {"symbol": "ZEEL", "exchange": "NSE", "action": action, "quantity": 1, "product": "MIS",
             "price_type": price_type, **prices}
    ok, response, _ = OrderManager(USER).place_order(order, prefetched_quote=quote)
    assert ok, response
    db_session.expire_all()
    return SandboxOrders.query.filter_by(orderid=response["orderid"]).one()


@pytest.mark.parametrize("price_type,prices", [
    ("MARKET", {}),
    ("LIMIT", {"price": 100}),
    ("SL-M", {"trigger_price": 100}),
    ("SL", {"price": 101, "trigger_price": 100}),
])
def test_nothing_fills_or_triggers_on_a_stale_quote(price_type, prices):
    order = _place("BUY", price_type, {**QUOTE, "stale": True}, **prices)

    assert order.order_status == ("trigger pending" if price_type.startswith("SL") else "open")
    assert SandboxTrades.query.filter_by(user_id=USER).count() == 0


@pytest.mark.parametrize("action,price", [("BUY", 101), ("SELL", 99)])
def test_a_stop_met_at_placement_fills_on_its_side_of_the_book(action, price):
    order = _place(action, "SL-M", QUOTE, trigger_price=100)

    assert (order.order_status, order.average_price) == ("complete", Decimal(price))


@pytest.mark.parametrize("action,price", [("BUY", 102), ("SELL", 98)])
def test_a_resting_stop_fills_on_its_side_of_the_book(action, price):
    from sandbox.execution_engine import ExecutionEngine

    trigger = 101 if action == "BUY" else 99
    order = _place(action, "SL-M", QUOTE, trigger_price=trigger)
    assert order.order_status == "trigger pending"

    ExecutionEngine()._process_order(
        order, {**QUOTE, "ltp": float(trigger), "bid": trigger - 1.0, "ask": trigger + 1.0}
    )

    db_session.expire_all()
    assert SandboxOrders.query.filter_by(id=order.id).one().average_price == Decimal(price)


def test_a_tick_carries_its_book_and_staleness_to_the_engine(monkeypatch):
    from sandbox.websocket_execution_engine import WebSocketExecutionEngine

    engine = WebSocketExecutionEngine()
    engine._running = True
    ok, response, _ = OrderManager(USER).place_order(
        {"symbol": "ZEEL", "exchange": "NSE", "action": "BUY", "quantity": 1, "product": "MIS",
         "price_type": "MARKET"},
        prefetched_quote={**QUOTE, "stale": True},
    )
    assert ok, response
    engine._pending_orders_index = {"NSE:ZEEL": [response["orderid"]]}

    tick = {"symbol": "ZEEL", "exchange": "NSE", "data": {**QUOTE, "stale": True}}
    engine._on_market_data(tick)
    db_session.expire_all()
    order = SandboxOrders.query.filter_by(orderid=response["orderid"]).one()
    assert order.order_status == "open"

    engine._on_market_data({**tick, "data": QUOTE})
    db_session.expire_all()
    order = SandboxOrders.query.filter_by(orderid=response["orderid"]).one()
    assert (order.order_status, order.average_price) == ("complete", Decimal("101"))
