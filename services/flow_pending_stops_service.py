"""Fork (Trade D832): a Flow stop held back until its resting entry fills.

A stop wired after a LIMIT or SL entry that is still resting used to be sent with it. If the entry
never filled (cancelled, expired, or an SL entry never triggered) the stop could open a position.
Now the stop is stored (flow_pending_stops) and placed here, once, for what has filled, through
the same reduce-only proof as every protective stop. It is dropped when every entry is over
unfilled.

One function, :func:`reconcile`, does the work for every trigger: an order update, the timer (for
brokers that report no order updates, or a lost one) and startup (a restart between entry and
fill). It reads each entry's status from the book, so a duplicate or late update is harmless, and
a fill is claimed in the database before its stop is sent: never stopped twice.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from utils.env_config import env_int
from utils.logging import get_logger

logger = get_logger(__name__)

_FINISHED = ("complete", "rejected", "cancelled", "canceled", "expired")
#: a stop that is refused this many times (no position yet to reduce, say) is given up and told
_MAX_ATTEMPTS = 5
#: a stop whose entries cannot be read for this long, or that is this old, is told to the owner
_UNREAD_TELL = timedelta(hours=1)
_MAX_AGE = timedelta(days=3)
_POLL_SECONDS = env_int("FLOW_PENDING_STOP_POLL_S", 20, minimum=1)

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="flow-pending-stop")
_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()
_reconciler: threading.Thread | None = None
_halt = threading.Event()

#: the order fields a stored stop keeps (all that the protective-stop send reads)
STOP_FIELDS = (
    "symbol",
    "exchange",
    "action",
    "quantity",
    "price_type",
    "product_type",
    "price",
    "trigger_price",
    "strategy",
)


def _lock(stop_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(stop_id, threading.Lock())


def defer_stop(
    client: Any, entry_orderids: list[str], entry_key: tuple, order: dict, asked: int
) -> int | None:
    """Store a stop for its resting entries; the row id, or None when it could not be stored
    (the caller then sends the stop as before: a stop that cannot be held is better sent)."""
    workflow_id = getattr(client, "workflow_id", None)
    if not workflow_id or not entry_orderids or not client.api_key or asked < 1:
        return None
    try:
        from database.flow_db import add_pending_stop

        return add_pending_stop(
            workflow_id,
            client.api_key,
            client.analyze,
            entry_orderids,
            entry_key,
            {k: order[k] for k in STOP_FIELDS if k in order},
            asked,
        )
    except Exception:
        logger.exception("A stop could not be held for its resting entry")
        return None


def _tell(stop: dict, subject: str, text: str) -> None:
    """One Needs you ping per day; never breaks the reconcile."""
    logger.error("Pending stop %s of flow %s: %s", stop["id"], stop["workflow_id"], text)
    try:
        from database.auth_db import verify_api_key
        from services.unprotected_alert import tell_once

        tell_once(
            ("flow-pending-stop", stop["id"], subject),
            verify_api_key(stop["api_key"]),
            "Flow",
            subject,
            text,
        )
    except Exception:
        logger.exception("The trader was not told: %s", text)


def _read(client: Any, order_id: str) -> dict | None:
    """The order's book row, None when it cannot be read."""
    from database.settings_db import analyze_mode_pinned

    try:
        with analyze_mode_pinned(client.analyze):
            answer = client.get_order_status(order_id=order_id)
        if answer.get("status") == "success" and answer.get("data"):
            return answer["data"]
    except Exception:
        logger.exception("Order status not read for a pending stop")
    return None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _filled(row: dict) -> float | None:
    """What the entry has filled, None when the book does not say."""
    status = str(row.get("order_status", "")).strip().lower()
    asked, done = _number(row.get("quantity")), _number(row.get("filled_quantity"))
    if status == "complete":
        return min(done, asked) if done and asked else asked
    if done is None:
        return 0.0 if status in ("rejected", "cancelled", "canceled") else None
    return min(done, asked) if asked else done


def _place(stop: dict, client: Any, size: int) -> tuple[bool, bool, str]:
    """Send the stop for ``size`` through the reduce-only proof: (sent, may_be_sent, why)."""
    from services.flow_protective_stops import _StopsOnly

    fills = {tuple(stop["entry_key"]): float(size)}
    gate = _StopsOnly(client, fills, SimpleNamespace(unanswered_stops=[]))
    result = gate.place_order(**{**stop["stop_order"], "quantity": size})
    if result.get("status") == "success":
        return True, True, ""
    why = "; ".join(gate.notes) or str(result.get("error") or "no reason")
    return False, bool(gate.sent), why


