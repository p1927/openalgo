"""An expired position is booked once, however the sweep and a positionbook read overlap."""

import threading
from decimal import Decimal

from database.sandbox_db import SandboxFunds, SandboxPositions, db_session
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
