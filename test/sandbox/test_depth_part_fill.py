"""Paper takes what real depth holds, level by level, and leaves the rest pending (Trade D679)."""

import sys
import types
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
from sandbox import depth_fill
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager, reserved_margin
from sandbox.order_manager import OrderManager

USER = "depth-fill-user"
IST = timezone(timedelta(hours=5, minutes=30))
QUOTE = {"ltp": 100.0, "bid": 99.0, "ask": 101.0, "high": 110.0, "low": 90.0}


def _book(asks=(), bids=()):
    return {
        side: [{"price": p, "quantity": q} for p, q in levels]
        for side, levels in (("asks", asks), ("bids", bids))
    }


@pytest.fixture
def market(monkeypatch):
    """A clock and a broker depth the test sets."""
    from broker.stock_simulator.api import expiry_reference
    from sandbox import execution_engine, squareoff_manager

    state: dict = {"depth": None, "now": datetime(2026, 9, 22, 11, 0, tzinfo=IST)}
    # squareoff_manager binds the name at import, so patching the source alone leaves it with
    # whichever test's clock was live when it was first imported
    for module in (expiry_reference, squareoff_manager):
        monkeypatch.setattr(module, "expiry_reference_now", lambda *a: state["now"])
    monkeypatch.setattr(execution_engine.ExecutionEngine, "_fetch_quote", lambda *a: None)
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: state["depth"])

    def wipe():
        for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()
        depth_fill.reset()

    wipe()
    FundManager(USER).initialize_funds()

    def set_depth(depth):
        depth_fill._books.clear()
        state["depth"] = depth

    state["set"] = set_depth
    yield state
    wipe()


def _place(action="BUY", price_type="MARKET", quantity=10, product="MIS", **prices):
    order = {
        "symbol": "ZEEL",
        "exchange": "NSE",
        "action": action,
        "quantity": quantity,
        "product": product,
        "price_type": price_type,
        **prices,
    }
    ok, response, _ = OrderManager(USER).place_order(order, prefetched_quote=QUOTE)
    assert ok, response
    return _order(response["orderid"])


def _order(orderid):
    db_session.expire_all()
    return SandboxOrders.query.filter_by(orderid=orderid).one()


def _tick(order, **quote):
    ExecutionEngine()._process_order(order, {**QUOTE, **quote})
    return _order(order.orderid)


def _position():
    db_session.expire_all()
    return SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").one()


def _trades():
    rows = SandboxTrades.query.filter_by(user_id=USER).order_by(SandboxTrades.id).all()
    return [(t.quantity, float(t.price)) for t in rows]


def _funds():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).one()


def _assert_margin_consistent():
    assert _funds().used_margin == reserved_margin(USER)


def test_a_market_order_walks_the_levels_and_the_rest_stays_pending(market):
    market["set"](_book(asks=[(101, 3), (102, 4)], bids=[(99, 5)]))
    order = _place(quantity=10)

    assert (order.order_status, order.filled_quantity, order.pending_quantity) == ("open", 7, 3)
    assert order.average_price == Decimal("101.57")
    assert _trades() == [(7, 101.57)]
    assert _position().quantity == 7
    assert order.margin_blocked > 0 and _position().margin_blocked > 0
    _assert_margin_consistent()

    ok, book, _ = OrderManager(USER).get_orderbook()
    row = book["data"]["orders"][0]
    assert (row["order_status"], row["filled_quantity"], row["pending_quantity"]) == ("open", 7, 3)


def test_an_unchanged_book_is_not_taken_twice_and_a_new_one_completes_the_order(market):
    market["set"](_book(asks=[(101, 7)]))
    order = _place(quantity=10)

    order = _tick(order)
    assert (order.filled_quantity, order.pending_quantity) == (7, 3)

    market["set"](_book(asks=[(103, 50)]))
    order = _tick(order)

    assert (order.order_status, order.filled_quantity, order.pending_quantity) == (
        "complete",
        10,
        0,
    )
    assert order.average_price == Decimal("101.60")
    assert _trades() == [(7, 101.0), (3, 103.0)]
    assert _position().quantity == 10
    assert _position().average_price == Decimal("101.60")
    _assert_margin_consistent()


