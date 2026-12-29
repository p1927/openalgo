"""An open mark-to-market loss is not spendable margin, and a short index option sold on its expiry day
carries SEBI's extra 2%."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from broker.stock_simulator.api import expiry_reference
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
USER = "open-loss-user"
SHORT_MARGIN = Decimal(24000 * LOT) / 16  # 112500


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


def _place(om, symbol, action, quantity, ltp):
    return om.place_order(
        {"symbol": symbol, "exchange": "NFO", "action": action, "quantity": quantity,
         "price_type": "MARKET", "product": "NRML"},
        prefetched_quote={"ltp": ltp},
    )


def _mark(symbol, pnl):
    SandboxPositions.query.filter_by(user_id=USER, symbol=symbol).first().pnl = pnl
    db_session.commit()


def _set_cash(amount):
    SandboxFunds.query.filter_by(user_id=USER).first().available_balance = Decimal(amount)
    db_session.commit()


def test_an_open_short_loss_is_not_spendable(om):
    assert _place(om, CE, "SELL", LOT, 100)[0]
    _set_cash(50000)
    _mark(CE, Decimal("-45000"))
    ok, body, _ = _place(om, PE, "BUY", LOT, 100)  # 7500 premium, 5000 free
    assert not ok and "Insufficient funds" in body["message"]
    assert om.fund_manager.stage_margin_delta(7500)[0] is False  # the GTT path
    db_session.rollback()
    assert _place(om, CE, "BUY", LOT, 700)[0]  # the exit needs no margin


def test_a_hedge_profit_offsets_but_never_adds_headroom(om):
    assert _place(om, PE, "BUY", LOT, 100)[0]
    assert _place(om, CE, "SELL", LOT, 100)[0]
    _set_cash(10000)
    _mark(CE, Decimal("-45000"))
    _mark(PE, Decimal("50000"))
    assert om.fund_manager.check_margin_available(Decimal(10000))[0]
    assert not om.fund_manager.check_margin_available(Decimal(10001))[0]


def test_a_long_options_loss_is_already_paid_for(om):
    assert _place(om, PE, "BUY", LOT, 100)[0]
    _set_cash(10000)
    _mark(PE, Decimal("-7000"))
    assert om.fund_manager.check_margin_available(Decimal(10000))[0]


@pytest.mark.parametrize(
    "symbol, today, extra",
    [
        ("NIFTY28MAR3024000CE", date(2030, 3, 28), Decimal(24000 * LOT) / 50),
        ("NIFTY28MAR3024000CE", date(2030, 3, 27), 0),
        ("NIFTY28MAR2424000CE", date(2024, 3, 28), 0),  # before SEBI's 20 Nov 2024
        ("RELIANCE28MAR3024000CE", date(2030, 3, 28), 0),  # index options only
    ],
)
def test_expiry_day_short_index_option_margin(om, monkeypatch, symbol, today, extra):
    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda *a, **k: today)
    margin, _ = om.fund_manager.calculate_margin_required(symbol, "NFO", "NRML", LOT, 100, "SELL")
    assert margin == SHORT_MARGIN + extra
    bought, _ = om.fund_manager.calculate_margin_required(symbol, "NFO", "NRML", LOT, 100, "BUY")
    assert bought == 100 * LOT
