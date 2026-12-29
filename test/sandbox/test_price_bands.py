"""Paper refuses a price outside the known circuit band and does not fill through a locked circuit
(Trade D699). With no band data it behaves as before: no percentage is ever guessed."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from sandbox import depth_fill, price_bands
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.order_manager import OrderManager
from sandbox.websocket_execution_engine import WebSocketExecutionEngine

USER = "price-band-user"
IST = timezone(timedelta(hours=5, minutes=30))
BANDS = {"upper_circuit": 110.0, "lower_circuit": 90.0}
QUOTE = {"ltp": 100.0, "bid": 99.0, "ask": 101.0, "high": 110.0, "low": 90.0, **BANDS}
AT_UPPER = {"ltp": 110.0, "bid": 110.0, "ask": 0, **BANDS}
AT_LOWER = {"ltp": 90.0, "bid": 0, "ask": 90.0, **BANDS}


@pytest.fixture
def market(monkeypatch):
    """A clock and the quote the broker serves."""
    from broker.stock_simulator.api import expiry_reference

    state = {"quote": QUOTE}
    monkeypatch.setattr(
        expiry_reference, "expiry_reference_now", lambda: datetime(2026, 9, 22, 11, 0, tzinfo=IST)
    )
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: state["quote"])
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: None)

    def wipe():
        for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()
        depth_fill.reset()
        price_bands.reset()

    wipe()
    FundManager(USER).initialize_funds()
    yield state
    wipe()


def _place(action="BUY", price_type="MARKET", **prices):
    order = {
        "symbol": "ZEEL",
        "exchange": "NSE",
        "action": action,
        "quantity": 1,
        "product": "MIS",
        "price_type": price_type,
        **prices,
    }
    return OrderManager(USER).place_order(order)


def _placed(*args, **kwargs):
    ok, response, _ = _place(*args, **kwargs)
    assert ok, response
    return _order(response["orderid"])


def _order(orderid):
    db_session.expire_all()
    return SandboxOrders.query.filter_by(orderid=orderid).one()


@pytest.mark.parametrize(
    "order",
    [
        {"price_type": "LIMIT", "price": 110.05},
        {"price_type": "LIMIT", "price": 89.95},
        {"action": "SELL", "price_type": "LIMIT", "price": 120.0},
        {"price_type": "SL", "price": 111.0, "trigger_price": 105.0},
        {"price_type": "SL-M", "trigger_price": 115.0},
        {"action": "SELL", "price_type": "SL-M", "trigger_price": 80.0},
    ],
)
def test_a_price_outside_the_band_is_refused(market, order):
    ok, response, status = _place(**order)
    assert not ok and status == 400 and "price band 90 - 110" in response["message"], response


@pytest.mark.parametrize("price", [90.0, 110.0])
def test_the_band_edges_are_inside(market, price):
    ok, response, _ = _place(price_type="LIMIT", price=price)
    assert ok, response


def test_a_modify_outside_the_band_is_refused(market):
    order = _placed(price_type="LIMIT", price=95.0)
    ok, response, _ = OrderManager(USER).modify_order(order.orderid, {"price": 85.0})
    assert not ok and "price band" in response["message"], response
    assert _order(order.orderid).price == Decimal("95.00")


@pytest.mark.parametrize("bands", [{}, {"upper_circuit": 0, "lower_circuit": 0}])
def test_without_band_data_any_price_is_taken_and_fills_at_the_last_price(market, bands):
    market["quote"] = {"ltp": 110.0, **bands}
    assert _placed(price_type="LIMIT", price=500.0).order_status == "complete"
    assert _placed().order_status == "complete"


@pytest.mark.parametrize(
    "action,quote,order",
    [
        ("BUY", AT_UPPER, {}),
        ("BUY", AT_UPPER, {"price_type": "LIMIT", "price": 110.0}),
        ("SELL", AT_LOWER, {}),
        ("SELL", AT_LOWER, {"price_type": "LIMIT", "price": 90.0}),
        # a quote with no book at all, at the circuit
        ("BUY", {"ltp": 110.0, **BANDS}, {}),
    ],
)
def test_nothing_fills_into_a_locked_circuit(market, action, quote, order):
    market["quote"] = quote
    row = _placed(action, **order)
    ExecutionEngine()._process_order(row, quote)  # and not on a later look either
    row = _order(row.orderid)
    assert (row.order_status, row.filled_quantity or 0) == ("open", 0)


@pytest.mark.parametrize("action,quote,price", [("SELL", AT_UPPER, 110.0), ("BUY", AT_LOWER, 90.0)])
def test_the_side_with_a_counterparty_still_fills_at_a_circuit(market, action, quote, price):
    market["quote"] = quote
    assert _placed(action).average_price == Decimal(str(price))


def test_an_offer_at_the_upper_circuit_is_not_locked(market):
    market["quote"] = {**QUOTE, "ltp": 110.0, "ask": 110.0}
    assert _placed().order_status == "complete"


def test_a_websocket_tick_without_bands_takes_them_from_the_quote(market):
    """LTP ticks carry no bands and no book; the lock holds on that path too."""
    market["quote"] = AT_UPPER
    order = _placed()
    WebSocketExecutionEngine()._check_and_execute_order(order.orderid, Decimal("110"))
    assert _order(order.orderid).order_status == "open"


def test_a_stop_market_triggered_at_a_locked_circuit_goes_out_when_it_unlocks(market):
    """The exchange made it a market order; the price recovering past the trigger does not undo that."""
    market["quote"] = {"ltp": 100.0, **{"upper_circuit": 110.0, "lower_circuit": 90.0}}
    _placed("BUY")
    stop = _placed("SELL", price_type="SL-M", trigger_price=95.0)
    ExecutionEngine()._process_order(stop, {**AT_UPPER, "ltp": 90.0, "bid": 0, "ask": 90.0})
    assert _order(stop.orderid).order_status == "open"

    ExecutionEngine()._process_order(_order(stop.orderid), {"ltp": 100.0, "bid": 99.0, "ask": 101.0})

    assert _order(stop.orderid).order_status == "complete"
