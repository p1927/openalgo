"""Margin reserved by a placement in progress survives a concurrent reconcile."""

import threading
from decimal import Decimal

from database.sandbox_db import SandboxFunds, SandboxOrders, db_session
from sandbox.fund_manager import reconcile_margin
from sandbox.order_manager import OrderManager

USER = "reconcile-race-user"


def _wipe():
    for model in (SandboxOrders, SandboxFunds):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def test_reconcile_between_block_and_order_row_keeps_the_margin(monkeypatch):
    _wipe()
    manager = OrderManager(USER)

    def reconcile():
        reconcile_margin(USER, auto_fix=True)
        db_session.remove()

    other = threading.Thread(target=reconcile)
    make_id = manager._generate_order_id

    def between_block_and_commit():
        other.start()
        other.join(timeout=1)  # returns early only if reconcile was not held off
        return make_id()

    monkeypatch.setattr(manager, "_generate_order_id", between_block_and_commit)
    try:
        ok, response, _ = manager.place_order(
            {"symbol": "ZEEL", "exchange": "NSE", "action": "BUY", "quantity": 10,
             "price": 100, "price_type": "LIMIT", "product": "CNC"},
            prefetched_quote={"ltp": 120},
        )
        other.join(timeout=10)
        assert ok, response
        db_session.remove()
        order = SandboxOrders.query.filter_by(user_id=USER).one()
        funds = SandboxFunds.query.filter_by(user_id=USER).one()
        assert order.margin_blocked > Decimal("0")
        assert funds.used_margin == order.margin_blocked
    finally:
        _wipe()
