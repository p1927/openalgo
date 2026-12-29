"""The owner settles an order whose broker reply was lost (Trade D716).

Such a row stays "pending" with no broker order id and is never re-sent, so
only a person who has looked at the broker can close it. The broker stays the
authority: the facts applied are the ones its order book reports, through the
same fold a pushed order update takes.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from database import strategy_module_db as store
from services.strategy_module import broker_binding, order_dispatch, order_events, state
from utils.logging import get_logger

logger = get_logger(__name__)

#: A younger row may still be inside its dispatch call, which answers for itself.
MIN_AGE = timedelta(minutes=3)

OUTCOMES = ("filled", "not_sent")

_lock = threading.Lock()


def _refuse(message: str) -> dict[str, Any]:
    return {"ok": False, "error": message}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _same_contract(entry: dict[str, Any], row: Any) -> bool:
    return (
        _text(entry.get("symbol")).upper() == _text(row.symbol).upper()
        and _text(entry.get("exchange")).upper() == _text(row.exchange).upper()
        and _text(entry.get("action")).upper() == _text(row.action).upper()
    )


def _sliced_entry(
    book: list[dict[str, Any]], row: Any, ids: list[str]
) -> tuple[dict[str, Any] | None, str]:
    """One broker fact for an exit that went in freeze slices: their fills summed, at the average
    price. Refused until every slice is listed and done, so nothing still working is retried."""
    if len(set(ids)) != len(ids):
        return None, "An order id is listed twice"
    total = filled = 0
    notional = 0.0
    unpriced = False
    for order_id in ids:
        entry = next((e for e in book if _text(e.get("orderid")) == order_id), None)
        if entry is None:
            return None, f"The broker's order book does not list order {order_id}"
        owner = store.get_order_by_broker_id(order_id)
        if not _same_contract(entry, row) or (owner is not None and owner.id != row.id):
            return None, f"Order {order_id} is for a different contract, side or order row"
        status = order_events._normalise(entry.get("order_status"))
        if status not in order_events._FILLED | order_events._DEAD:
            return None, f"Order {order_id} is still working. Wait for it or cancel it first"
        quantity = order_events._whole_qty(entry.get("quantity")) or 0
        done = order_events._whole_qty(
            entry.get("filled_quantity", entry.get("filledqty"))
        ) or (quantity if status in order_events._FILLED else 0)
        price = order_events._usable_price(entry.get("average_price", entry.get("averageprice")))
        total += quantity
        filled += done
        notional += done * (price or 0)
        unpriced = unpriced or bool(done and price is None)
    if not 0 < total <= int(row.qty):
        return None, f"Those orders add up to {total}, not at most {int(row.qty)}"
    return {
        "orderid": ids[0],
        "quantity": int(row.qty),
        "order_status": "complete" if filled == int(row.qty) else "cancelled",
        "filled_quantity": filled,
        "average_price": notional / filled if filled and not unpriced else 0,
    }, ""


def _from_earlier_session(placed_at: datetime) -> bool:
    """Whether the order predates the broker's current order book."""
    from sandbox.session_boundary import IST, last_session_expiry_local

    start = last_session_expiry_local(os.getenv("SESSION_EXPIRY_TIME", "03:00"), datetime.now(IST))
    placed = placed_at.replace(tzinfo=UTC).astimezone(IST)
    return placed.replace(tzinfo=None) < start


