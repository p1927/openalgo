"""Fork (Trade, sidecar): a queued entry is withdrawn, unsent, once its ``expires_at`` has passed.

Only a caller queuing an order that opens risk stamps ``expires_at``; an order without it waits
forever, as before. A stamped row still stays pending, whole (never leg by leg), when it may close
or protect something, or when that cannot be ruled out because the account cannot be read:

* a leg or the request says it only closes (``reduce_only`` and friends), or is a stop order;
* a CNC sell (delivery cannot be sold short, so it closes holdings);
* a leg buys back a short, or sells a long, that the account holds;
* it buys on an underlying the account is short, or that another waiting order still sells.
"""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime

from database.action_center_db import (
    PendingOrder,
    get_pending_orders,
    get_user_pending_order,
    reject_pending_order,
)
from database.auth_db import get_api_key_for_tradingview, get_auth_token_broker
from database.settings_db import get_analyze_mode
from extensions import emit_from_any_thread
from utils.logging import get_logger

logger = get_logger(__name__)

#: ``rejected_by`` of a row withdrawn here
EXPIRED_BY = "expiry"

_CONTRACT = re.compile(r"^(.+?)\d{2}[A-Z]{3}\d{2}(?:[\d.]+(?:CE|PE)|FUT)$")


def underlying(leg: dict, data: dict) -> str:
    """A leg's underlying; empty matches any. Expiry is left out on purpose: a far-expiry hedge covers
    a near-expiry short (D703 counts cover across expiries)."""
    name = str(leg.get("symbol") or data.get("underlying") or "").upper()
    match = _CONTRACT.match(name)
    return match.group(1) if match else name


def expire_if_due(order_id: int, user_id: str) -> str | None:
    """Withdraw the user's pending order if it is past its expiry. Returns what to tell the trader for
    an order withdrawn that way (now or earlier), else None. Never raises: a failure leaves the order
    as it was."""
    try:
        row = get_user_pending_order(order_id, user_id)
        if row is None:
            return None
        if row.status == "rejected" and row.rejected_by == EXPIRED_BY:
            return row.rejected_reason
        if row.status != "pending":
            return None
        data = json.loads(row.order_data)
        created = _expired_at(data)
        if created is None or _may_protect(data, user_id, order_id):
            return None
        reason = (
            f"Expired: this entry waited for approval past {created:%H:%M} UTC, so its prices are old. "
            "It was withdrawn and nothing was sent. Place it again if you still want it."
        )
        if not reject_pending_order(order_id, reason, EXPIRED_BY, user_id):
            return None
    except Exception:
        logger.exception(
            f"Could not check whether pending order {order_id} expired; it stays as it was"
        )
        return None
    try:
        emit_from_any_thread(
            "pending_order_updated",
            {"action": "rejected", "order_id": order_id, "user_id": user_id},
        )
    except Exception:
        logger.exception(f"Pending order {order_id} expired, but its Socket.IO notification failed")
    return reason


def _expired_at(data: dict) -> datetime | None:
    """The passed expiry of a stamped order; None when unstamped, still open, or unreadable."""
    stamp = data.get("expires_at")
    if not stamp:
        return None
    try:
        expires = datetime.fromisoformat(str(stamp))
        return expires if datetime.now(UTC) > expires else None
    except (ValueError, TypeError):  # TypeError: no time zone
        logger.warning(f"Unreadable expires_at on a queued order: {stamp!r}; it does not expire")
        return None


def _legs(data: dict) -> list[dict]:
    return data.get("orders") or data.get("legs") or [data]


def _side(leg: dict) -> str:
    return str(leg.get("action") or "").upper()


def _says_it_closes(data: dict) -> bool:
    """Flagged as closing, a stop, or a delivery sale: whatever the books say, it never expires."""
    if any(data.get(flag) for flag in ("reduce_only", "stop_loss_exit", "require_reduce_only")):
        return True
    return any(
        leg.get("reduce_only")
        or str(leg.get("pricetype") or "").upper() in ("SL", "SL-M")
        or (_side(leg) == "SELL" and str(leg.get("product") or "").upper() == "CNC")
        for leg in _legs(data)
    )


def _positions_of(data: dict, user_id: str) -> list[tuple[str, str, float]]:
    """``(symbol, exchange, net quantity)`` of the book the order was queued for. Raises when unread."""
    from services.reduce_only_service import _positions

    analyze = bool(get_analyze_mode())
    queued = data.get("queued_analyze")
    if queued is not None and queued is not analyze:
        raise RuntimeError("the order was queued in the other Sandbox/Live mode")
    api_key = get_api_key_for_tradingview(user_id)
    auth_token, broker = get_auth_token_broker(api_key)
    return [
        (
            str(r.get("symbol") or "").upper(),
            str(r.get("exchange") or "").upper(),
            float(r.get("quantity") or 0),
        )
        for r in _positions(api_key, auth_token, broker, analyze)
    ]


def _may_protect(data: dict, user_id: str, order_id: int) -> bool:
    """Whether withdrawing this order could take away an exit or a hedge. True on any doubt."""
    if _says_it_closes(data):
        return True
    try:
        positions = _positions_of(data, user_id)
    except Exception:
        logger.exception(
            f"Pending order {order_id} is past its expiry and kept: positions not read"
        )
        return True
    for leg in _legs(data):
        symbol, exchange = (
            str(leg.get("symbol") or "").upper(),
            str(leg.get("exchange") or "").upper(),
        )
        held = sum(q for s, e, q in positions if (s, e) == (symbol, exchange))
        if (_side(leg) == "BUY" and held < 0) or (_side(leg) == "SELL" and held > 0):
            return True
    bought = {underlying(leg, data) for leg in _legs(data) if _side(leg) == "BUY"}
    if not bought:
        return False

    def hedged(name: str) -> bool:
        return not name or "" in bought or name in bought

    if any(q < 0 and hedged(underlying({"symbol": s}, {})) for s, _e, q in positions):
        return True
    return any(
        _still_sells(row, user_id, hedged)
        for row in get_pending_orders(user_id, status="pending")
        if row.id != order_id
    )


def _still_sells(row: PendingOrder, user_id: str, hedged: Callable[[str], bool]) -> bool:
    """Whether another waiting order sells what this buy would cover, and is not itself about to expire."""
    try:
        data = json.loads(row.order_data)
        legs = _legs(data)
        if not any(_side(leg) == "SELL" and hedged(underlying(leg, data)) for leg in legs):
            return False
        # A sell-only entry that is itself past its expiry is withdrawn, so it needs no hedge.
        # Sell-only, so this never comes back here.
        if all(_side(leg) == "SELL" for leg in legs) and _expired_at(data):
            return _may_protect(data, user_id, row.id)
        return True
    except (ValueError, TypeError, AttributeError):
        return True
