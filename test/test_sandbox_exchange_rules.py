"""Paper refuses or holds what the exchange would (Trade D679): no fill while the market is closed, no
order on an index, no price off the tick."""

from datetime import datetime
from unittest.mock import patch

import pytest

from database.sandbox_db import SandboxOrders, SandboxPositions, SandboxTrades, db_session
from database.market_calendar_db import init_db as init_calendar_db
from database.sandbox_db import init_db as init_sandbox_db
from database.symbol import SymToken, init_db
from database.symbol import db_session as symbol_session
from sandbox.execution_engine import ExecutionEngine
from sandbox.order_manager import OrderManager

USER = "exch-rules"
QUOTE = {"ltp": 100.0, "high": 101.0, "low": 99.0}
TUESDAY = "2026-12-29T11:00:00+05:30"
SUNDAY = "2026-12-27T11:00:00+05:30"


@pytest.fixture(autouse=True)
def book(monkeypatch):
    init_db()
    init_sandbox_db()
    init_calendar_db()
    for symbol, exchange in (("INFY", "NSE"), ("NIFTY", "NSE_INDEX")):
        if not SymToken.query.filter_by(symbol=symbol, exchange=exchange).first():
            symbol_session.add(
                SymToken(symbol=symbol, brsymbol=symbol, name=symbol, exchange=exchange, brexchange=exchange,
                         token=symbol, lotsize=1, tick_size=0.05, instrumenttype="EQ", contract_value=1.0)
            )
    symbol_session.commit()
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: QUOTE)
    yield
    for model in (SandboxOrders, SandboxTrades, SandboxPositions):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def place(at=TUESDAY, **order):
    order = {"symbol": "INFY", "exchange": "NSE", "action": "BUY", "quantity": 1, "price_type": "MARKET",
             "product": "CNC", **order}
    with patch("broker.stock_simulator.api.expiry_reference.expiry_reference_now",
               return_value=datetime.fromisoformat(at)):
        ok, response, _ = OrderManager(USER).place_order(order)
    row = SandboxOrders.query.filter_by(orderid=response.get("orderid")).first() if ok else None
    return ok, response, row


@pytest.mark.market_clock
@pytest.mark.parametrize("at,status", [(TUESDAY, "complete"), (SUNDAY, "open"),
                                       ("2026-12-29T20:00:00+05:30", "open"),
                                       ("2026-12-25T11:00:00+05:30", "open")])
def test_no_fill_while_the_exchange_is_closed(at, status):
    ok, response, row = place(at)
    assert ok, response
    assert row.order_status == status


@pytest.mark.parametrize("product", ["MIS", "CNC"])
def test_an_index_cannot_be_ordered(product):
    ok, response, _ = place(symbol="NIFTY", exchange="NSE_INDEX", product=product)
    assert not ok and "index" in response["message"]


@pytest.mark.parametrize("order", [
    {"price_type": "LIMIT", "price": 100.03},
    {"price_type": "SL", "price": 102.0, "trigger_price": 101.01},
    {"price_type": "SL-M", "trigger_price": 101.01},
])
def test_a_price_off_the_tick_is_refused(order):
    ok, response, _ = place(**order)
    assert not ok and "tick size" in response["message"]


def test_a_price_on_the_tick_is_taken_and_cannot_be_modified_off_it():
    ok, response, row = place(price_type="LIMIT", price=99.05)
    assert ok, response
    for changes in ({"price": 99.07},):
        ok, response, _ = OrderManager(USER).modify_order(row.orderid, changes)
        assert not ok and "tick size" in response["message"]


def test_a_gtt_off_the_tick_or_on_an_index_is_refused():
    from sandbox.gtt_manager import GTTManager

    gtt = {"symbol": "INFY", "exchange": "NSE", "action": "BUY", "product": "CNC", "quantity": 1,
           "pricetype": "LIMIT", "price": 90.0, "triggerprice_sl": 90.01}
    ok, response, _ = GTTManager(USER).place_gtt(gtt, 100.0)
    assert not ok and "tick size" in response["message"]
    ok, response, _ = GTTManager(USER).place_gtt(
        {**gtt, "symbol": "NIFTY", "exchange": "NSE_INDEX", "triggerprice_sl": 90.0}, 100.0)
    assert not ok and "index" in response["message"]


@pytest.mark.market_clock
def test_catch_up_square_off_cancels_the_close_that_was_waiting_for_the_open():
    """A close placed after hours rests; once catch-up closes the position it must not open the reverse."""
    from sandbox.catch_up_processor import _cancel_resting_closes

    ok, response, row = place(SUNDAY, action="SELL", product="MIS")
    assert ok and row.order_status == "open", response
    _cancel_resting_closes(SandboxPositions(user_id=USER, symbol="INFY", exchange="NSE"), "SELL")
    db_session.refresh(row)
    assert row.order_status == "cancelled"