def test_the_brokerage_of_a_part_filled_order_is_charged_once(market, monkeypatch):
    from sandbox import charge_manager

    monkeypatch.setattr(
        charge_manager, "brokerage_plan", lambda key: (True, Decimal("20"), Decimal("0"))
    )
    market["set"](_book(asks=[(101, 7)]))
    order = _place(quantity=10)
    market["set"](_book(asks=[(101, 50)]))
    _tick(order)

    brokerage = [t.brokerage for t in SandboxTrades.query.filter_by(user_id=USER).all()]
    assert sum(brokerage) == Decimal("20.00")


def test_a_limit_takes_only_the_levels_within_it(market):
    market["set"](_book(asks=[(101, 3), (102, 4), (103, 9)]))
    order = _place(quantity=10, price_type="LIMIT", price=102)

    assert (order.filled_quantity, order.pending_quantity) == (7, 3)
    # Resting: the price reaching it does not fill where nothing is offered within the limit
    market["set"](_book(asks=[(103, 9)]))
    assert _tick(order, ltp=102.0).filled_quantity == 7
    # and it fills at its own limit once someone offers there
    market["set"](_book(asks=[(101.5, 9)]))
    order = _tick(order, ltp=102.0)
    assert order.order_status == "complete"
    assert _trades()[-1] == (3, 102.0)


@pytest.mark.parametrize(
    "depth", [None, {}, _book(), {"synthetic_book": True, **_book(asks=[(101, 1)])}]
)
def test_without_real_depth_the_order_fills_whole(market, depth):
    market["set"](depth)
    order = _place(quantity=500)

    assert (order.order_status, order.filled_quantity, order.pending_quantity) == (
        "complete",
        500,
        0,
    )


def test_nothing_fills_when_nobody_is_on_the_other_side(market):
    market["set"](_book(bids=[(99, 500)]))
    order = _place(quantity=10)

    assert (order.order_status, order.filled_quantity) == ("open", 0)


def test_the_simulator_depth_is_marked_as_made_up(monkeypatch):
    from broker.stock_simulator.api.data import BrokerData

    # The made-up book takes its spread from Trade, which this repository's CI has no checkout of.
    quotes = types.ModuleType("trade_integrations.stock_simulator.quotes")
    quotes.tick_bid_ask = lambda ltp: (ltp - 0.05, ltp + 0.05)
    for name in ("trade_integrations", "trade_integrations.stock_simulator"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, quotes.__name__, quotes)

    broker = BrokerData.__new__(BrokerData)
    monkeypatch.setattr(
        broker, "get_quotes", lambda *a: {"ltp": 100.0, "mode": "live"}, raising=False
    )
    assert broker.get_depth("NIFTY", "NSE_INDEX")["synthetic_book"] is True


def test_cancel_keeps_the_fill_and_releases_only_the_remainder(market):
    market["set"](_book(asks=[(101, 7)]))
    order = _place(quantity=10)

    ok, response, _ = OrderManager(USER).cancel_order(order.orderid)
    assert ok, response

    order = _order(order.orderid)
    assert (order.order_status, order.filled_quantity) == ("cancelled", 7)
    assert _funds().used_margin == _position().margin_blocked
    _assert_margin_consistent()


def test_modify_changes_only_the_pending_part(market):
    market["set"](_book(asks=[(101, 7)]))
    order = _place(quantity=10)

    ok, response, _ = OrderManager(USER).modify_order(order.orderid, {"quantity": 7})
    assert not ok and "already filled" in response["message"]

    ok, response, _ = OrderManager(USER).modify_order(order.orderid, {"quantity": 9})
    assert ok, response
    order = _order(order.orderid)
    assert (order.quantity, order.filled_quantity, order.pending_quantity) == (9, 7, 2)
    _assert_margin_consistent()

    market["set"](_book(asks=[(101, 50)]))
    assert _tick(order).order_status == "complete"
    assert _position().quantity == 9
    _assert_margin_consistent()