def reconcile(stop_id: int) -> str:
    """Bring one pending stop up to date with its entries. Returns what it did, for the log and
    the tests: placed, waiting, done, dropped, unread, retry, gone."""
    from database.flow_db import claim_pending_stop, get_pending_stops, update_pending_stop
    from services.flow_openalgo_client import FlowOpenAlgoClient

    with _lock(stop_id):
        stop = next((s for s in get_pending_stops() if s["id"] == stop_id), None)
        if stop is None:
            return "gone"
        now = datetime.now(UTC)
        created = stop["created_at"]
        age = now - (created if created.tzinfo else created.replace(tzinfo=UTC))
        if age > _MAX_AGE:
            update_pending_stop(stop_id, state="dropped", note="older than 3 days")
            _tell(
                stop,
                "A held Flow stop was given up",
                f"The stop for {stop['stop_order'].get('symbol')} waited over 3 days for its entry "
                "and was dropped. Check the position and set any stop yourself.",
            )
            return "dropped"
        client = FlowOpenAlgoClient(stop["api_key"])
        client.analyze = stop["analyze"]
        client.workflow_id = stop["workflow_id"]
        rows = {i: _read(client, i) for i in stop["entry_orderids"]}
        fills = {i: (_filled(r) if r else None) for i, r in rows.items()}
        unread = [i for i, f in fills.items() if f is None]
        placed = stop["placed_qty"]
        target = int(min(stop["asked_qty"], sum(f for f in fills.values() if f)))
        outcome = "waiting"
        if target > placed:
            if not claim_pending_stop(stop_id, placed, target):
                return "retry"  # another thread took this fill
            size = target - placed
            sent, maybe, why = _place(stop, client, size)
            if sent:
                outcome = "placed"
            elif maybe:  # no clear answer: never a second stop for the same fill
                _tell(
                    stop,
                    "A held Flow stop has no clear answer",
                    f"The stop for {size} {stop['stop_order'].get('symbol')} may be at the "
                    f"broker ({why}). Check the order book.",
                )
                outcome = "placed"
            else:
                update_pending_stop(stop_id, placed_qty=placed, attempts=stop["attempts"] + 1)
                if stop["attempts"] + 1 >= _MAX_ATTEMPTS:
                    update_pending_stop(stop_id, state="dropped", note=why[:500])
                    _tell(
                        stop,
                        "A held Flow stop was given up",
                        f"{size} {stop['stop_order'].get('symbol')} filled but its stop was "
                        f"refused {_MAX_ATTEMPTS} times ({why}). Set the stop yourself.",
                    )
                    return "dropped"
                return "retry"
            placed = target
        over = not unread and all(
            str(r.get("order_status", "")).strip().lower() in _FINISHED for r in rows.values()
        )
        if over:
            update_pending_stop(
                stop_id,
                state="done" if placed else "dropped",
                note="entry over" if placed else "entry over unfilled: no stop placed",
            )
            return "done" if placed else "dropped"
        if unread and age > _UNREAD_TELL:
            _tell(
                stop,
                "A held Flow stop cannot read its entry",
                f"The entry {unread[0]} of the stop for {stop['stop_order'].get('symbol')} cannot "
                "be read from the broker, so its fill is not stopped. Check the position.",
            )
            return "unread"
        return outcome


def reconcile_all() -> int:
    """Reconcile every pending stop; how many were looked at. Never raises."""
    from database.flow_db import get_pending_stops

    stops = get_pending_stops()
    for stop in stops:
        try:
            reconcile(stop["id"])
        except Exception:
            logger.exception("Pending stop %s could not be reconciled", stop["id"])
    return len(stops)


def on_order_update(event: Any) -> None:
    """Order-update hook: reconcile the pending stops that wait on this order, off the bus thread."""
    orderid = str(getattr(event, "orderid", "") or "")
    if not orderid:
        return
    from database.flow_db import get_pending_stops

    for stop in get_pending_stops():
        if orderid in stop["entry_orderids"]:
            _pool.submit(_reconcile_quietly, stop["id"])


def _reconcile_quietly(stop_id: int) -> None:
    from utils.db_sessions import remove_all_scoped_sessions

    try:
        reconcile(stop_id)
    except Exception:
        logger.exception("Pending stop %s could not be reconciled", stop_id)
    finally:
        remove_all_scoped_sessions()


def _loop() -> None:
    from utils.db_sessions import remove_all_scoped_sessions

    while not _halt.is_set():
        try:
            reconcile_all()
        finally:
            remove_all_scoped_sessions()
        _halt.wait(_POLL_SECONDS)


def start_reconciler() -> None:
    """At startup, after the DB is ready: reconcile now (a restart between entry and fill), then
    on a timer, so brokers that report no order updates are covered too."""
    global _reconciler
    if _reconciler is not None and _reconciler.is_alive():
        return
    _halt.clear()
    _reconciler = threading.Thread(target=_loop, name="flow-pending-stops", daemon=True)
    _reconciler.start()
