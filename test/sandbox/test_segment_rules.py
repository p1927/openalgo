"""Paper refuses what a broker refuses at placement: a GTT whose product or lot its child order would be
refused for, and intraday (or a same-day CNC sale) on a trade-to-trade (BE / BZ) share."""

from datetime import datetime, timedelta, timezone

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxGTT,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from database.symbol import SymToken
from database.symbol import db_session as symbol_session
from database.token_db_enhanced import get_cache
from sandbox import depth_fill, price_bands
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.gtt_manager import GTTManager
from sandbox.order_manager import OrderManager

USER = "segment-rule-user"
IST = timezone(timedelta(hours=5, minutes=30))
T2T = "HFCL"
OPTION = "NIFTY29SEP2625000CE"
ROWS = [
    {"symbol": T2T, "brsymbol": "HFCL-BE", "exchange": "NSE", "token": "990001", "lotsize": 1},
    {"symbol": OPTION, "brsymbol": OPTION, "exchange": "NFO", "token": "990002", "lotsize": 75},
]


@pytest.fixture(autouse=True)
def market(monkeypatch):
    from broker.stock_simulator.api import expiry_reference

    monkeypatch.setattr(
        expiry_reference, "expiry_reference_now", lambda: datetime(2026, 9, 22, 11, 0, tzinfo=IST)
    )
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", lambda *a: {"ltp": 100.0, "bid": 99.0, "ask": 101.0})
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: None)

    def wipe():
        for gtt in SandboxGTT.query.filter_by(user_id=USER).all():
            db_session.delete(gtt)
        for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()
        for row in ROWS:
            SymToken.query.filter_by(symbol=row["symbol"], exchange=row["exchange"]).delete()
        symbol_session.commit()
        get_cache().clear_cache()
        depth_fill.reset()
        price_bands.reset()

    wipe()
    for row in ROWS:
        symbol_session.add(SymToken(tick_size=0.05, contract_value=1.0, **row))
    symbol_session.commit()
    FundManager(USER).initialize_funds()
    yield
    wipe()


def _order(symbol, action, product, quantity=10):
    return OrderManager(USER).place_order(
        {
            "symbol": symbol,
            "exchange": "NSE",
            "action": action,
            "quantity": quantity,
            "product": product,
            "price_type": "MARKET",
        }
    )


@pytest.mark.parametrize("action", ["BUY", "SELL"])
def test_no_intraday_in_a_trade_to_trade_share(action):
    ok, response, _ = _order(T2T, action, "MIS")
    assert not ok and "trade-to-trade" in response["message"]


def test_a_trade_to_trade_share_bought_today_cannot_be_sold_today():
    assert _order(T2T, "BUY", "CNC")[0]
    ok, response, _ = _order(T2T, "SELL", "CNC")
    assert not ok and "available" in response["message"].lower()


def test_an_ordinary_share_keeps_intraday_and_same_day_sale():
    assert _order("ZEEL", "BUY", "CNC")[0]
    assert _order("ZEEL", "SELL", "CNC")[0]
    assert _order("ZEEL", "SELL", "MIS")[0]


def _gtt(symbol, exchange, product, quantity):
    return {
        "trigger_type": "SINGLE",
        "symbol": symbol,
        "exchange": exchange,
        "action": "BUY",
        "product": product,
        "quantity": quantity,
        "pricetype": "LIMIT",
        "price": 90.0,
        "triggerprice_sl": 90.0,
    }


@pytest.mark.parametrize(
    "args,message",
    [
        (("ZEEL", "NSE", "NRML", 1), "NRML product not allowed"),
        ((OPTION, "NFO", "CNC", 75), "CNC product not allowed"),
        ((OPTION, "NFO", "NRML", 80), "multiples of lot size 75"),
    ],
)
def test_a_gtt_its_order_would_be_refused_for_is_refused_at_placement(args, message):
    ok, response, _ = GTTManager(USER).place_gtt(_gtt(*args), last_price=100)
    assert not ok and message in response["message"], response


def test_a_gtt_cannot_be_modified_to_a_part_lot():
    ok, response, _ = GTTManager(USER).place_gtt(_gtt(OPTION, "NFO", "NRML", 75), last_price=100)
    assert ok, response
    ok, response, _ = GTTManager(USER).modify_gtt(
        response["trigger_id"], _gtt(OPTION, "NFO", "NRML", 80), last_price=100
    )
    assert not ok and "lot size" in response["message"], response


def test_a_protective_gtt_on_shares_bought_today_reserves_nothing():
    # It fires on a later day, when the shares are delivered: a protective exit is never refused (D677)
    assert _order(T2T, "BUY", "CNC")[0]
    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    funds.available_balance = 0
    db_session.commit()
    stop = {**_gtt(T2T, "NSE", "CNC", 10), "action": "SELL"}
    ok, response, _ = GTTManager(USER).place_gtt(stop, last_price=100)
    assert ok, response
