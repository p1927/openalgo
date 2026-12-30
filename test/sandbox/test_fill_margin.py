"""used_margin follows the book through fills: resting orders keep their reservation, a fill reserves
for what it actually opens, and a position holding no margin still books its P&L."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
)
from sandbox import execution_engine as ee
from sandbox import fund_manager as fm_mod
from sandbox import order_manager as om_mod

LOT = 75
CE = "NIFTY28MAR3024000CE"
PE = "NIFTY28MAR3024000PE"
USER = "fill-margin-user"


def short_margin(price):
    """A 24000 NIFTY short over 9 months from expiry: premium + 22.7% of strike notional and premium."""
    premium = Decimal(price * LOT)
    return premium + Decimal("0.227") * (24000 * LOT + premium)


@pytest.fixture
def om(monkeypatch):
    init_db()
    info = SimpleNamespace(strike=24000.0, lotsize=LOT, contract_value=1.0)
    for module in (om_mod, fm_mod, ee):
        monkeypatch.setattr(module, "get_symbol_info", lambda s, e: info)
    for model in (SandboxOrders, SandboxPositions, SandboxFunds, SandboxTrades):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    return manager


def _place(om, symbol, action, quantity, price_type, ltp, price=None, trigger=None):
    ok, body, _ = om.place_order(
        {
            "symbol": symbol,
            "exchange": "NFO",
            "action": action,
            "quantity": quantity,
            "price": price,
            "trigger_price": trigger,
            "price_type": price_type,
            "product": "NRML",
        },
        prefetched_quote={"ltp": ltp},
    )
    assert ok, body
    return body["orderid"]


def _order(orderid):
    return SandboxOrders.query.filter_by(orderid=orderid).first()


def _tick(orderid, ltp):
    ee.ExecutionEngine()._process_order(_order(orderid), {"ltp": ltp})


def _funds():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).first()


def test_another_fill_keeps_a_resting_orders_margin(om):
    resting = _place(om, CE, "BUY", LOT, "LIMIT", 150, price=100)
    _place(om, PE, "BUY", LOT, "MARKET", 50)
    assert _funds().used_margin == Decimal(100 * LOT + 50 * LOT)
    _tick(resting, 100)
    assert _funds().used_margin == Decimal(100 * LOT + 50 * LOT)


def test_stop_and_target_both_filling_reserve_the_short_they_open(om):
    _place(om, CE, "BUY", LOT, "MARKET", 100)
    stop = _place(om, CE, "SELL", LOT, "SL-M", 100, trigger=80)
    target = _place(om, CE, "SELL", LOT, "LIMIT", 100, price=130)
    _tick(target, 130)
    _tick(stop, 80)
    assert _funds().used_margin == short_margin(80)


def test_a_fill_the_account_cannot_carry_is_rejected(om):
    _place(om, CE, "BUY", LOT, "MARKET", 100)
    stop = _place(om, CE, "SELL", LOT, "SL-M", 100, trigger=80)
    _place(om, CE, "SELL", LOT, "MARKET", 100)
    funds = _funds()
    funds.available_balance = Decimal("1000")
    db_session.commit()
    _tick(stop, 80)
    assert _order(stop).order_status == "rejected"
    assert _funds().used_margin == 0
    assert SandboxPositions.query.filter_by(user_id=USER, symbol=CE).first().quantity == 0


def test_a_reversal_holds_the_full_margin_of_the_new_side(om):
    _place(om, CE, "BUY", LOT, "MARKET", 100)
    _place(om, CE, "SELL", 2 * LOT, "MARKET", 100)
    assert _funds().used_margin == short_margin(100)


def test_closing_a_position_with_no_margin_still_books_its_pnl(om):
    _place(om, CE, "BUY", LOT, "MARKET", 100)
    funds = _funds()
    funds.used_margin = 0
    SandboxPositions.query.filter_by(user_id=USER, symbol=CE).first().margin_blocked = 0
    db_session.commit()
    _place(om, CE, "SELL", LOT, "MARKET", 120)
    assert _funds().realized_pnl == Decimal(20 * LOT)
