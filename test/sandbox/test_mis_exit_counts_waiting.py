"""After the MIS square-off time the exits already waiting count against what is held, at placement
and at modification, so two of them can never open the reverse position."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from broker.stock_simulator.api import expiry_reference
from database.sandbox_db import SandboxFunds, SandboxOrders, SandboxPositions, db_session, init_db
from sandbox import fund_manager as fm_mod
from sandbox import order_manager as om_mod
from sandbox import squareoff_manager

LOT = 75
SYM = "NIFTY28MAR3024000CE"
USER = "mis-waiting-exit-user"


@pytest.fixture
def manager(monkeypatch):
    """Long four lots in MIS, after the square-off time."""
    init_db()
    info = SimpleNamespace(strike=24000.0, lotsize=LOT, contract_value=1.0)
    monkeypatch.setattr(om_mod, "get_symbol_info", lambda s, e: info)
    monkeypatch.setattr(fm_mod, "get_symbol_info", lambda s, e: info)
    _clear()
    db_session.add(SandboxPositions(
        user_id=USER, symbol=SYM, exchange="NFO", product="MIS", quantity=4 * LOT, average_price=100,
    ))
    db_session.commit()
    monkeypatch.setattr(expiry_reference, "expiry_reference_now", lambda *a: datetime(2030, 3, 4, 15, 20))
    monkeypatch.setattr(
        squareoff_manager, "SquareOffManager",
        lambda: SimpleNamespace(cutoff=lambda exchange, day: datetime(2030, 3, 4, 15, 15).time()),
    )
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    yield manager
    _clear()  # the suite shares one database: a left position would be squared off by other tests


def _clear():
    db_session.rollback()
    for model in (SandboxOrders, SandboxPositions, SandboxFunds):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def _sell(manager, lots):
    return manager.place_order(
        {"symbol": SYM, "exchange": "NFO", "action": "SELL", "quantity": lots * LOT, "price": 200,
         "price_type": "LIMIT", "product": "MIS"},
        prefetched_quote={"ltp": 150},  # not marketable: rests
    )


def test_a_second_exit_counts_the_one_still_waiting(manager):
    ok, body, _ = _sell(manager, 3)
    assert ok, body

    refused, body, _ = _sell(manager, 2)
    assert not refused and "square-off time" in body["message"]

    ok, body, _ = _sell(manager, 1)
    assert ok, body


def test_a_waiting_exit_cannot_be_modified_past_the_position(manager):
    ok, body, _ = _sell(manager, 3)
    assert ok, body
    assert _sell(manager, 1)[0]

    ok, body_, _ = manager.modify_order(body["orderid"], {"quantity": 4 * LOT})
    assert not ok and "square-off time" in body_["message"]

    assert manager.modify_order(body["orderid"], {"quantity": 2 * LOT})[0]
