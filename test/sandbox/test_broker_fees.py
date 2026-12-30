"""The two fees a broker takes off the ledger: MIS auto square-off and depository (DP)."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    set_configs,
)
from sandbox.charges import CHARGES_ENABLED_KEY
from sandbox.fund_manager import FundManager
from sandbox.order_manager import OrderManager
from sandbox.position_manager import PositionManager

USER = "broker-fee-user"
IST = timezone(timedelta(hours=5, minutes=30))
QUOTE = {"ltp": 100.0, "bid": 100.0, "ask": 100.0, "high": 110.0, "low": 90.0}


@pytest.fixture
def clock(monkeypatch):
    from broker.stock_simulator.api import expiry_reference
    from sandbox import depth_fill, execution_engine, squareoff_manager

    state = {"now": datetime(2026, 9, 22, 11, 0, tzinfo=IST)}
    for module in (expiry_reference, squareoff_manager):
        monkeypatch.setattr(module, "expiry_reference_now", lambda *a: state["now"])
    monkeypatch.setattr(execution_engine.ExecutionEngine, "_fetch_quote", lambda *a: QUOTE)
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: None)

    def wipe():
        for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions, SandboxHoldings):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()

    wipe()
    set_configs({CHARGES_ENABLED_KEY: "true"})  # conftest turns them off, and restores
    FundManager(USER).initialize_funds()
    yield state
    wipe()


def _place(action, quantity, product):
    ok, response, _ = OrderManager(USER).place_order(
        {
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": action,
            "quantity": quantity,
            "product": product,
            "price_type": "MARKET",
        },
        prefetched_quote=QUOTE,
    )
    assert ok, response
    return response["orderid"]


def _last_trade():
    db_session.expire_all()
    return SandboxTrades.query.filter_by(user_id=USER).order_by(SandboxTrades.id.desc()).first()


@pytest.mark.parametrize("hour, fee", [(11, Decimal("0")), (16, Decimal("50"))])
def test_only_the_square_off_pays_the_auto_square_off_fee(clock, hour, fee):
    _place("BUY", 10, "MIS")
    entry = _last_trade()
    clock["now"] = clock["now"].replace(hour=15 if fee else hour, minute=16 if fee else 0)

    ok, response, _ = PositionManager(USER).close_position("ZEEL", "NSE", "MIS")

    assert ok, response
    exit_ = _last_trade()
    # Rs 1000 of turnover: brokerage is 0.1% = Rs 1 on either leg
    assert entry.brokerage == Decimal("1.00")
    assert exit_.brokerage == Decimal("1.00") + fee
    assert exit_.gst - entry.gst == fee * Decimal("0.18")


def test_a_short_special_session_is_squared_off_before_its_close(clock, monkeypatch):
    from sandbox import squareoff_manager

    day = clock["now"].replace(hour=10, minute=0)
    window = {
        "is_special": True,
        "start_ms": day.timestamp() * 1000,
        "end_ms": day.replace(hour=12, minute=30).timestamp() * 1000,
    }
    monkeypatch.setattr(squareoff_manager, "get_effective_session_window", lambda *a: window)
    _place("BUY", 10, "MIS")
    clock["now"] = day.replace(hour=12, minute=20)  # before the configured 15:15

    ok, response, _ = PositionManager(USER).close_position("ZEEL", "NSE", "MIS")

    assert ok, response
    assert _last_trade().brokerage == Decimal("51.00")


def test_dp_fee_once_per_scrip_per_day_and_never_on_shares_bought_today(clock):
    db_session.add(
        SandboxHoldings(
            user_id=USER,
            symbol="ZEEL",
            exchange="NSE",
            quantity=20,
            average_price=Decimal("90"),
            ltp=Decimal("100"),
            settlement_date=date(2026, 9, 21),
        )
    )
    db_session.commit()
    _place("BUY", 5, "CNC")
    plain = _last_trade().brokerage  # a buy pays no DP

    _place("SELL", 5, "CNC")  # today's shares: nothing leaves the demat account
    assert _last_trade().brokerage == plain
    _place("SELL", 5, "CNC")  # the first sale out of the holding
    assert _last_trade().brokerage == plain + Decimal("13")
    _place("SELL", 5, "CNC")  # same scrip, same day
    assert _last_trade().brokerage == plain
