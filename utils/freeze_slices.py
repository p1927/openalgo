"""Fork (Trade D667, D676): an order that only reduces a position is never held back by the exchange's freeze
quantity; it goes in whole-lot slices, each within it. Shared by paper (services/sandbox_service.py) and the
live broker plugin. Entries are not sliced: the freeze quantity still limits them.
"""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from database.qty_freeze_db import get_freeze_qty_for_option
from database.token_db import get_symbol_info
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE
from utils.logging import get_logger
from utils.order_outcome import refusal_reason, refused_reply

logger = get_logger(__name__)


def _lot_size(symbol: str, exchange: str) -> int:
    info = get_symbol_info(symbol, exchange)
    return int(getattr(info, "lotsize", 0) or 1)


def exit_slices(symbol: str, exchange: str, quantity: int) -> list[int]:
    """The order sizes for an exit of `quantity`. A limit below one lot leaves it whole, for the refusal to
    report; so does no known limit (0)."""
    freeze = get_freeze_qty_for_option(str(symbol or ""), str(exchange or ""))
    if not 0 < freeze < quantity:
        return [quantity]
    lot = _lot_size(symbol, exchange)
    size = int(freeze) // lot * lot
    if size < 1:
        return [quantity]
    full, rest = divmod(quantity, size)
    return [size] * full + ([rest] if rest else [])


def partly_sent(response: Any) -> bool:
    """Whether ``response`` is the report of a sliced exit of which some is, or may be, at the broker."""
    return isinstance(response, dict) and "closed_quantity" in response


def unanswered_message(response: Any) -> str:
    """For a lost reply: what a partly sent exit already says went must not be replaced by it."""
    said = f"{response.get('message')} " if partly_sent(response) else ""
    return said + UNANSWERED_ORDER_MESSAGE


def send_exit_slices(place: Callable, order_data: dict[str, Any], auth: str, sizes: list[int]):
    """Send a live exit one slice at a time with the plugin's `place(data, auth) -> (res, response, orderid)`.

    It stops at the first slice the broker did not take and never sends a quantity twice, so it cannot close
    more than was held. If nothing was taken before that slice, its own answer comes back unchanged. If some
    was, the answer is an error that says how much went, which callers must not report as a success.
    """
    total, sent, orderids = sum(sizes), 0, []
    for size in sizes:
        try:
            res, response, orderid = place({**order_data, "quantity": str(size)}, auth)
        except Exception as exc:
            if not orderids:
                raise
            logger.exception(f"Exit slice of {size} for {order_data.get('symbol')} got no answer")
            problem = f"got no answer ({exc}) and may have been placed"
            break
        status = getattr(res, "status", None)
        if status in (200, 201) and orderid:
            sent += size
            orderids.append(orderid)
            continue
        # The broker's own answer stands only if it cannot read as a placed exit: a "success" with no
        # order id on the first of several slices would be reported as the whole quantity gone.
        if not orderids and (
            len(sizes) == 1 or status not in (200, 201) or refused_reply(response, orderid)
        ):
            return res, response, orderid
        why = refusal_reason(response) if not (status in (200, 201) and response.get("status") == "success") else ""
        # Only a definite refusal is one: a timeout or a server error may have been placed.
        definite = refused_reply(response, orderid) if status in (200, 201) else (
            isinstance(status, int) and 400 <= status < 500 and status != 408
        )
        if why and definite:
            problem = f"was refused: {why}"
        else:
            problem = "was not confirmed and may have been placed" + (f": {why}" if why else "")
        break
    else:
        if len(sizes) > 1:
            response = {**response, "orderids": orderids}
            orderid = orderids[0]
        return res, response, orderid

    message = (
        f"Exit only partly sent: orders for {sent} of {total} were accepted ({', '.join(map(str, orderids)) or 'none'}). "
        f"The order for {size} {problem.rstrip('.')}. {total - sent - size} not sent. "
        "Check the order book and positions before closing the rest."
    )
    logger.error(f"{order_data.get('symbol')}: {message}")
    report = {"status": "error", "message": message, "closed_quantity": sent, "orderids": orderids}
    return SimpleNamespace(status=502), report, None
