"""End the legs of a Sandbox run whose positions the sandbox closed with no order (Trade D632).

The end of an explicit replay (``sandbox/replay_pass.py``) and expiry settlement
(``sandbox/position_manager.py``) close positions without an order, so no fill reaches the run:
it would keep the leg open, and its next stop or square-off would open a new position the other
way, or be refused for an expired contract and never end. Each such leg gets an exit row and its
fill here, at the price the sandbox closed it, through the same path a broker's order update takes.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from database import strategy_module_db as store
from database.sandbox_db import SandboxOrders, SandboxPositions
from services.strategy_module import order_dispatch, order_events, state
from utils.logging import get_logger

logger = get_logger(__name__)

KIND = "exit_replay_end"


def end_gone_legs(run_id: int) -> None:
    """Catch a run up before it decides on an exit or an entry. Never raises."""
    from sandbox.replay_pass import end_previous_pass

    run = store.get_run(run_id)
    if run is None or run.mode != "sandbox":
        return  # a Live run's legs are at its broker, never in the sandbox
    try:
        current = end_previous_pass()
    except Exception:
        # The order that follows asks again and is refused if the pass cannot be read.
        logger.exception("Could not read the replay before acting on run %s", run_id)
        return
    settle(current, [run_id])


def settle(current_pass: str | None, run_ids: list[int] | None = None) -> None:
    """End every leg opened by an explicit replay other than ``current_pass``. Never raises."""
    for run_id in state.active_run_ids() if run_ids is None else run_ids:
        try:
            _settle_run(run_id, current_pass)
        except Exception:
            logger.exception("Could not end the replayed legs of run %s", run_id)


def end_expired(user_id: str, symbol: str, exchange: str, product: str, price: float) -> None:
    """End every leg on a position expiry settlement has just closed at ``price``. Never raises."""
    for run_id in state.active_run_ids():
        try:
            for leg, owner, superseded in _held(run_id):
                if (leg["symbol"], leg["exchange"]) != (symbol, exchange):
                    continue
                entry = _sandbox_order(owner.get("entry_order_id"))
                if entry is None or (entry.user_id, entry.product) != (user_id, product):
                    continue
                why = "was settled when its contract expired"
                close_without_order(
                    run_id, leg, owner, superseded, entry.product, price, "exit_expiry", why
                )
        except Exception:
            logger.exception("Could not end the expired legs of run %s", run_id)


def _held(run_id: int) -> Iterator[tuple[dict[str, Any], dict[str, Any], bool]]:
    """``(leg, owner, superseded)`` for every position a running Sandbox run holds."""
    run = store.get_run(run_id)
    if run is None or run.stopped_at is not None or run.mode != "sandbox":
        return  # a Live run's legs are at its broker, never in the sandbox
    snapshot = state.get_run_state(run_id) or {}
    for leg in list((snapshot.get("legs") or {}).values()):
        # The outgoing side of a flip first: it is the older position.
        if leg.get("superseded"):
            yield leg, leg["superseded"], True
        if leg.get("status") == "open" and leg.get("entry_status") == "complete":
            yield leg, leg, False


def _settle_run(run_id: int, current_pass: str | None) -> None:
    for leg, owner, superseded in _held(run_id):
        _end(run_id, leg, owner, superseded, current_pass)


def _sandbox_order(row_id: Any) -> SandboxOrders | None:
    row = store.get_order(row_id) if row_id is not None else None
    if row is None or not row.broker_order_id:
        return None
    return SandboxOrders.query.filter_by(orderid=str(row.broker_order_id)).first()


def _end(
    run_id: int,
    leg: dict[str, Any],
    owner: dict[str, Any],
    superseded: bool,
    current_pass: str | None,
) -> None:
    """End one position of a leg if the pass that opened it is over."""
    from sandbox.replay_pass import is_explicit

    entry = _sandbox_order(owner.get("entry_order_id"))
    if entry is None or not is_explicit(entry.replay_run_id):
        return
    stamp = entry.replay_run_id
    if stamp == current_pass:
        return
    position = SandboxPositions.query.filter_by(
        user_id=entry.user_id, symbol=leg["symbol"], exchange=leg["exchange"], product=entry.product
    ).first()
    if position is not None and position.quantity and position.replay_run_id == stamp:
        return  # not closed yet; the next end_previous_pass() closes it
    price = float(position.ltp) if position is not None and position.ltp else 0.0
    why = "was closed when its replay ended"
    close_without_order(run_id, leg, owner, superseded, entry.product, price, KIND, why)


def close_without_order(
    run_id: int,
    leg: dict[str, Any],
    owner: dict[str, Any],
    superseded: bool,
    product: str,
    price: float,
    kind: str,
    why: str,
) -> None:
    """Record the exit of one position of a leg that was closed with no order of this run."""
    leg_id = leg["leg_id"]
    position_ref = owner.get("position_ref")

    in_flight = owner.get("exit_order_id")
    if in_flight is not None:
        working = _sandbox_order(in_flight)
        if working is None or working.order_status != "cancelled":
            return  # it filled, or is still resting: its own update settles the leg
        # The replay's end cancelled it, and that update may not have arrived yet.
        store.fold_order_broker_frame(
            in_flight,
            status="cancelled",
            avg_fill_price=None,
            filled_qty=None,
            reject_reason="Its position was closed without an order",
        )
        state.release_order_exit(run_id, leg_id, in_flight, position_ref)

    if superseded:
        claim = state.claim_superseded_exit(run_id, leg_id, owner["position"])
    else:
        claim = state.claim_leg_exit(run_id, leg_id, kind)
    if claim is None:
        return  # another thread is ending or exiting it
    token = claim["claim_token"] if superseded else claim["exit_claim_token"]
    quantity = int(owner["qty"])
    action = order_dispatch.exit_action(owner["position"])
    # As the Trade Book names these closes.
    prefix = "EXPIRY" if kind == "exit_expiry" else "REPLAYEND"
    broker_order_id = f"{prefix}-{run_id}-{state.new_position_ref()}"
    row = store.record_order(
        run_id,
        leg_id,
        kind,
        {
            "symbol": leg["symbol"],
            "exchange": leg["exchange"],
            "action": action,
            "qty": quantity,
            "product": product,
            "broker_order_id": broker_order_id,
            "position_ref": position_ref,
        },
    )
    if row is None:
        release = state.release_superseded_exit if superseded else state.release_leg_exit
        release(run_id, leg_id, token)
        return  # the next action of this run tries again
    row_id = row.id
    if superseded:
        bound = state.bind_superseded_exit(run_id, leg_id, token, row_id)
    else:
        bound = state.bind_live_exit(run_id, leg_id, token, row_id, position_ref)
    if not bound:
        store.update_order(row_id, status="rejected", reject_reason="The position changed")
        return

    strategy_id = int(store.get_run(run_id).strategy_id)
    strategy = store.get_strategy_unscoped(strategy_id)
    store.record_event(
        strategy_id,
        strategy.user_id,
        "leg_exit_placed",
        f"The {leg['symbol']} position of leg {leg_id} {why}. No order was sent.",
        run_id=run_id,
        leg_id=leg_id,
    )
    order_events.apply_order_snapshot(
        broker_order_id,
        {"status": "complete", "filled_quantity": quantity, "average_price": price},
    )
