"""Fork (Trade D854, sidecar): a queued short whose queued hedge was lost.

Queued rows are not linked, so a derivative BUY counts as the hedge of a queued sell-only row when
it is on the same underlying, in the same mode, and was still waiting (or was queued) after the
sell. It is lost when it was rejected, withdrawn or expired, or when it was approved on an earlier
day and never read filled. A sell the positions show covered (a sale of a long held) is not
affected. Buys approved today are judged by Approve All against the order book (D714).
"""

import json
from datetime import datetime

from database.action_center_db import NO_ACTION, PendingOrder, get_ist_timestamp
from services.basket_order_service import _DERIVATIVE_EXCHANGES
from services.pending_order_expiry import _venue, underlying
from utils.logging import get_logger
from utils.square_off import option_group

logger = get_logger(__name__)


def derivative_legs(order: PendingOrder) -> tuple[dict, list[dict]]:
    """A queued order's data and its legs on derivative contracts."""
    try:
        data = json.loads(order.order_data)
        legs = data.get("orders") or data.get("legs") or [data]
        if order.api_type == "smartorder" and order.status == "pending":
            legs = [_smart_side(leg, data, order.user_id) for leg in legs]
        return data, [
            leg
            for leg in legs
            if order.api_type in ("optionsorder", "optionsmultiorder")
            or leg.get("exchange") in _DERIVATIVE_EXCHANGES
        ]
    except (TypeError, ValueError, AttributeError):
        return {}, []


def _smart_side(leg: dict, data: dict, user_id: str) -> dict:
    """A waiting smart order as SELL when it would sell: it trades toward ``position_size``,
    whatever ``action`` says. Never relabelled a BUY. Unread positions read as a sell.

    ponytail: orders still working at the broker are not counted into the position."""
    if leg.get("exchange") not in _DERIVATIVE_EXCHANGES or _side(leg) == "SELL":
        return leg
    try:
        from services.reduce_only_service import _held, _positions, _text

        key = (_text(leg.get(k)) for k in ("symbol", "exchange", "product"))
        held = _held(_positions(*_venue(data, user_id)), *key)
        if float(leg.get("position_size") or 0) >= held:
            return leg
    except Exception:
        logger.exception("Could not read which side a queued smart order trades")
    return {**leg, "action": "SELL"}


def _side(leg: dict) -> str:
    return str(leg.get("action") or "").upper()


def _sells_only(row: PendingOrder) -> tuple[dict, list[dict]]:
    """``(data, legs)`` of a row that only sells derivatives; no legs for any other."""
    data, legs = derivative_legs(row)
    return data, legs if {_side(leg) for leg in legs} == {"SELL"} else []


def _hedges(buy: PendingOrder, data: dict, sold: set[str]) -> bool:
    """Whether the row ``buy`` buys, as an entry, on an underlying in ``sold`` in the mode of
    the sell ``data``. A flagged exit or a stop is nobody's hedge."""
    theirs, legs = derivative_legs(buy)
    queued, mine = theirs.get("queued_analyze"), data.get("queued_analyze")
    if isinstance(queued, bool) and isinstance(mine, bool) and queued is not mine:
        return False
    if theirs.get("reduce_only") or theirs.get("stop_loss_exit"):
        return False
    bought = {
        underlying(leg, theirs)
        for leg in legs
        if _side(leg) == "BUY"
        and not leg.get("reduce_only")
        and str(leg.get("pricetype") or "").upper() not in ("SL", "SL-M")
    }
    return bool(bought) and ("" in bought or "" in sold or bool(bought & sold))


def _ended(row: PendingOrder) -> datetime | None:
    return row.rejected_at if row.status == "rejected" else row.approved_at


def _lost(buy: PendingOrder, since: datetime) -> bool:
    ended = _ended(buy)
    if ended is not None and ended < since:
        return False
    if buy.status == "rejected":
        return True
    today = get_ist_timestamp()[:10]
    return (
        buy.status == "approved"
        and not str(buy.approved_at_ist or "").startswith(today)
        and str(buy.broker_status or "").lower() not in ("complete", NO_ACTION)
    )


