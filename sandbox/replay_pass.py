"""What a replay the user started may touch in the sandbox (stock_simulator only; Trade D-row
"replay owns only what it created").

Every order, GTT and position carries ``replay_run_id``: the simulator's run id
(``(window, epoch)``, ADD stock_simulator) when an **explicit** replay created it, else NULL.
Live market time and the automatic market-closed fallback replay both leave it NULL, and a NULL
row is the user's: it is never cancelled or sold here.

- ``end_previous_pass()`` cancels resting orders and GTTs, and closes positions, whose stamp is
  not the explicit run now replaying (wrap, re-arm, disarm, fallback, market open alike). Closed
  at the last price the sandbox saw; the flat row stays so books show the close.
- While an explicit replay runs, the user's rows are not filled, triggered, squared off or
  repriced by it (``of_this_pass``), and it may not trade a contract the user holds
  (``held_contract_refusal``).
- Holdings carry no stamp: T+1 settlement never moves a stamped position into them.

Called by everything that places, fills, reads or squares off the book.

# ponytail: "last price" is the row's ltp (the last fill or MTM read), not the tape's close of the
# ending pass; read the tape at that instant if the difference ever matters.
"""

from __future__ import annotations

import threading
from decimal import Decimal

from database.sandbox_db import (
    SandboxGTT,
    SandboxGTTLeg,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    db_session,
)
from utils.logging import get_logger
from utils.stock_simulator_session import forces_sandbox_routing

logger = get_logger(__name__)

_lock = threading.Lock()


def _current_run_id() -> str | None:
    """The run id of the explicit replay; None in live, in the market-closed fallback, with the
    replay stopped, or when the simulator is not the broker. Raises when it cannot be asked: an
    order of unknown pass must not fill."""
    if not forces_sandbox_routing():
        return None
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.integration import simulator_status
    from trade_integrations.stock_simulator.sim_runs import simulation_run_id

    status = simulator_status()
    if status.get("reason") != "explicit":
        return None
    run_id = simulation_run_id(status)
    if not run_id:
        raise RuntimeError("an explicit replay reports no run id")
    return run_id


def of_this_pass(row, run_id: str | None) -> bool:
    """May the market at ``run_id`` fill, square off or reprice this order or position?"""
    return run_id is None or row.replay_run_id == run_id


def of_current_pass(row) -> bool:
    return of_this_pass(row, _current_run_id())


def held_contract_refusal(user_id: str, symbol: str, exchange: str) -> str | None:
    """Why a replay may not trade this contract: the user holds it from outside the replay."""
    contract = {"user_id": user_id, "symbol": symbol, "exchange": exchange}
    held = (
        SandboxPositions.query.filter_by(**contract, replay_run_id=None)
        .filter(SandboxPositions.quantity != 0)
        .first()
        or SandboxHoldings.query.filter_by(**contract).filter(SandboxHoldings.quantity != 0).first()
    )
    if held is None:
        return None
    return (
        f"You already hold {symbol} from outside this replay, so the replay cannot trade it. "
        "Trade it after the replay ends, or replay with a contract you do not hold."
    )


def _stale(model, run_id, criterion):
    query = model.query.filter(model.replay_run_id.isnot(None), criterion)
    if run_id is not None:
        query = query.filter(model.replay_run_id != run_id)
    return query.all()


def _stale_rows(run_id):
    return (
        _stale(SandboxOrders, run_id, SandboxOrders.order_status.in_(["open", "trigger pending"])),
        _stale(SandboxGTT, run_id, SandboxGTT.gtt_status == "active"),
        _stale(SandboxPositions, run_id, SandboxPositions.quantity != 0),
    )


def gtt_stamp(leg_id: int) -> str | None:
    """A GTT's child order belongs to whoever placed the GTT, not to whoever is watching."""
    return (
        db_session.query(SandboxGTT.replay_run_id)
        .join(SandboxGTTLeg, SandboxGTTLeg.gtt_id == SandboxGTT.gtt_id)
        .filter(SandboxGTTLeg.id == leg_id)
        .scalar()
    )


def end_previous_pass() -> str | None:
    """Cancel and close what an explicit replay pass other than the current one left behind.
    Returns the current explicit run id (None when no explicit replay is running)."""
    run_id = _current_run_id()
    if not any(_stale_rows(run_id)):
        return run_id

    from sandbox.execution_engine import ExecutionEngine
    from sandbox.fund_manager import FundManager

    # Position lock first: a fill already holds it when it calls here. The funds lock, as at expiry
    # settlement, is held until each closed row is committed with the margin it releases.
    with ExecutionEngine._position_lock, FundManager._lock, _lock:
        run_id = _current_run_id()  # asked again under the locks: another caller may have moved on
        orders, gtts, positions = _stale_rows(run_id)
        _cancel_resting(orders, gtts)
        for position in positions:
            _close(position)
    return run_id


def _cancel_resting(orders, gtts) -> None:
    from sandbox.gtt_manager import GTTManager
    from sandbox.order_manager import OrderManager

    logger.info(f"Replay pass ended: cancelling {len(orders)} resting orders and {len(gtts)} GTTs")
    cancels = [(OrderManager(o.user_id).cancel_order, o.orderid) for o in orders]
    cancels += [(GTTManager(g.user_id).cancel_gtt, g.gtt_id) for g in gtts]
    for cancel, item_id in cancels:
        ok, response, _status = cancel(item_id)
        if not ok:
            # The row stays stale: the next call retries, and nothing fills meanwhile.
            raise RuntimeError(f"could not cancel {item_id} of the ended pass: {response}")


def _close(position) -> None:
    """Close one replay position, booking its P&L into the funds; the flat row stays."""
    from sandbox.position_manager import (
        PositionManager,
        _notify_position_feed_closed,
        claim_position_for_settlement,
        close_position_row,
    )

    db_session.refresh(position)
    if not position.quantity:
        return
    if not claim_position_for_settlement(position, position.quantity):
        db_session.rollback()
        return  # settled or changed elsewhere; still stale, so the next call looks again
    before = position.accumulated_realized_pnl or Decimal("0")
    close_position_row(position, position.ltp or position.average_price, "replay pass ended")
    position.today_realized_pnl = (position.today_realized_pnl or Decimal("0")) + (
        position.accumulated_realized_pnl - before
    )
    feed = (position.user_id, position.symbol, position.exchange)
    db_session.commit()

    open_rows = SandboxPositions.query.filter_by(user_id=feed[0]).filter(
        SandboxPositions.quantity != 0
    )
    PositionManager(feed[0]).fund_manager.update_unrealized_pnl(
        sum((p.pnl or Decimal("0") for p in open_rows), Decimal("0"))
    )
    if not open_rows.filter_by(symbol=feed[1], exchange=feed[2]).count():
        _notify_position_feed_closed(*feed)
