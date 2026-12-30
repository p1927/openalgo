"""Fork (Trade D667, D676): an order that only reduces a position is never held back by the exchange's freeze
quantity; it goes in whole-lot slices, each within it. Shared by paper (its smart order and position close) and every
Indian broker plugin's exit paths (place_exit). Entries are not sliced: the freeze quantity still limits them.
"""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

from database.qty_freeze_db import get_freeze_qty_for_option
from database.token_db import get_symbol, get_symbol_info
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE
from utils.logging import get_logger
from utils.order_outcome import refusal_reason, refused_reply, unclear_reply

logger = get_logger(__name__)

# Square-off orders the broker did not take, collected for the caller of a plugin's close-all.
_NOT_CLOSED: ContextVar[list[str] | None] = ContextVar("exit_not_closed", default=None)
# What a close-all may send (services/reduce_only_service.CloseAllGuard), None to send it all.
_GUARD: ContextVar[Any] = ContextVar("exit_guard", default=None)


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


def _with_lot_note(response: Any, symbol: str, exchange: str) -> Any:
    """A refused slice of a contract whose lot size is unknown says so: the parts may not be whole lots."""
    if getattr(get_symbol_info(symbol, exchange), "lotsize", 0):
        return response
    reason = str(response.get("message") or refusal_reason(response) or "The order was refused").rstrip(".")
    return {**response, "message": (
        f"{reason}. The lot size of {symbol} is unknown, so the parts it was sent in may not be whole lots: "
        "download the master contract before closing the rest."
    )}


def partly_sent(response: Any) -> bool:
    """Whether ``response`` is the report of a sliced exit of which some is, or may be, at the broker."""
    return isinstance(response, dict) and "closed_quantity" in response


def unanswered_message(response: Any) -> str:
    """For a lost reply: what a partly sent exit already says went must not be replaced by it."""
    said = f"{response.get('message')} " if partly_sent(response) else ""
    return said + UNANSWERED_ORDER_MESSAGE


def place_paper_slices(place: Callable, order_data: dict[str, Any], sizes: list[int]):
    """Paper's `send_exit_slices`: `place(order) -> (success, response, status)`, one slice at a time,
    stopping at the first refused one. A partial answer says how much went."""
    orderids: list[Any] = []
    closed = 0
    for size in sizes:
        success, response, status = place({**order_data, "quantity": size})
        if not success:
            if closed:
                response = {
                    **response,
                    "message": f"Exit only partly placed: {closed} of {sum(sizes)}. {response.get('message', '')}",
                    "closed_quantity": closed,
                    "orderids": orderids,
                }
            if len(sizes) > 1:
                response = _with_lot_note(response, order_data.get("symbol"), order_data.get("exchange"))
            return success, response, status
        closed += size
        orderids.append(response.get("orderid"))
    if len(sizes) > 1:
        response = {**response, "orderids": orderids}
    return success, response, status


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
            if len(sizes) > 1:
                response = _with_lot_note(response, order_data.get("symbol"), order_data.get("exchange"))
            return res, response, orderid
        why = refusal_reason(response) if not (status in (200, 201) and response.get("status") == "success") else ""
        # Only a definite refusal is one: a timeout or a server error may have been placed.
        definite = refused_reply(response, orderid) and not unclear_reply(response) if status in (200, 201) else (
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
    report = _with_lot_note(report, order_data.get("symbol"), order_data.get("exchange"))
    return SimpleNamespace(status=502), report, None


def place_exit(place: Callable, order_data: dict[str, Any], auth: str, held: Any = None):
    """A plugin's `place(data, auth)` for an order that may reduce a position, sliced when it does.

    `held` is the signed position a smart order was sized against; None means the order squares a position
    off (close-all). An entry or a reversal goes as it is.
    """
    squaring_off = held is None
    reducing = squaring_off
    if not squaring_off:
        held = float(held)
        selling = str(order_data.get("action", "")).upper() == "SELL"
        reducing = float(order_data["quantity"]) <= abs(held) and selling == (held > 0)
    guard = _GUARD.get() if squaring_off else None
    answer = None
    if guard is not None:
        answer, order_data, place = guard.claim(place, order_data)
    sizes = (
        exit_slices(order_data.get("symbol"), order_data.get("exchange"), int(float(order_data["quantity"])))
        if reducing and answer is None
        else []
    )
    if answer is not None:  # nothing goes to the broker
        res, response, orderid = answer
    elif len(sizes) > 1:
        res, response, orderid = send_exit_slices(place, order_data, auth, sizes)
    else:
        res, response, orderid = place(order_data, auth)
    failures = _NOT_CLOSED.get()
    if squaring_off and failures is not None and not (orderid and getattr(res, "status", None) in (200, 201)):
        failures.append(f"{order_data.get('symbol')}: {refusal_reason(response) or 'the order was not confirmed'}")
    return res, response, orderid


def place_native_exit(place: Callable, payload: dict[str, Any], auth: str, quantity_key: str, **exit_order):
    """`place_exit` for a square-off built in the broker's own shape; `exit_order` names it for the freeze
    lookup (symbol, exchange, action) and `quantity_key` is where the payload holds the quantity."""

    def send(data, auth):
        return place({**payload, quantity_key: data["quantity"]}, auth)

    product = payload.get("productType") or payload.get("product")
    return place_exit(send, {"product": product, **exit_order, "quantity": payload[quantity_key]}, auth)


XTS_SEGMENT_EXCHANGE = {
    "NSECM": "NSE",
    "BSECM": "BSE",
    "NSEFO": "NFO",
    "BSEFO": "BFO",
    "MCXFO": "MCX",
    "NSECD": "CDS",
}


def place_xts_exit(place: Callable, payload: dict[str, Any], auth: str):
    """`place_native_exit` for the XTS payload, which names the contract by segment and instrument id."""
    exchange = XTS_SEGMENT_EXCHANGE.get(payload["exchangeSegment"], "")
    instrument = str(payload["exchangeInstrumentID"])
    symbol = get_symbol(instrument, exchange) if exchange else None
    return place_native_exit(
        place, payload, auth, "orderQuantity",
        symbol=symbol or instrument, exchange=exchange, action=payload["orderSide"],
    )


@contextmanager
def exit_report(guard: Any = None):
    """Collects what a close-all did not close, since many plugins drop the broker's answer in that loop.

    `guard` decides what each of its square-off orders may send."""
    token = _NOT_CLOSED.set([])
    guarded = _GUARD.set(guard)
    try:
        yield _NOT_CLOSED.get()
    finally:
        _GUARD.reset(guarded)
        _NOT_CLOSED.reset(token)
