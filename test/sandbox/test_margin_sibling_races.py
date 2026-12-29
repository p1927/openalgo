"""The other block-then-record and settle paths are held against concurrent funds writers too."""

import threading
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import text

from database import token_db
from database.sandbox_db import SandboxFunds, SandboxOrders, SandboxPositions, db_session
from sandbox import position_manager as pm
from sandbox.catch_up_processor import catch_up_mis_squareoff
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager, reconcile_margin
from sandbox.order_manager import OrderManager

USER = "sibling-race-user"


def _wipe():
    for model in (SandboxOrders, SandboxPositions, SandboxFunds):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def _in_thread(work):
    def run():
        work()
        db_session.remove()

    other = threading.Thread(target=run)
    other.start()
    other.join(timeout=1)  # returns early only if the work was not held off
    return other


def test_reconcile_during_the_fill_true_up_keeps_the_margin(monkeypatch):
    _wipe()
    try:
        FundManager(USER).initialize_funds()
        order = SandboxOrders(
            orderid="sibling-1", user_id=USER, symbol="ZEEL", exchange="NSE", action="BUY",
            quantity=10, price=Decimal("100"), price_type="LIMIT", product="CNC",
            order_status="open", filled_quantity=0, pending_quantity=10, margin_blocked=Decimal("1"),
        )
        db_session.add(order)
        db_session.commit()
        assert FundManager(USER).block_margin(Decimal("1"), "placed")[0]
        real_block = OrderManager._check_and_stage_margin
        other = []

        def block_then_reconcile(self, *args):
            result = real_block(self, *args)
            other.append(_in_thread(lambda: reconcile_margin(USER, auto_fix=True)))
            return result

        monkeypatch.setattr(OrderManager, "_check_and_stage_margin", block_then_reconcile)
        assert ExecutionEngine()._true_up_margin(order) is None
        db_session.commit()  # the true-up is staged; the fill's commit lands it
        other[0].join(timeout=10)

        db_session.remove()
        held = SandboxOrders.query.filter_by(orderid="sibling-1").one().margin_blocked
        assert held > 0
        assert SandboxFunds.query.filter_by(user_id=USER).one().used_margin == held
    finally:
        _wipe()


def test_catch_up_and_expiry_sweep_book_a_stale_mis_position_once(monkeypatch):
    _wipe()
    try:
        funds = FundManager(USER)
        funds.initialize_funds()
        assert funds.block_margin(Decimal("1000"), "test")[0]
        db_session.add(SandboxPositions(
            user_id=USER, symbol="NIFTY24MAR2624000CE", exchange="NFO", product="MIS", quantity=10,
            average_price=Decimal("100"), ltp=Decimal("150"), margin_blocked=Decimal("500"),
            accumulated_realized_pnl=Decimal("0"),
        ))
        db_session.commit()
        db_session.execute(
            text("UPDATE sandbox_positions SET updated_at = '2020-01-01' WHERE user_id = :u"),
            {"u": USER},
        )
        db_session.commit()
        real_info = token_db.get_symbol_info
        other = []

        def info_then_sweep(symbol, exchange):
            if not other and symbol == "NIFTY24MAR2624000CE":
                other.append(None)  # once: the sweep itself may ask for the symbol
                other[0] = _in_thread(pm.cleanup_expired_contracts)
            return real_info(symbol, exchange)

        monkeypatch.setattr(token_db, "get_symbol_info", info_then_sweep)
        catch_up_mis_squareoff()
        other[0].join(timeout=10)

        db_session.remove()
        row = SandboxFunds.query.filter_by(user_id=USER).one()
        assert (row.used_margin, row.realized_pnl) == (Decimal("500"), Decimal("500"))
    finally:
        _wipe()


def test_stale_mis_and_expiry_settle_through_the_one_funds_writer(monkeypatch):
    """No over-release, a previous day's P&L stays out of today's, and contract_value applies."""
    info = lambda s, e: SimpleNamespace(contract_value=0.1)
    monkeypatch.setattr(pm, "get_symbol_info", info)
    monkeypatch.setattr(token_db, "get_symbol_info", info)
    for settle in (catch_up_mis_squareoff, pm.cleanup_expired_contracts):
        _wipe()
        try:
            funds = FundManager(USER)
            funds.initialize_funds()
            assert funds.block_margin(Decimal("100"), "test")[0]
            before = SandboxFunds.query.filter_by(user_id=USER).one().available_balance
            db_session.add(SandboxPositions(
                user_id=USER, symbol="NIFTY24MAR2624000CE", exchange="NFO", product="MIS",
                quantity=10, average_price=Decimal("100"), ltp=Decimal("150"),
                margin_blocked=Decimal("500"), accumulated_realized_pnl=Decimal("0"),
            ))
            db_session.commit()
            db_session.execute(
                text("UPDATE sandbox_positions SET updated_at = '2020-01-01' WHERE user_id = :u"),
                {"u": USER},
            )
            db_session.commit()

            settle()

            db_session.remove()
            row = SandboxFunds.query.filter_by(user_id=USER).one()
            assert (row.used_margin, row.available_balance - before) == (100, 50)
            assert row.realized_pnl == 50
            assert row.today_realized_pnl == (0 if settle is catch_up_mis_squareoff else 50)
        finally:
            _wipe()
