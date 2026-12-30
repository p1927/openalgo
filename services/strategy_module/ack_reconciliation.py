"""Repair lost broker acknowledgements, and read the working orders of open runs."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from database import strategy_module_db as store
from services.strategy_module import broker_binding, order_dispatch, order_events
from utils.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AckRepairSummary:
    total: int = 0
    repaired: int = 0
    already_bound: int = 0
    unresolved: int = 0
    unresolved_exposure: int = 0
    working_broker_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OpenRunAckRepairSummary:
    examined: int = 0
    repaired: int = 0
    already_bound: int = 0
    unresolved: int = 0
    polled: int = 0
    folded: int = 0
    failed: int = 0


# The existing shared APScheduler job calls this module every five seconds.
# Page through ordinary open runs rather than scanning all of them or creating
# a timer/thread per run. APScheduler's max_instances=1 makes this cursor's
# access serial, and a process restart safely begins the idempotent sweep at 0.
OPEN_RUN_REPAIR_BATCH = 50
BROKER_STATUS_POLL_BATCH = 50
_open_run_cursor = 0

# A pushed order update is the fast path, and this read is what makes a fill certain: a
# broker with no update stream, a dropped frame and a restart all lose the push.
ORDER_POLL_GRACE_S = 5  # how long a new order is left to the push
ORDER_POLL_EVERY_S = 15  # one broker read per working order, at most this often
#: broker order id -> monotonic time of its last read / ids already reported unread.
#: ponytail: in-memory and never pruned; a few hundred ids a day, cleared by a restart.
_last_polled: dict[str, float] = {}
_unread_reported: set[str] = set()

_WORKING_STATUSES = frozenset(
    {"pending", "open", "working", "trigger pending", "trigger_pending"}
)


def _whole(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def reconcile(run_id: int, *, replay_updates: bool = True) -> AckRepairSummary:
    """Bind every exact lost-ack witness without guessing order ownership.

    Events from the older, message-only format are deliberately unresolved:
    that event was emitted only for an accepted order, so treating it as flat
    would discard possible exposure. Structured rejected events, by contrast,
    can terminally repair their exact pending row even without a broker id.
    """
    events = store.list_order_ack_events(run_id)
    if events is None:
        return AckRepairSummary(unresolved=1, unresolved_exposure=1)
    repaired = already_bound = unresolved = unresolved_exposure = 0
    working_broker_ids: list[str] = []

    for event in events:
        payload = event.get("payload")
        valid = isinstance(payload, dict) and payload.get("version") == 1
        order_id = _whole(payload.get("order_id")) if isinstance(payload, dict) else None
        payload_run_id = _whole(payload.get("run_id")) if isinstance(payload, dict) else None
        payload_leg_id = _whole(payload.get("leg_id")) if isinstance(payload, dict) else None
        event_leg_id = _whole(event.get("leg_id"))
        accepted = payload.get("accepted") if isinstance(payload, dict) else None
        status = payload.get("status") if isinstance(payload, dict) else None
        broker_order_id = payload.get("broker_order_id") if isinstance(payload, dict) else None
        reject_reason = payload.get("reject_reason") if isinstance(payload, dict) else None

        valid = bool(
            valid
            and order_id is not None
            and payload_run_id == run_id
            and payload_leg_id is not None
            and event_leg_id == payload_leg_id
            and isinstance(accepted, bool)
            and status == ("open" if accepted else "rejected")
            and (broker_order_id is None or isinstance(broker_order_id, str))
            and (reject_reason is None or isinstance(reject_reason, str))
            and (not accepted or bool(str(broker_order_id or "").strip()))
        )
        if not valid:
            unresolved += 1
            # Message-only legacy events were emitted only on acceptance. A
            # malformed structured witness cannot prove exact rejected-row
            # ownership either, so it must also keep the run reserved.
            unresolved_exposure += 1
            continue

        outcome = store.bind_order_acknowledgement(
            order_id,
            run_id,
            payload_leg_id,
            broker_order_id=broker_order_id,
            status=status,
            reject_reason=reject_reason,
        )
        if outcome == "repaired":
            repaired += 1
            if accepted and broker_order_id and replay_updates:
                # A synchronous fill that arrived before the id became
                # attributable may still be waiting in the short-lived replay
                # cache. Fold it before recovery snapshots durable orders.
                order_events.replay_for(broker_order_id)
        elif outcome == "already_bound":
            already_bound += 1
        else:
            unresolved += 1
            unresolved_exposure += 1
            logger.critical(
                "Lost acknowledgement event %s could not bind exact order row %s on run %s: %s",
                event.get("id"),
                order_id,
                run_id,
                outcome,
            )

        if outcome in {"repaired", "already_bound"} and accepted and broker_order_id:
            # Reload after replay: a cached terminal frame must not trigger a
            # redundant broker poll. The exact row/event linkage is checked a
            # second time before exposing the id to the periodic status fold.
            row = store.get_order(order_id)
            row_broker_id = str(row.broker_order_id).strip() if row and row.broker_order_id else None
            row_status = str(row.status or "pending").strip().lower() if row else ""
            if (
                row is not None
                and int(row.run_id) == run_id
                and int(row.leg_id) == payload_leg_id
                and row_broker_id == broker_order_id
                and row_status in _WORKING_STATUSES
                and broker_order_id not in working_broker_ids
            ):
                working_broker_ids.append(broker_order_id)

    return AckRepairSummary(
        total=len(events),
        repaired=repaired,
        already_bound=already_bound,
        unresolved=unresolved,
        unresolved_exposure=unresolved_exposure,
        working_broker_ids=tuple(working_broker_ids),
    )


def _api_key_for(user_id: str) -> str | None:
    """Read the owner's API key without importing the engine circularly."""
    try:
        from database.auth_db import get_api_key_for_tradingview

        return get_api_key_for_tradingview(user_id)
    except Exception:
        logger.exception("Could not read the API key for acknowledgement repair")
        return None


