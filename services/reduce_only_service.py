"""Server-side proof that a basket only closes what is already held (fork sidecar).

Two order paths may act on a position without a fresh human decision about its size, and both
ask this module first:

* a stop-loss exit in semi-auto mode (``stop_loss_exit``) skips the Action Center, and
* a queued close approved later (``reduce_only`` on the basket, or on the closing legs of a
  basket that also opens something) is executed only if it still closes something.

The client flag is a request, never proof. Every checked leg must be opposite to the live
position of the same symbol, exchange and product, and no bigger than that position less the
exits already in flight; without a person's approval it must also be a MARKET order. Anything
that cannot be read is a refusal, so nothing can grow or flip a position.

The check and the send run under :data:`LOCK` (:func:`send_reduce_only`), so two exits cannot
both be measured against the same open quantity.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

from database.settings_db import get_analyze_mode
from utils.logging import get_logger

logger = get_logger(__name__)

# ponytail: one process-wide lock (gunicorn runs a single worker, and it is green under
# eventlet); split per user only if exits ever queue behind each other.
LOCK = threading.Lock()

#: How long a sent exit is still counted against the position: a broker's position book can lag
#: its own fill, and a second exit measured against the old quantity would reverse the position.
RECENT_SEND_SECONDS = 30.0

_DONE = {"complete", "completed", "filled", "traded", "rejected", "cancelled", "canceled"}
_FAILED = {"rejected", "cancelled", "canceled"}

#: (user_id, leg key, quantity, orderid, monotonic time) of exits this process sent.
_recent: list[tuple[str, tuple[str, str, str, str], float, str, float]] = []


class _Unreadable(Exception):
    """A position or order figure that cannot be read, so nothing can be proven."""


def _text(value: Any) -> str:
    return str(value or "").strip().upper()


def _number(value: Any, what: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise _Unreadable(f"unreadable {what}: {value!r}") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise _Unreadable(f"unreadable {what}: {value!r}")
    return number


def _positions(api_key: str, auth_token: str, broker: str, analyze: bool) -> list[dict[str, Any]]:
    """The position book of the venue the order will go to (sandbox in analyze mode)."""
    if analyze:
        from services.sandbox_service import sandbox_get_positions

        ok, response, _ = sandbox_get_positions(api_key, {"apikey": api_key})
    else:
        from services.positionbook_service import get_positionbook_with_auth

        ok, response, _ = get_positionbook_with_auth(auth_token, broker, None)
    rows = response.get("data") if ok and isinstance(response, dict) else None
    if not isinstance(rows, list):
        raise _Unreadable("the position book could not be read")
    return rows


def _orders(api_key: str, auth_token: str, broker: str, analyze: bool) -> list[dict[str, Any]]:
    if analyze:
        from services.sandbox_service import sandbox_get_orderbook

        ok, response, _ = sandbox_get_orderbook(api_key, {"apikey": api_key})
    else:
        from services.orderbook_service import get_orderbook_with_auth

        ok, response, _ = get_orderbook_with_auth(auth_token, broker, None)
    data = response.get("data") if ok and isinstance(response, dict) else None
    rows = data.get("orders") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise _Unreadable("the order book could not be read")
    return rows


def _leg_key(order: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        _text(order.get("symbol")),
        _text(order.get("exchange")),
        _text(order.get("product") or "MIS"),
        _text(order.get("action")),
    )


def _held(rows: list[dict[str, Any]], symbol: str, exchange: str, product: str) -> float:
    return sum(
        _number(row.get("quantity"), "position quantity")
        for row in rows
        if _text(row.get("symbol")) == symbol
        and _text(row.get("exchange")) == exchange
        and _text(row.get("product")) == product
    )


def _order_id(row: dict[str, Any]) -> str:
    return str(row.get("orderid") or "").strip()


def _in_flight(rows: list[dict[str, Any]], user_id: str, key: tuple[str, str, str, str]) -> float:
    """Quantity already on its way out on this leg: unfinished orders in the book, plus exits sent
    moments ago that the position book may not show yet."""
    symbol, exchange, product, action = key
    total = 0.0
    counted: set[str] = set()
    failed: set[str] = set()
    for row in rows:
        status = _text(row.get("order_status")).lower()
        if status in _FAILED:
            failed.add(_order_id(row))
        if status in _DONE:
            continue
        # A row that omits exchange or product is counted: less headroom, never more.
        if (
            _text(row.get("symbol")) != symbol
            or _text(row.get("action")) != action
            or _text(row.get("exchange")) not in ("", exchange)
            or _text(row.get("product")) not in ("", product)
        ):
            continue
        if row.get("pending_quantity") not in (None, ""):
            pending = _number(row.get("pending_quantity"), "pending quantity")
        else:
            pending = _number(row.get("quantity"), "order quantity") - _number(
                row.get("filled_quantity") or 0, "filled quantity"
            )
        total += max(pending, 0.0)
        counted.add(_order_id(row))

    cutoff = time.monotonic() - RECENT_SEND_SECONDS
    for sent_user, sent_key, quantity, orderid, sent_at in _recent:
        if sent_user != user_id or sent_key != key or sent_at < cutoff:
            continue
        if orderid and (orderid in counted or orderid in failed):
            continue
        total += quantity
    return total


def refusal(
    orders: list[dict[str, Any]],
    user_id: str,
    api_key: str,
    auth_token: str,
    broker: str,
    analyze: bool,
    market_only: bool = True,
) -> str | None:
    """Why these orders are not provably reduce-only, or None when they are. Call under :data:`LOCK`.

    ``market_only`` is False for an order a person approved: they chose a resting price."""
    try:
        if not orders:
            return "no orders"
        need: dict[tuple[str, str, str, str], float] = {}
        for order in orders:
            key = _leg_key(order)
            if not key[0] or not key[1] or key[3] not in ("BUY", "SELL"):
                return f"order without a symbol, exchange or side: {key}"
            # A resting LIMIT or SL order could fill after the position is gone and reverse it.
            if market_only and _text(order.get("pricetype") or "MARKET") != "MARKET":
                return f"{key[0]}: only a MARKET order can be proven to reduce the position"
            quantity = _number(order.get("quantity"), "order quantity")
            if quantity <= 0 or quantity != int(quantity):
                return f"{key[0]}: quantity must be a positive whole number"
            need[key] = need.get(key, 0.0) + quantity

        # Order book first: an exit that fills between the two reads then shows as in flight and
        # as already gone from the position (refused), never as neither (sent twice).
        book = _orders(api_key, auth_token, broker, analyze)
        positions = _positions(api_key, auth_token, broker, analyze)
        for key, quantity in need.items():
            symbol, exchange, product, action = key
            held = _held(positions, symbol, exchange, product)
            open_quantity = held if action == "SELL" else -held
            if open_quantity <= 0:
                return f"{symbol}: {action} does not reduce the open position ({held:g} {product})"
            in_flight = _in_flight(book, user_id, key)
            if quantity > open_quantity - in_flight:
                return (
                    f"{symbol}: {action} {quantity:g} is more than the {open_quantity:g} open "
                    f"less {in_flight:g} already exiting"
                )
        return None
    except _Unreadable as exc:
        return str(exc)
    except Exception:
        logger.exception("Reduce-only check failed; treating the order as unverified")
        return "the position could not be verified"


def note_sent(user_id: str, orders: list[dict[str, Any]], response: dict[str, Any]) -> None:
    """Remember what was just sent, so the next check counts it even if the book lags."""
    now = time.monotonic()
    _recent[:] = [row for row in _recent if row[4] >= now - RECENT_SEND_SECONDS]
    results = response.get("results") if isinstance(response, dict) else None
    accepted: dict[str, list[str]] = {}
    for result in results if isinstance(results, list) else []:
        if isinstance(result, dict) and result.get("status") == "success":
            accepted.setdefault(_text(result.get("symbol")), []).append(_order_id(result))
    for order in orders:
        key = _leg_key(order)
        sent = accepted.get(key[0]) or []
        if isinstance(results, list) and not sent:
            continue  # the broker refused this leg: nothing is on its way
        _recent.append(
            (user_id, key, float(order.get("quantity") or 0), sent.pop(0) if sent else "", now)
        )


def send_reduce_only(
    orders: list[dict[str, Any]],
    user_id: str,
    api_key: str,
    auth_token: str,
    broker: str,
    send: Callable[[bool], tuple[bool, dict[str, Any], int]],
    market_only: bool = True,
) -> tuple[str | None, tuple[bool, dict[str, Any], int] | None]:
    """``(refusal, None)`` when not provably reduce-only and nothing was sent, else
    ``(None, send(analyze))``. One lock covers the check and the send.

    ``analyze`` is the venue the orders were measured against. When it is the sandbox, ``send``
    must refuse the live pipe: a mode switched in between would send a real order sized against
    a paper position."""
    with LOCK:
        analyze = bool(get_analyze_mode())
        reason = refusal(orders, user_id, api_key, auth_token, broker, analyze, market_only)
        if reason:
            return reason, None
        try:
            result = send(analyze)
        except Exception:
            # It may have reached the broker: count the whole basket as on its way.
            note_sent(user_id, orders, {})
            raise
        note_sent(user_id, orders, result[1])
        return None, result


def reset_recent() -> None:
    """Forget every remembered send (tests)."""
    _recent.clear()
