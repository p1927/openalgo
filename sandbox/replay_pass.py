"""Orders resting from an earlier replay pass never fill in the next one (stock_simulator only).

A replay wrap or re-arm repeats the same simulated instants, so a resting order has no meaning in
the new pass: it would fill before the moment it was placed. The pass identity is the simulator's
own run id (``(window, epoch)``, ADD stock_simulator); the last one seen is kept in sandbox_config.
Called by everything that places or fills: ``place_order``, ``_execute_order``, the polling loop and
the GTT trigger claim.

Positions, holdings and trades are not touched (Trade backlog
2026-12-29-sandbox-orders-survive-replay-wrap).
"""

from __future__ import annotations

import threading

from database.sandbox_db import SandboxGTT, SandboxOrders, get_config, set_config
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
    """Cancel resting orders and GTTs, releasing their margin, once the replay pass has changed."""
    with _lock:
        run_id = _current_run_id()
        if run_id is None:
            return
        last = get_config(CONFIG_KEY)
        if last == run_id:
            return
        if last:
            _cancel_resting(last, run_id)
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