def test_a_close_counts_only_what_is_still_pending(market):
    market["set"](None)
    _place(quantity=10)
    market["set"](_book(bids=[(99, 4)]))
    exit_order = _place("SELL", quantity=10)
    assert (exit_order.pending_quantity, _position().quantity) == (6, 6)

    from sandbox.position_manager import PositionManager

    ok, response, _ = PositionManager(USER).close_position("ZEEL", "NSE", "MIS")

    assert ok and "already waiting" in response["message"]
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 2
    _assert_margin_consistent()


def test_a_part_that_reverses_a_position_releases_and_reserves_the_right_margin(market):
    market["set"](None)
    _place(quantity=10)
    market["set"](_book(bids=[(99, 4)]))
    order = _place("SELL", quantity=30)

    assert _position().quantity == 6
    _assert_margin_consistent()

    for level in ((99, 8), (98, 40)):
        market["set"](_book(bids=[level]))
        order = _tick(order)
        _assert_margin_consistent()

    assert order.order_status == "complete"
    assert _position().quantity == -20
    assert _funds().used_margin == _position().margin_blocked > 0


def test_a_triggered_stop_that_is_part_filled_keeps_going_at_market(market):
    market["set"](None)
    _place(quantity=10)
    stop = _place("SELL", price_type="SL-M", quantity=10, trigger_price=95)
    market["set"](_book(bids=[(94, 4)]))

    stop = _tick(stop, ltp=94.0, bid=94.0)
    assert (stop.order_status, stop.pending_quantity) == ("open", 6)

    market["set"](_book(bids=[(96, 50)]))
    stop = _tick(stop, ltp=96.0, bid=96.0)  # back above the trigger: it is out already

    assert stop.order_status == "complete"
    assert _position().quantity == 0


def test_a_triggered_stop_limit_with_nothing_in_reach_rests_at_its_limit(market):
    market["set"](None)
    _place(quantity=10)
    stop = _place("SELL", price_type="SL", quantity=10, price=94, trigger_price=95)
    market["set"](_book(bids=[(90, 50)]))

    stop = _tick(stop, ltp=94.5, bid=94.5)

    assert (stop.order_status, stop.filled_quantity) == ("open", 0)


def test_after_square_off_time_an_mis_exit_fills_whole(market, monkeypatch):
    market["set"](_book(bids=[(99, 1)], asks=[(101, 500)]))
    _place(quantity=10)
    market["now"] = datetime(2026, 9, 22, 15, 16, tzinfo=IST)
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: QUOTE)

    from sandbox.position_manager import PositionManager

    ok, response, _ = PositionManager(USER).close_position("ZEEL", "NSE", "MIS")

    assert ok, response
    assert _position().quantity == 0
    _assert_margin_consistent()


def test_after_square_off_time_an_entry_still_takes_only_the_depth(market):
    market["set"](_book(asks=[(101, 4)]))
    order = _place(quantity=10)
    market["now"] = datetime(2026, 9, 22, 15, 16, tzinfo=IST)
    market["set"](_book(asks=[(102, 1)]))

    assert _tick(order).filled_quantity == 5


def test_square_off_and_end_of_day_end_the_remainder(market, monkeypatch):
    from database import market_calendar_db
    from sandbox.squareoff_manager import SquareOffManager

    close = datetime(2026, 9, 22, 15, 30, tzinfo=IST)
    monkeypatch.setattr(
        market_calendar_db,
        "get_effective_session_window",
        lambda *a: {"start_ms": 0, "end_ms": int(close.timestamp() * 1000)},
    )

    market["set"](_book(asks=[(101, 7)]))
    order = _place(quantity=10, product="CNC")
    market["now"] = datetime(2026, 9, 22, 15, 31, tzinfo=IST)

    SquareOffManager()._cancel_lapsed_orders(market["now"])

    order = _order(order.orderid)
    assert (order.order_status, order.filled_quantity) == ("cancelled", 7)
    assert "session closed" in order.rejection_reason  # else the order book says only "cancelled"
    _assert_margin_consistent()


def test_the_strategy_book_books_a_part_fill(market, monkeypatch):
    from events import OrderUpdateEvent
    from subscribers import strategy_book_subscriber

    booked = []
    monkeypatch.setattr(strategy_book_subscriber, "apply_fill", lambda **kw: booked.append(kw))
    for mode, filled in (("analyze", 7), ("analyze", 0), ("live", 7)):
        strategy_book_subscriber.on_order_update(
            OrderUpdateEvent(
                mode=mode,
                orderid="1",
                action="BUY",
                quantity=10,
                order_status="open",
                filled_quantity=filled,
                average_price=101.0,
            )
        )

    assert [(b["filled_quantity"], b["completes_order"]) for b in booked] == [(7, False)]


