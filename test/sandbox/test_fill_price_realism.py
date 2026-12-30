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


@pytest.mark.parametrize("action,trigger", [("BUY", 99), ("BUY", 100), ("SELL", 101), ("SELL", 100)])
def test_a_stop_the_price_has_already_passed_is_refused(action, trigger):
    """NSE: a buy stop's trigger must be above the last price, a sell stop's below. It used to fill at once."""
    ok, response, status = OrderManager(USER).place_order(
        {"symbol": "ZEEL", "exchange": "NSE", "action": action, "quantity": 1, "product": "MIS",
         "price_type": "SL-M", "trigger_price": trigger},
        prefetched_quote=QUOTE,
    )

    assert (ok, status) == (False, 400) and "last price" in response["message"]
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 0


@pytest.mark.parametrize("action,trigger,limit", [("BUY", 101, 100.5), ("SELL", 99, 99.5)])
def test_a_stop_limit_on_the_wrong_side_of_its_trigger_is_refused(action, trigger, limit):
    ok, response, status = OrderManager(USER).place_order(
        {"symbol": "ZEEL", "exchange": "NSE", "action": action, "quantity": 1, "product": "MIS",
         "price_type": "SL", "trigger_price": trigger, "price": limit},
        prefetched_quote=QUOTE,
    )

    assert (ok, status) == (False, 400) and "trigger" in response["message"]


@pytest.mark.parametrize("change,word", [({"trigger_price": 99}, "last price"), ({"price": 100}, "trigger")])
def test_a_modify_may_not_break_either_stop_rule(monkeypatch, change, word):
    om = OrderManager(USER)
    order = _place("BUY", "SL", QUOTE, trigger_price=101, price=102)
    monkeypatch.setattr("sandbox.execution_engine.ExecutionEngine._fetch_quote", lambda *a, **k: QUOTE)

    ok, response, status = om.modify_order(order.orderid, change)

    assert (ok, status) == (False, 400) and word in response["message"]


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


def _fill_resting(quote=QUOTE):
    from sandbox.execution_engine import ExecutionEngine

    for order in SandboxOrders.query.filter_by(user_id=USER, order_status="open").order_by(SandboxOrders.id).all():
        ExecutionEngine()._process_order(order, quote)
    db_session.expire_all()
    return SandboxPositions.query.filter_by(user_id=USER).one().quantity


def _dead_tape(monkeypatch):
    from sandbox.execution_engine import ExecutionEngine

    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: {**QUOTE, "stale": True})


def test_a_second_close_of_a_resting_close_does_not_reverse_the_position(monkeypatch):
    from sandbox.position_manager import PositionManager

    _place("BUY", "MARKET", QUOTE)
    _dead_tape(monkeypatch)
    first = PositionManager(USER).close_position("ZEEL", "NSE", "MIS")
    second = PositionManager(USER).close_position("ZEEL", "NSE", "MIS")

    assert first[0] and second[0]
    assert second[1]["orderid"] == first[1]["orderid"]
    assert _fill_resting() == 0


@pytest.mark.parametrize("held,target,final", [(1, 0, 0), (0, 2, 2)])
def test_a_repeated_smart_order_counts_its_resting_market_order(monkeypatch, held, target, final):
    from services import sandbox_service

    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda key: USER)
    if held:
        _place("BUY", "MARKET", QUOTE)
    _dead_tape(monkeypatch)
    order = {"symbol": "ZEEL", "exchange": "NSE", "action": "SELL" if held else "BUY", "quantity": 1,
             "position_size": target, "product": "MIS", "price_type": "MARKET"}
    for _ in range(2):
        ok, response, _status = sandbox_service.sandbox_place_smart_order(order, "key", order)
        assert ok, response

    if not held:  # no position row yet: the first fill makes it
        assert SandboxOrders.query.filter_by(user_id=USER, order_status="open").count() == 1
    assert _fill_resting() == final


@pytest.mark.parametrize("action,limit,price", [("BUY", 105, 101), ("SELL", 95, 99)])
def test_a_marketable_limit_fills_at_the_touch_not_the_ltp(action, limit, price):
    order = _place(action, "LIMIT", QUOTE, price=limit)

    assert (order.order_status, order.average_price) == ("complete", Decimal(price))


@pytest.mark.parametrize("action", ["BUY", "SELL"])
def test_a_limit_at_the_ltp_inside_the_spread_rests(action):
    assert _place(action, "LIMIT", QUOTE, price=100).order_status == "open"


