"""A modified resting order reserves the margin of its new size and price, like a freshly placed one."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from database.sandbox_db import SandboxFunds, SandboxOrders, SandboxPositions, db_session, init_db
from sandbox import fund_manager as fm_mod
from sandbox import order_manager as om_mod

LOT = 75
SYM = "NIFTY28MAR3024000CE"
USER = "modify-margin-user"


@pytest.fixture
def manager(monkeypatch):
    init_db()
    info = SimpleNamespace(strike=24000.0, lotsize=LOT, contract_value=1.0)
    monkeypatch.setattr(om_mod, "get_symbol_info", lambda s, e: info)
    monkeypatch.setattr(fm_mod, "get_symbol_info", lambda s, e: info)
    for model in (SandboxOrders, SandboxPositions, SandboxFunds):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    ok, body, _ = manager.place_order(
        {"symbol": SYM, "exchange": "NFO", "action": "BUY", "quantity": LOT, "price": 100,
         "price_type": "LIMIT", "product": "NRML"},
        prefetched_quote={"ltp": 150},  # not marketable: rests
    )
    assert ok, body
    return manager, body["orderid"]


def _state(orderid):
    db_session.expire_all()
    order = SandboxOrders.query.filter_by(orderid=orderid).first()
    funds = SandboxFunds.query.filter_by(user_id=USER).first()
    return order, funds.used_margin


def test_modify_up_and_down_moves_the_reserved_margin(manager):
    om, orderid = manager
    assert _state(orderid)[1] == Decimal(100 * LOT)
    assert om.modify_order(orderid, {"quantity": 4 * LOT, "price": 110})[0]
    order, used = _state(orderid)
    assert used == order.margin_blocked == Decimal(110 * 4 * LOT)
    assert om.modify_order(orderid, {"quantity": LOT})[0]
    order, used = _state(orderid)
    assert used == order.margin_blocked == Decimal(110 * LOT)


def test_modify_beyond_funds_is_refused_and_changes_nothing(manager):
    om, orderid = manager
    ok, body, code = om.modify_order(orderid, {"quantity": 100000 * LOT})
    assert not ok and code == 400, body
    order, used = _state(orderid)
    assert order.quantity == LOT and used == order.margin_blocked == Decimal(100 * LOT)


def test_modify_rejects_a_non_positive_quantity(manager):
    om, orderid = manager
    assert om.modify_order(orderid, {"quantity": -LOT})[2] == 400
