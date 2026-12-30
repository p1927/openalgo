"""Two orders on one paper position, two writers on one order, or a reset under resting orders."""

import threading
from decimal import Decimal

import pytest

from blueprints.sandbox import _wipe_sandbox_account
from database.sandbox_db import (
    SandboxFunds,
    SandboxGTT,
    SandboxGTTLeg,
    SandboxOrders,
    db_session,
    set_configs,
)
from sandbox import execution_engine, order_manager
from sandbox.fund_manager import FundManager
from sandbox.gtt_manager import GTTManager
from sandbox.order_manager import OrderManager
from test_depth_part_fill import (  # noqa: F401
    USER,
    _assert_margin_consistent,
    _funds,
    _order,
    _place,
    _position,
    _tick,
    market,
)


def test_a_second_resting_cnc_sell_of_the_same_shares_is_refused_at_the_fill(market):
    _place(quantity=10, product="CNC")
    target = _place("SELL", "LIMIT", 10, product="CNC", price=105.0)
    stop = _place("SELL", "SL-M", 10, product="CNC", trigger_price=95.0)

    assert _tick(target, ltp=106.0, bid=106.0).order_status == "complete"
    stop = _tick(stop, ltp=94.0, bid=94.0)

    assert stop.order_status == "rejected" and "Cannot sell" in stop.rejection_reason
    assert _position().quantity == 0
    _assert_margin_consistent()


@pytest.fixture
def leverage_3(market):
    set_configs({"equity_mis_leverage": "3"})
    yield
    set_configs({"equity_mis_leverage": "5"})


@pytest.mark.parametrize("stored", [None, 33.116666667])
def test_an_order_whose_margin_has_more_than_two_places_can_be_modified(leverage_3, stored):
    order = _place("BUY", "LIMIT", 1, price=99.35)
    if stored:  # a row an earlier build wrote unrounded
        db_session.query(SandboxOrders).filter_by(orderid=order.orderid).update(
            {"margin_blocked": stored}
        )
        db_session.commit()

    ok, response, _ = OrderManager(USER).modify_order(order.orderid, {"quantity": 2})

    assert ok, response
    assert _order(order.orderid).margin_blocked == Decimal("66.23")
    assert OrderManager(USER).cancel_order(order.orderid)[0]
    assert _funds().used_margin == 0


@pytest.mark.parametrize("quantity", [2, 20])
def test_a_cancel_releases_what_a_modify_that_raced_it_left_on_the_order(
    market, monkeypatch, quantity
):
    order = _place("BUY", "LIMIT", 10, price=95.0)
    other = _place("BUY", "LIMIT", 10, price=96.0)
    real_update, modified = order_manager.update, []

    def modify_first(model):
        """Another request's modify lands between the cancel's read and its write."""
        if not modified:
            modified.append(None)
            thread = threading.Thread(
                target=lambda: modified.append(
                    OrderManager(USER).modify_order(order.orderid, {"quantity": quantity})
                )
            )
            thread.start()
            thread.join()
        return real_update(model)

    monkeypatch.setattr(order_manager, "update", modify_first)
    ok, response, _ = OrderManager(USER).cancel_order(order.orderid)

    assert ok and modified[1][0], (response, modified)
    assert _order(order.orderid).order_status == "cancelled"
    assert _funds().used_margin == _order(other.orderid).margin_blocked


def test_the_scheduled_reset_leaves_nothing_resting_on_the_margin_it_dropped(market):
    order = _place("BUY", "LIMIT", 10, price=95.0)
    ok, response, _ = GTTManager(USER).place_gtt(
        {
            "trigger_type": "single",
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": "BUY",
            "product": "CNC",
            "quantity": 5,
            "triggerprice_sl": 90.0,
            "stoploss": 90.0,
            "pricetype": "LIMIT",
        },
        last_price=100.0,
    )
    assert ok, response

    FundManager(USER)._reset_funds(SandboxFunds.query.filter_by(user_id=USER).one())

    assert _order(order.orderid).order_status == "cancelled"
    assert not SandboxGTT.query.filter_by(user_id=USER, gtt_status="active").count()
    assert _funds().used_margin == 0
    assert _funds().available_balance == _funds().total_capital


def test_the_manual_reset_leaves_no_gtt_behind(market):
    ok, response, _ = GTTManager(USER).place_gtt(
        {
            "trigger_type": "single",
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": "BUY",
            "product": "CNC",
            "quantity": 5,
            "triggerprice_sl": 90.0,
            "stoploss": 90.0,
            "pricetype": "LIMIT",
        },
        last_price=100.0,
    )
    assert ok, response

    _wipe_sandbox_account(USER, "10000000.00")

    assert not SandboxGTT.query.filter_by(user_id=USER).count()
    assert not SandboxGTTLeg.query.filter_by(gtt_id=response["trigger_id"]).count()


def test_a_rejection_does_not_release_margin_a_racing_modify_moved(market, monkeypatch):
    order = _place("BUY", "LIMIT", 10, price=95.0)
    other = _place("BUY", "LIMIT", 10, price=96.0)
    real_update, modified = execution_engine.update, []

    def modify_first(model):
        """Another request's modify lands between the rejection's read and its write."""
        if not modified:
            thread = threading.Thread(
                target=lambda: modified.append(
                    OrderManager(USER).modify_order(order.orderid, {"quantity": 2})
                )
            )
            thread.start()
            thread.join()
        return real_update(model)

    monkeypatch.setattr(execution_engine, "update", modify_first)
    execution_engine.ExecutionEngine()._reject_unfunded(_order(order.orderid), "unfunded")

    assert modified[0][0], modified
    assert _order(order.orderid).order_status == "open"  # the next price decides again
    assert _funds().used_margin == (
        _order(order.orderid).margin_blocked + _order(other.orderid).margin_blocked
    )