def resolve(
    strategy_id: int,
    order_row_id: int,
    user_id: str,
    *,
    outcome: str,
    broker_order_id: str | None = None,
    average_price: float | None = None,
    confirm_earlier_day: bool = False,
) -> dict[str, Any]:
    """Settle one lost-reply row as at the broker ("filled") or never sent.

    ``filled`` needs the broker's order id; a book that lists it decides what
    actually happened (filled, still working or rejected). ``not_sent`` is
    refused while the book holds any order on the same contract and side that
    no strategy row owns. For an order older than the broker's book neither can
    be checked, so ``confirm_earlier_day`` states the owner read the contract
    note; ``filled`` then also needs the average price.
    """
    if outcome not in OUTCOMES:
        return _refuse(f"outcome must be one of: {', '.join(OUTCOMES)}")
    with _lock:
        row = store.get_order(order_row_id)
        run = store.get_run(row.run_id) if row is not None else None
        if run is None or run.strategy_id != strategy_id:
            return _refuse("That order does not belong to this strategy")
        if store.get_strategy(strategy_id, user_id) is None:
            return _refuse("Strategy not found")
        if run.stopped_at is not None:
            return _refuse("Run is not active")
        if row.status != "pending" or row.broker_order_id:
            return _refuse("Only a pending order with no broker order id can be resolved")
        if datetime.now(UTC).replace(tzinfo=None) - row.placed_at < MIN_AGE:
            return _refuse("This order may still be in flight. Try again in a few minutes")
        run_id, leg_id, mode = int(run.id), row.leg_id, str(run.mode)
        if state.get_run_state(run_id) is None:
            return _refuse("The run is not loaded yet. Try again in a moment")

        from services.strategy_module import engine

        api_key = engine._api_key_for(user_id)
        if not api_key:
            return _refuse("No API key is configured for this user")
        binding = (
            broker_binding.for_run(run_id, api_key=api_key, user_id=user_id)
            if mode == "live"
            else None
        )
        book, error = order_dispatch.fetch_order_book(mode=mode, api_key=api_key, binding=binding)
        if book is None:
            return _refuse(f"Could not check the broker's order book: {error}")
        earlier = _from_earlier_session(row.placed_at)
        if earlier and not confirm_earlier_day:
            return _refuse(
                "This order is from an earlier trading day, so the order book cannot show it. "
                "Check the contract note, then confirm"
            )

        if outcome == "not_sent":
            unowned = [
                _text(entry.get("orderid"))
                for entry in book
                if _same_contract(entry, row)
                and store.get_order_by_broker_id(_text(entry.get("orderid"))) is None
            ]
            if unowned:
                return _refuse(
                    "The broker holds an unmatched order on this contract: "
                    f"{', '.join(unowned)}. Resolve with its order id instead"
                )
            order_events.apply_not_sent(row, "Owner confirmed the order never reached the broker")
            after = store.get_order(order_row_id)
            if after is None or after.status != "rejected":
                return _refuse("Could not record the order as not sent")
            _record(strategy_id, user_id, run_id, leg_id, f"order row {order_row_id} was not sent")
            return {"ok": True, "status": after.status}

        order_id = _text(broker_order_id)
        if not order_id:
            return _refuse("The broker order id is required")
        ids = [part for part in (_text(p) for p in order_id.split(",")) if part]
        order_id = ids[0]
        slices = None
        if len(ids) > 1:
            slices, error = _sliced_entry(book, row, ids)
            if slices is None:
                return _refuse(error)
        entry = slices or next((e for e in book if _text(e.get("orderid")) == order_id), None)
        if entry is None:
            price = order_events._usable_price(average_price)
            if not earlier or price is None:
                return _refuse(f"The broker's order book does not list order {order_id}")
            entry = {"order_status": "complete", "average_price": price, "quantity": row.qty}
        elif slices is None:
            try:
                same_qty = int(float(entry.get("quantity"))) == int(row.qty)
            except (TypeError, ValueError):
                same_qty = False
            if not _same_contract(entry, row) or not same_qty:
                return _refuse(f"Order {order_id} is for a different contract, side or quantity")

        position_ref = row.position_ref
        is_entry = row.kind == "entry"
        bound = store.bind_order_acknowledgement(
            order_row_id,
            run_id,
            leg_id,
            broker_order_id=order_id,
            status="open",
            reject_reason=None,
        )
        if bound != "repaired":
            return _refuse(f"Order {order_id} already belongs to another order row")
        if is_entry:
            with state.run_state(run_id) as live:
                leg = live["legs"].get(str(leg_id)) if live else None
                if (
                    leg is not None
                    and leg.get("position_ref") == position_ref
                    and leg.get("entry_status") == "pending"
                ):
                    leg["entry_status"] = "open"
                    leg["status"] = "open"
        _record(
            strategy_id, user_id, run_id, leg_id, f"order row {order_row_id} is order {order_id}"
        )
        order_events.replay_for(order_id)
        order_events.apply_order_snapshot(order_id, entry)
        after = store.get_order(order_row_id)
        return {"ok": True, "status": after.status if after else "open"}


def _record(strategy_id: int, user_id: str, run_id: int, leg_id: int, what: str) -> None:
    store.record_event(
        strategy_id,
        user_id,
        "order_lost_reply_resolved",
        f"Owner resolved a lost reply: {what}",
        run_id=run_id,
        leg_id=leg_id,
        severity="warn",
    )
