"""A resting order of an earlier replay pass is cancelled, not filled, in the next one."""

import threading
from datetime import date
from decimal import Decimal

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from sandbox import replay_pass
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.holdings_manager import HoldingsManager
from sandbox.position_manager import PositionManager

USER = "replay-pass-user"


def _wipe():
    for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions, SandboxHoldings):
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


def _position(product, quantity, avg, ltp, margin, symbol="ZEEL"):
    db_session.add(
        SandboxPositions(
            user_id=USER, symbol=symbol, exchange="NSE", product=product, quantity=quantity,
            average_price=Decimal(avg), ltp=Decimal(ltp), margin_blocked=Decimal(margin),
        )
    )
    db_session.commit()


def _funds():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).first()


def test_position_of_an_earlier_pass_is_closed_at_its_last_price(run_id):
    funds = FundManager(USER)
    funds.initialize_funds()
    capital = _funds().available_balance
    assert funds.block_margin(Decimal("2000"), "test")[0]
    _position("NRML", 10, "200", "210", "2000")

    run_id[0] = "sim_a_e2"
    ok, response, _status = PositionManager(USER).get_open_positions(update_mtm=False)

    assert ok and response["data"] == []
    assert SandboxPositions.query.filter_by(user_id=USER).count() == 0
    after = _funds()
    assert after.used_margin == 0
    assert after.realized_pnl == Decimal("100")
    assert after.available_balance == capital + Decimal("100")


def test_holdings_and_unsettled_cnc_of_an_earlier_pass_are_sold(run_id):
    funds = FundManager(USER)
    funds.initialize_funds()
    capital = _funds().available_balance
    # 10 bought at 100 and already a holding (cash spent), 4 of them sold at 120, not yet settled
    funds_row = _funds()
    funds_row.available_balance = capital - Decimal("1000")
    db_session.add(
        SandboxHoldings(
            user_id=USER, symbol="ZEEL", exchange="NSE", quantity=10, average_price=Decimal("100"),
            ltp=Decimal("130"), settlement_date=date(2026, 1, 1),
        )
    )
    db_session.commit()
    _position("CNC", -4, "120", "130", "0")

    run_id[0] = "sim_a_e2"
    ok, response, _status = HoldingsManager(USER).get_holdings(update_mtm=False)

    assert ok and response["data"]["holdings"] == []
    assert SandboxPositions.query.filter_by(user_id=USER).count() == 0
    # 4 x 120 sold in the pass, the other 6 at the last price 130
    assert _funds().available_balance == capital - Decimal("1000") + Decimal("480") + Decimal("780")
    assert _funds().realized_pnl == Decimal("180")


def test_the_closed_book_is_committed_under_the_funds_lock(run_id, monkeypatch):
    """Released margin and the closed row land together, as at expiry settlement: no other funds
    writer may read the row between the release and the commit."""
    FundManager(USER).initialize_funds()
    assert FundManager(USER).block_margin(Decimal("2000"), "test")[0]
    _position("NRML", 10, "200", "210", "2000")

    free = []
    real_commit = db_session.commit

    def commit():
        if any(isinstance(row, SandboxPositions) for row in db_session.deleted):

            def probe():
                got = FundManager._lock.acquire(blocking=False)
                free.append(got)
                if got:
                    FundManager._lock.release()

            thread = threading.Thread(target=probe)
            thread.start()
            thread.join()
        real_commit()

    monkeypatch.setattr(db_session, "commit", commit)
    run_id[0] = "sim_a_e2"
    replay_pass.end_previous_pass()

    assert free == [False]