def _trigger(action, price_type, sides=None, **prices):
    """A stop that rested (trigger one rupee off the LTP), then saw the price reach its trigger."""
    from sandbox.execution_engine import ExecutionEngine

    trigger = 101 if action == "BUY" else 99
    order = _place(action, price_type, QUOTE, trigger_price=trigger, **prices)
    ExecutionEngine()._process_order(order, {**QUOTE, "ltp": float(trigger), "bid": trigger - 1.0,
                                             "ask": trigger + 1.0, **(sides or {})})
    db_session.expire_all()
    return SandboxOrders.query.filter_by(id=order.id).one()


@pytest.mark.parametrize("action,limit,expected", [
    ("BUY", 105, ("complete", Decimal("102"))),
    ("BUY", 101.5, ("open", None)),
    ("SELL", 95, ("complete", Decimal("98"))),
    ("SELL", 98.5, ("open", None)),
])
def test_a_triggered_stop_limit_takes_the_touch_or_rests(action, limit, expected):
    order = _trigger(action, "SL", price=limit)

    assert (order.order_status, order.average_price) == expected


def test_a_released_stop_limit_takes_the_touch():
    from sandbox.execution_engine import ExecutionEngine

    order = _place("BUY", "SL", QUOTE, price=105, trigger_price=101)
    assert order.order_status == "trigger pending"

    ExecutionEngine()._process_order(order, {**QUOTE, "ltp": 101.0, "bid": 100.0, "ask": 102.0})

    db_session.expire_all()
    assert SandboxOrders.query.filter_by(id=order.id).one().average_price == Decimal("102")


@pytest.mark.parametrize("action,sides", [("BUY", {"bid": 99.0, "ask": 0}), ("SELL", {"bid": 0, "ask": 101.0})])
@pytest.mark.parametrize("price_type,prices", [("MARKET", {}), ("LIMIT", {"price": 100})])
def test_nothing_fills_when_nobody_is_on_the_other_side(action, sides, price_type, prices):
    order = _place(action, price_type, {**QUOTE, **sides}, **prices)

    assert order.order_status != "complete"
    assert SandboxTrades.query.filter_by(user_id=USER).count() == 0


@pytest.mark.parametrize("action,sides", [("BUY", {"ask": 0}), ("SELL", {"bid": 0})])
def test_a_triggered_stop_does_not_fill_when_nobody_is_on_the_other_side(action, sides):
    assert _trigger(action, "SL-M", sides).order_status != "complete"
    assert SandboxTrades.query.filter_by(user_id=USER).count() == 0


@pytest.mark.parametrize("action,sides", [("BUY", {"bid": 99.0, "ask": 0}), ("SELL", {"bid": 0, "ask": 101.0})])
def test_a_tick_with_one_side_missing_does_not_fill_the_other(action, sides):
    from sandbox.websocket_execution_engine import WebSocketExecutionEngine

    order = _place(action, "MARKET", {**QUOTE, **sides})
    WebSocketExecutionEngine()._check_and_execute_order(order.orderid, Decimal("100"), sides["bid"], sides["ask"])

    db_session.expire_all()
    assert SandboxOrders.query.filter_by(id=order.id).one().order_status == "open"


def _modify(monkeypatch, order, quote, **change):
    from sandbox.execution_engine import ExecutionEngine

    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: quote)
    ok, response, _ = OrderManager(USER).modify_order(order.orderid, change)
    assert ok, response
    db_session.expire_all()
    order = SandboxOrders.query.filter_by(id=order.id).one()
    return order.order_status, order.average_price


@pytest.mark.parametrize("action,resting,new,got", [("BUY", 95, 105, 101), ("SELL", 105, 95, 99)])
def test_a_limit_modified_to_marketable_takes_the_other_side(monkeypatch, action, resting, new, got):
    order = _place(action, "LIMIT", QUOTE, price=resting)
    assert order.order_status == "open"

    assert _modify(monkeypatch, order, QUOTE, price=new) == ("complete", Decimal(got))


@pytest.mark.parametrize("quote", [None, {**QUOTE, "stale": True}, {**QUOTE, "ask": 0},
                                   {**QUOTE, "bid": 104.0, "ask": 106.0}])
def test_a_modify_with_nothing_to_take_rests(monkeypatch, quote):
    order = _place("BUY", "LIMIT", QUOTE, price=95)

    assert _modify(monkeypatch, order, quote, price=105) == ("open", None)


