"""An open mark-to-market loss is not spendable margin, and a short index option sold on its expiry day
carries SEBI's extra 2%."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from broker.stock_simulator.api import expiry_reference
from database.sandbox_db import (
    SandboxFunds,
    SandboxGTT,
    SandboxGTTLeg,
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


@pytest.fixture
def om(monkeypatch):
    init_db()
    info = SimpleNamespace(strike=24000.0, lotsize=LOT, contract_value=1.0)
    for module in (om_mod, fm_mod, ee):
        monkeypatch.setattr(module, "get_symbol_info", lambda s, e: info)
    _wipe()
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    yield manager
    _wipe()  # a GTT left active is quoted by every later test's engine


def _wipe():
    db_session.rollback()
    ids = db_session.query(SandboxGTT.gtt_id).filter_by(user_id=USER)
    SandboxGTTLeg.query.filter(SandboxGTTLeg.gtt_id.in_(ids)).delete(synchronize_session=False)
    for model in (SandboxGTT, SandboxOrders, SandboxPositions, SandboxFunds, SandboxTrades):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def _place(om, symbol, action, quantity, ltp):
    return om.place_order(
        {
            "symbol": symbol,
            "exchange": "NFO",
            "action": action,
            "quantity": quantity,
            "price_type": "MARKET",
            "product": "NRML",
        },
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
    "symbol, today, rate, extra",
    [
        ("NIFTY28MAR3024000CE", date(2030, 3, 28), "0.113", Decimal(24000 * LOT) / 50),
        ("NIFTY28MAR3024000CE", date(2030, 3, 27), "0.113", 0),
        ("NIFTY28MAR2424000CE", date(2024, 3, 28), "0.113", 0),  # before SEBI's 20 Nov 2024
        ("RELIANCE28MAR3024000CE", date(2030, 3, 28), "0.177", 0),  # index options only
    ],
)
def test_expiry_day_short_index_option_margin(om, monkeypatch, symbol, today, rate, extra):
    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda *a, **k: today)
    margin, _ = om.fund_manager.calculate_margin_required(symbol, "NFO", "NRML", LOT, 100, "SELL")
    premium = 100 * LOT
    assert margin == premium + Decimal(rate) * (24000 * LOT + premium) + extra
    bought, _ = om.fund_manager.calculate_margin_required(symbol, "NFO", "NRML", LOT, 100, "BUY")
    assert bought == 100 * LOT


def test_a_second_close_behind_a_waiting_one_needs_margin(om):
    """A MARKET close with no usable price yet (D671) is on its way to the position, so the next SELL is a new short."""
    assert _place(om, CE, "BUY", LOT, 100)[0]
    stale = {"ltp": 100, "high": 90, "low": 80}
    close = {
        "symbol": CE,
        "exchange": "NFO",
        "action": "SELL",
        "quantity": LOT,
        "price_type": "MARKET",
        "product": "NRML",
    }
    ok, body, _ = om.place_order(close, prefetched_quote=stale)
    assert (
        ok and SandboxOrders.query.filter_by(orderid=body["orderid"]).first().order_status == "open"
    )
    _set_cash(1000)
    ok, body, _ = om.place_order(close, prefetched_quote=stale)
    assert not ok and "Insufficient funds" in body["message"]
    # Modifying the waiting close itself still does not count it against itself.
    waiting = SandboxOrders.query.filter_by(user_id=USER, order_status="open").first()
    assert om._margin_to_block(CE, "NFO", "SELL", "NRML", LOT, 100, waiting.orderid) == (0, None)


@pytest.mark.parametrize("held, today", [("SELL", date(2030, 3, 27)), ("BUY", date(2030, 3, 28))])
def test_a_protective_gtt_exit_reserves_nothing(om, monkeypatch, held, today):
    """A losing short, or a long held on expiry day: the stop that only closes it is never refused (D677)."""
    from sandbox import gtt_manager as gtt_mod

    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda *a, **k: today)
    monkeypatch.setattr(gtt_mod, "end_previous_pass", lambda: None)
    monkeypatch.setattr(gtt_mod, "expired_contract_refusal", lambda s, e: None)
    monkeypatch.setattr(gtt_mod, "held_contract_refusal", lambda *a: None)
    monkeypatch.setattr(gtt_mod, "_notify_websocket_engine", lambda g: None)
    assert _place(om, CE, held, LOT, 100)[0]
    _set_cash(60000)
    _mark(CE, Decimal("-45000"))
    gtts = gtt_mod.GTTManager(USER)
    stop = {
        "trigger_type": "SINGLE",
        "symbol": CE,
        "exchange": "NFO",
        "product": "NRML",
        "quantity": LOT,
        "action": "BUY" if held == "SELL" else "SELL",
        "pricetype": "MARKET",
        "triggerprice_tg" if held == "SELL" else "triggerprice_sl": 700 if held == "SELL" else 50,
    }
    ok, body, _ = gtts.place_gtt(dict(stop), 100)
    assert ok, body
    ok, body, _ = gtts.modify_gtt(body["trigger_id"], dict(stop))
    assert ok, body
