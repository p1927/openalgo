"""An earlier replay pass leaves nothing behind that could fill or be held in the next one
(stock_simulator only).

A replay wrap or re-arm repeats the same simulated instants, so a resting order would fill, and a
position would be held, before the moment it was placed or opened. The pass identity is the
simulator's own run id (``(window, epoch)``, ADD stock_simulator); the last one seen is kept in
sandbox_config. When it changes, resting orders and GTTs are cancelled and positions and holdings
are closed at the last price the sandbox saw for them; funds, realized P&L and the order and trade
history stay (D612). Called by everything that places, fills, reads or squares off the book.

# ponytail: "last price" is the row's ltp (the last fill or MTM read), not the tape's close of the
# ending pass; read the tape at that instant if the difference ever matters.
"""

from __future__ import annotations

import threading
from datetime import datetime

from database.sandbox_db import (
    SandboxGTT,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    db_session,
    get_config,
    set_config,
)
from utils.logging import get_logger
from utils.stock_simulator_session import forces_sandbox_routing

logger = get_logger(__name__)

CONFIG_KEY = "replay_run_id"
_lock = threading.Lock()


def _current_run_id() -> str | None:
    """None when the simulator is not replaying (or is not the broker). Raises when it cannot
    be asked: an order of unknown pass must not fill."""
    if not forces_sandbox_routing():
        return None
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.sim_runs import simulation_run_id

    return simulation_run_id()


def end_previous_pass() -> None:
    """Close out the earlier replay pass, if the pass has changed since the last call."""
    run_id = _current_run_id()
    if run_id is None or get_config(CONFIG_KEY) == run_id:
        return

    from sandbox.execution_engine import ExecutionEngine
    from sandbox.fund_manager import FundManager

    # Position lock first: a fill already holds it when it calls here. The funds lock, as at expiry
    # settlement, is held until each closed row is committed with the margin it releases.
    with ExecutionEngine._position_lock, FundManager._lock, _lock:
        last = get_config(CONFIG_KEY)
        if last == run_id:
            return
        if last:
            _cancel_resting(last, run_id)
            _close_book()
        if not set_config(CONFIG_KEY, run_id):
            raise RuntimeError(f"could not record replay pass {run_id}")


def _cancel_resting(last: str, run_id: str) -> None:
    from sandbox.gtt_manager import GTTManager
    from sandbox.order_manager import OrderManager

    orders = SandboxOrders.query.filter(
        SandboxOrders.order_status.in_(["open", "trigger pending"])
    ).all()
    gtts = SandboxGTT.query.filter(SandboxGTT.gtt_status == "active").all()
    logger.info(
        f"Replay pass changed {last} -> {run_id}: cancelling {len(orders)} resting orders "
        f"and {len(gtts)} GTTs"
    )
    cancels = [(OrderManager(o.user_id).cancel_order, o.orderid) for o in orders]
    cancels += [(GTTManager(g.user_id).cancel_gtt, g.gtt_id) for g in gtts]
    for cancel, item_id in cancels:
        ok, response, _status = cancel(item_id)
        if not ok:
            # Keep the old id: the next call retries, and nothing fills meanwhile.
            raise RuntimeError(f"could not cancel {item_id} of the earlier pass: {response}")


def _close_book() -> None:
    """Close every position and holding of the ended pass, booking its P&L into the funds."""
    from sandbox.holdings_manager import HoldingsManager
    from sandbox.position_manager import (
        PositionManager,
        _notify_position_feed_closed,
        close_position_row,
    )

    # Unsettled CNC first: a sell from holdings reduces the holding before the holding is sold.
    cnc = SandboxPositions.query.filter_by(product="CNC").with_entities(SandboxPositions.user_id)
    for (user_id,) in cnc.distinct().all():
        ok, message = HoldingsManager(user_id).process_t1_settlement(cutoff=datetime.max)
        if not ok:
            raise RuntimeError(f"could not settle CNC of the earlier pass: {message}")

    for position in SandboxPositions.query.all():
        positions = PositionManager(position.user_id)
        if position.quantity:
            close_position_row(position, position.ltp or position.average_price, "replay pass ended")
        feed = (position.user_id, position.symbol, position.exchange)
        db_session.delete(position)
        db_session.commit()
        positions.fund_manager.update_unrealized_pnl(0)
        _notify_position_feed_closed(*feed)

    for holding in SandboxHoldings.query.all():
        price = holding.ltp or holding.average_price
        ok, message = PositionManager(holding.user_id).fund_manager.credit_sale_proceeds(
            holding.quantity * price,
            f"replay pass ended: {holding.symbol}",
            realized_pnl=holding.quantity * (price - holding.average_price),
            commit=False,
        )
        if not ok:
            raise RuntimeError(f"could not sell holding {holding.symbol}: {message}")
        db_session.delete(holding)
        db_session.commit()