def _covered(row: PendingOrder, data: dict, legs: list[dict], user_id: str) -> bool:
    """Whether the positions show these sells leave no more short uncovered than now. Raises when
    the positions cannot be read."""
    from services.reduce_only_service import _held, _positions, _text, _uncovers

    positions = _positions(*_venue(data, user_id))
    options: dict[tuple[str, str, str, str], float] = {}
    others: dict[tuple[str, str, str], float] = {}
    for leg in legs:
        symbol, exchange = _text(leg.get("symbol")), _text(leg.get("exchange"))
        if not symbol:
            return False  # an offset leg: which contract it sells is not known yet
        product = _text(leg.get("product") or data.get("product") or "MIS")
        quantity = float(leg.get("quantity") or data.get("quantity") or 0)
        if row.api_type == "smartorder":
            # It trades up to its target position; flat with target 0 sends the quantity.
            held = _held(positions, symbol, exchange, product)
            target = float(leg.get("position_size") or 0)
            if target or held:
                quantity = max(held - target, 0.0)
                if not quantity:
                    continue
        if quantity <= 0:
            return False
        if option_group(symbol, exchange) is None:
            key = (symbol, exchange, product)
            others[key] = others.get(key, 0.0) + quantity
        else:
            leg_key = (symbol, exchange, product, "SELL")
            options[leg_key] = options.get(leg_key, 0.0) + quantity
    # A future is covered by nothing here: it may only close what is held.
    if any(quantity > _held(positions, *key) for key, quantity in others.items()):
        return False
    # ponytail: sells still working at the broker are not counted against the cover.
    return not _uncovers(positions, options)


def lost_hedge(row: PendingOrder, user_id: str) -> str | None:
    """Why the queued row ``row`` sells without the hedge queued beside it, or None. Anything that
    cannot be read counts as lost."""
    data, legs = _sells_only(row)
    if not legs:
        return None
    sold = {underlying(leg, data) for leg in legs}
    try:
        others = PendingOrder.query.filter(
            PendingOrder.user_id == user_id,
            PendingOrder.id != row.id,
            PendingOrder.status.in_(("approved", "rejected")),
        ).order_by(PendingOrder.id)
        buy = next(
            (b for b in others if _hedges(b, data, sold) and _lost(b, row.created_at)), None
        )
        if buy is None:
            return None
    except Exception:
        logger.exception(f"Could not check the hedge of pending order {row.id}")
        return "the hedge of this sell could not be checked"
    what = (
        "was rejected or expired"
        if buy.status == "rejected"
        else "was approved on an earlier day and never read filled"
    )
    try:
        if _covered(row, data, legs, user_id):
            return None
    except Exception:
        logger.exception(f"Could not read the positions for pending order {row.id}")
        return f"a buy queued with it (order {buy.id}) {what}, and the positions could not be read"
    return f"a buy queued with it (order {buy.id}) {what}"


def keeps_lost_hedge(order_id: int, user_id: str) -> bool:
    """Whether a finished row is what :func:`lost_hedge` still needs: a BUY that a waiting sell
    was queued beside. Deleting it would let Approve All send that sell. True when in doubt."""
    try:
        buy = PendingOrder.query.filter_by(id=order_id, user_id=user_id).first()
        if buy is None or buy.status == "pending":
            return False
        for sell in PendingOrder.query.filter_by(user_id=user_id, status="pending").all():
            data, legs = _sells_only(sell)
            if (
                legs
                and _hedges(buy, data, {underlying(leg, data) for leg in legs})
                and (_ended(buy) is None or _ended(buy) >= sell.created_at)
            ):
                return True
        return False
    except Exception:
        logger.exception(f"Could not check what pending order {order_id} hedges")
        return True