def test_an_engine_holding_the_order_from_before_the_part_fill_does_not_complete_it(market):
    market["set"](_book())
    market["set"](_book(bids=[(99, 500)]))  # nothing offered yet
    order = _place(quantity=10)
    db_session.expunge(order)  # the second engine's copy: nothing filled
    market["set"](_book(asks=[(101, 7)]))
    _tick(_order(order.orderid))

    ExecutionEngine()._process_order(order, dict(QUOTE))

    order = _order(order.orderid)
    assert (order.order_status, order.filled_quantity, order.pending_quantity) == ("open", 7, 3)
    assert _trades() == [(7, 101.0)]
    _assert_margin_consistent()


def test_a_new_replay_pass_can_take_the_same_recorded_book_again(market, monkeypatch):
    from sandbox import execution_engine

    market["set"](_book(asks=[(101, 7)]))
    for run_id in ("pass-1", "pass-2"):
        monkeypatch.setattr(execution_engine, "end_previous_pass", lambda run_id=run_id: run_id)
        monkeypatch.setattr(execution_engine, "of_this_pass", lambda *a: True)
        monkeypatch.setattr(execution_engine, "held_contract_refusal", lambda *a: None)

        assert _place(quantity=7).filled_quantity == 7


def test_a_square_off_with_no_usable_quote_rests_once_instead_of_being_replaced_every_sweep(
    market, monkeypatch
):
    from sandbox.squareoff_manager import SquareOffManager

    market["set"](None)
    _place(quantity=10)
    market["now"] = datetime(2026, 9, 22, 15, 16, tzinfo=IST)
    stale = {**QUOTE, "ltp": 80.0}  # outside its own day range: no recent print
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: stale)

    manager = SquareOffManager()
    manager._check_and_square_off()
    manager._check_and_square_off()

    exits = SandboxOrders.query.filter_by(user_id=USER, strategy="AUTO_SQUARE_OFF").all()
    assert [o.order_status for o in exits] == ["open"]
    assert _tick(_order(exits[0].orderid)).order_status == "complete"
    assert _position().quantity == 0
    _assert_margin_consistent()


def test_a_triggered_stop_market_that_finds_nothing_to_take_still_goes_out(market):
    """Another order took the bids: the stop is a market order now, whatever the price does next."""
    market["set"](None)
    _place(quantity=10)
    stop = _place("SELL", price_type="SL-M", quantity=10, trigger_price=95)
    market["set"](_book(asks=[(96, 50)]))  # nobody bidding

    stop = _tick(stop, ltp=94.0, bid=94.0)
    assert (stop.order_status, stop.filled_quantity) == ("open", 0)

    market["set"](_book(bids=[(97, 50)]))
    stop = _tick(stop, ltp=97.0, bid=97.0)  # back above the trigger

    assert stop.order_status == "complete"
    assert _position().quantity == 0
    _assert_margin_consistent()


def test_a_square_off_exit_that_cannot_fill_is_said_to_the_trader(market, monkeypatch):
    from sandbox.squareoff_manager import SquareOffManager
    from subscribers import socketio_subscriber
    from utils.event_bus import bus

    market["set"](None)
    _place(quantity=10)
    market["now"] = datetime(2026, 9, 22, 15, 16, tzinfo=IST)
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: {**QUOTE, "stale": True})
    published, said = [], []
    monkeypatch.setattr(bus, "publish", published.append)
    monkeypatch.setattr(socketio_subscriber.socketio, "emit", lambda name, data: said.append((name, data)))

    SquareOffManager().check_and_square_off()

    event = next(e for e in published if e.topic == "sandbox.auto_squareoff")
    socketio_subscriber.on_sandbox_auto_squareoff(event)
    notice = dict(said)["order_notification"]
    assert (notice["symbol"], notice["stays"]) == ("ZEEL", True)
    assert "still open" in notice["message"]
