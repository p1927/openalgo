"""An expired position is booked once, however the sweep and a positionbook read overlap."""

import sqlite3
import threading
from decimal import Decimal

from database.sandbox_db import SandboxFunds, SandboxPositions, db_session, engine
from sandbox import position_manager as pm
from sandbox.fund_manager import FundManager

USER = "expiry-once-user"


def _wipe():
    for model in (SandboxPositions, SandboxFunds):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def test_a_stale_positionbook_read_does_not_settle_again():
    _wipe()
    try:
        funds = FundManager(USER)
        funds.initialize_funds()
        assert funds.block_margin(Decimal("1000"), "test")[0]
        db_session.add(SandboxPositions(
            user_id=USER, symbol="NIFTY24MAR2624000CE", exchange="NFO", product="NRML", quantity=10,
            average_price=Decimal("100"), ltp=Decimal("150"), margin_blocked=Decimal("500"),
            accumulated_realized_pnl=Decimal("0"),
        ))
        db_session.commit()
        stale = SandboxPositions.query.filter_by(user_id=USER).all()
        assert stale[0].quantity == 10

        def sweep():
            pm.cleanup_expired_contracts()
            db_session.remove()

        other = threading.Thread(target=sweep)
        other.start()
        other.join(timeout=10)
        pm.PositionManager(USER)._check_and_close_expired_positions(stale)

        db_session.remove()
        row = SandboxFunds.query.filter_by(user_id=USER).one()
        assert (row.used_margin, row.realized_pnl) == (Decimal("500"), Decimal("500"))
    finally:
        _wipe()


def test_the_settlement_close_is_read_without_the_write_lock(monkeypatch):
    """Reading it may go to the data vendors: meanwhile every other paper write must still go through."""
    wrote = []

    def slow_read(symbol):
        other = sqlite3.connect(engine.url.database, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")  # raises "database is locked" under a claim
            other.rollback()
            wrote.append(symbol)
        finally:
            other.close()
        return Decimal("130")

    monkeypatch.setattr(pm, "_simulator_index_intrinsic", slow_read)
    _wipe()
    try:
        FundManager(USER).initialize_funds()
        db_session.add(SandboxPositions(
            user_id=USER, symbol="NIFTY24MAR2624000CE", exchange="NFO", product="NRML", quantity=10,
            average_price=Decimal("100"), ltp=Decimal("150"), margin_blocked=Decimal("0"),
            accumulated_realized_pnl=Decimal("0"),
        ))
        db_session.commit()

        assert pm.settle_expired_position(SandboxPositions.query.filter_by(user_id=USER).one())

        assert wrote == ["NIFTY24MAR2624000CE"]
        assert SandboxFunds.query.filter_by(user_id=USER).one().realized_pnl == Decimal("300")  # (130-100) x 10
    finally:
        _wipe()