def _next_open_run_ids(limit: int) -> list[int]:
    global _open_run_cursor

    run_ids = store.list_open_run_ids_after(_open_run_cursor, limit)
    if not run_ids and _open_run_cursor:
        _open_run_cursor = 0
        run_ids = store.list_open_run_ids_after(0, limit)
    if run_ids:
        _open_run_cursor = run_ids[-1]
    return run_ids


def _working_orders(run_id: int) -> list[dict[str, Any]]:
    """This run's accepted orders that are due a broker read."""
    now = time.monotonic()
    due = []
    for row in store.list_orders(run_id):
        broker_order_id = str(row.get("broker_order_id") or "")
        if not broker_order_id:
            continue
        if str(row.get("status") or "pending").strip().lower() not in _WORKING_STATUSES:
            continue
        placed = row.get("placed_at")
        if placed:
            age = (datetime.now(UTC) - datetime.fromisoformat(placed)).total_seconds()
            if age < ORDER_POLL_GRACE_S:
                continue
        if now - _last_polled.get(broker_order_id, float("-inf")) < ORDER_POLL_EVERY_S:
            continue
        due.append(row)
    return due


def _report_unread(run: Any, user_id: str, row: dict[str, Any], why: str) -> None:
    """Say once that a working order's state could not be read, so it is not silently trusted."""
    broker_order_id = str(row.get("broker_order_id"))
    if broker_order_id in _unread_reported:
        return
    is_entry = row.get("kind") == "entry"
    store.record_event(
        run.strategy_id,
        user_id,
        "leg_entry_placed" if is_entry else "leg_exit_placed",
        (
            f"Order {broker_order_id} ({row.get('action')} {row.get('qty')} {row.get('symbol')}) "
            f"is unconfirmed: its status could not be read ({why}). "
            + (
                "No stop or target is watched on a fill that is not confirmed. "
                if is_entry
                else "The exit is not re-sent while it is unconfirmed. "
            )
            + "Check the broker's order book."
        ),
        run_id=run.id,
        leg_id=row.get("leg_id"),
        severity="warn",
    )
    _unread_reported.add(broker_order_id)


def reconcile_open_runs(
    *,
    run_limit: int = OPEN_RUN_REPAIR_BATCH,
    status_poll_limit: int = BROKER_STATUS_POLL_BATCH,
) -> OpenRunAckRepairSummary:
    """Repair a bounded rotating page of ordinary open runs.

    Accepted rows are first made attributable by their exact structured event.
    A cached push frame is replayed immediately. Then at most ``status_poll_limit``
    broker facts are read for working orders (repaired ones at once, the rest as
    they fall due) and folded through the normal order-event path. No lock is held
    across broker I/O, and the shared APScheduler job supplies the execution lane.
    """
    bounded_runs = max(0, min(int(run_limit), OPEN_RUN_REPAIR_BATCH))
    bounded_polls = max(0, min(int(status_poll_limit), BROKER_STATUS_POLL_BATCH))
    if bounded_runs == 0:
        return OpenRunAckRepairSummary()

    run_ids = _next_open_run_ids(bounded_runs)
    repaired = already_bound = unresolved = polled = folded = failed = 0

    for run_id in run_ids:
        try:
            repair = reconcile(run_id)
        except Exception:
            logger.exception("Acknowledgement repair failed for open run %s", run_id)
            failed += 1
            continue

        repaired += repair.repaired
        already_bound += repair.already_bound
        unresolved += repair.unresolved
        if polled >= bounded_polls:
            continue
        working = {str(row["broker_order_id"]): row for row in _working_orders(run_id)}
        broker_ids = list(dict.fromkeys([*repair.working_broker_ids, *working]))
        if not broker_ids:
            continue

        run = store.get_run(run_id)
        strategy = store.get_strategy_unscoped(run.strategy_id) if run is not None else None
        api_key = _api_key_for(str(strategy.user_id)) if strategy is not None else None
        if run is None or strategy is None or not api_key:
            failed += 1
            continue
        run_mode = str(run.mode)
        # The run's own broker answers for its orders. A fact read from another
        # broker about the same order id would be folded into this run.
        binding = (
            broker_binding.for_run(run_id, api_key=api_key, user_id=str(strategy.user_id))
            if run_mode == "live"
            else None
        )

        for broker_order_id in broker_ids:
            if polled >= bounded_polls:
                break
            polled += 1
            _last_polled[broker_order_id] = time.monotonic()
            try:
                status = order_dispatch.fetch_order_status(
                    mode=run_mode,
                    api_key=api_key,
                    broker_order_id=broker_order_id,
                    binding=binding,
                )
                if status.ok and status.order is not None:
                    order_events.apply_order_snapshot(broker_order_id, status.order)
                    folded += 1
                    _unread_reported.discard(broker_order_id)
                else:
                    failed += 1
                    if broker_order_id in working:
                        _report_unread(
                            run, str(strategy.user_id), working[broker_order_id], str(status.error)
                        )
            except Exception:
                logger.exception(
                    "Broker status fold failed for acknowledgement %s on run %s",
                    broker_order_id,
                    run_id,
                )
                failed += 1

    return OpenRunAckRepairSummary(
        examined=len(run_ids),
        repaired=repaired,
        already_bound=already_bound,
        unresolved=unresolved,
        polled=polled,
        folded=folded,
        failed=failed,
    )
