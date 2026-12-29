"""A resting order of an earlier replay pass is cancelled, not filled, in the next one."""

from decimal import Decimal

import pytest

from database.sandbox_db import SandboxFunds, SandboxOrders, SandboxTrades, db_session
from sandbox import replay_pass
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager

USER = "replay-pass-user"


def _wipe():
    for model in (SandboxOrders, SandboxTrades, SandboxFunds):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


@pytest.fixture
def run_id(monkeypatch):
    current = ["sim_a_e1"]
    monkeypatch.setattr(replay_pass, "_current_run_id", lambda: current[0])
    _wipe()
    replay_pass.end_previous_pass()
    yield current
    _wipe()


def test_resting_order_does_not_fill_after_a_wrap(run_id):
    funds = FundManager(USER)
    funds.initialize_funds()
    assert funds.block_margin(Decimal("1000"), "test")[0]
    order = SandboxOrders(
        orderid="replay-pass-1", user_id=USER, symbol="ZEEL", exchange="NSE", action="BUY",
        quantity=10, price=Decimal("100"), price_type="LIMIT", product="MIS", order_status="open",
        filled_quantity=0, pending_quantity=10, margin_blocked=Decimal("1000"),
    )
    db_session.add(order)
    db_session.commit()

    run_id[0] = "sim_a_e2"
    ExecutionEngine()._execute_order(order, Decimal("100"))

    db_session.refresh(order)
    assert order.order_status == "cancelled"
    assert SandboxTrades.query.filter_by(orderid="replay-pass-1").count() == 0
    assert SandboxFunds.query.filter_by(user_id=USER).first().used_margin == 0