def test_a_modify_of_a_limit_the_offer_had_already_reached_does_not_take_the_offer(monkeypatch):
    """Live would have filled it at or near 102 before the change: 101 could better that."""
    order = _place("BUY", "LIMIT", {**QUOTE, "ltp": 103.0, "ask": 104.0, "high": 104.0}, price=102)

    assert _modify(monkeypatch, order, QUOTE, price=105) == ("open", None)


def test_only_a_triggered_stop_limit_takes_the_offer_on_modify(monkeypatch):
    from sandbox.execution_engine import ExecutionEngine

    order = _place("BUY", "SL", QUOTE, trigger_price=101, price=101.5)
    assert _modify(monkeypatch, order, QUOTE, price=105) == ("trigger pending", None)
    _modify(monkeypatch, order, QUOTE, price=101.5)

    ExecutionEngine()._process_order(_order(order.orderid), {**QUOTE, "ltp": 101.0, "bid": 101.0, "ask": 103.0})
    assert _order(order.orderid).order_status == "open"

    later = {**QUOTE, "bid": 100.0, "ask": 102.0}
    assert _modify(monkeypatch, order, later, price=105) == ("complete", Decimal(102))


@pytest.mark.parametrize("action,limit,ltp,got", [("BUY", 101, 101.5, 101), ("SELL", 99, 98.5, 99)])
def test_a_new_limit_the_other_side_reaches_fills_though_the_last_price_does_not(action, limit, ltp, got):
    order = _place(action, "LIMIT", {**QUOTE, "ltp": ltp}, price=limit)

    assert (order.order_status, order.average_price) == ("complete", Decimal(got))


def _order(orderid):
    db_session.expire_all()
    return SandboxOrders.query.filter_by(orderid=orderid).one()


@pytest.mark.parametrize("action,price_type,trigger,rest,expected", [
    ("BUY", "SL-M", 101, {"ltp": 101.0, "bid": 100.0, "ask": 102.0}, 102),
    ("SELL", "SL-M", 99, {"ltp": 99.0, "bid": 98.0, "ask": 100.0}, 98),
    ("BUY", "SL", 101, {"ltp": 101.0, "bid": 100.0, "ask": 102.0}, 102),
    ("BUY", "MARKET", None, {"ltp": 101.0, "bid": 100.0, "ask": 102.0}, 102),
])
def test_a_tick_without_a_book_pays_the_spread_of_the_quote(monkeypatch, action, price_type, trigger, rest, expected):
    """A broker's LTP tick has no bid or ask: what takes liquidity is priced from the REST quote."""
    from sandbox import websocket_execution_engine
    from sandbox.execution_engine import ExecutionEngine

    websocket_execution_engine._books.clear()
    prices = {"trigger_price": trigger} if trigger else {}
    if price_type == "SL":
        prices["price"] = 103
    order = _place(action, price_type, {**QUOTE, "stale": True}, **prices)
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: rest)
    engine = websocket_execution_engine.WebSocketExecutionEngine()
    engine._running = True
    engine._pending_orders_index = {"NSE:ZEEL": [order.orderid]}

    engine._on_market_data({"symbol": "ZEEL", "exchange": "NSE", "data": {"ltp": rest["ltp"]}})

    db_session.expire_all()
    order = SandboxOrders.query.filter_by(id=order.id).one()
    assert (order.order_status, order.average_price) == ("complete", Decimal(expected))


def test_a_gapped_stop_does_not_fill_against_the_book_from_before_the_gap(monkeypatch):
    from sandbox import websocket_execution_engine
    from sandbox.execution_engine import ExecutionEngine

    websocket_execution_engine._books.clear()
    near, far = [_place("SELL", "SL-M", {**QUOTE, "stale": True}, trigger_price=t) for t in (99, 95)]
    rest = {}
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: dict(rest))
    engine = websocket_execution_engine.WebSocketExecutionEngine()
    engine._running = True
    engine._pending_orders_index = {"NSE:ZEEL": [near.orderid, far.orderid]}

    for ltp in (99.0, 90.0):  # both ticks well inside a second
        rest.update(ltp=ltp, bid=ltp - 1, ask=ltp + 1)
        engine._on_market_data({"symbol": "ZEEL", "exchange": "NSE", "data": {"ltp": ltp}})

    assert [_order(o.orderid).average_price for o in (near, far)] == [Decimal(98), Decimal(89)]
