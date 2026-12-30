"""Fork (Trade): say when a LIMIT/SL price on an order waiting for approval is far off or on the wrong side.

A notice only: nothing about the order is blocked or changed. Used where an order is queued for the Action Center,
so the reply read in chat and the row the trader approves carry the same words.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from utils.logging import get_logger

logger = get_logger(__name__)

#: A price this far from the quote is pointed out.
FAR = 0.10
_PRICED = ("LIMIT", "SL", "SL-M")


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _quoted(api_key: str) -> Callable[[str, str], dict[str, Any] | None]:
    def fetch(symbol: str, exchange: str) -> dict[str, Any] | None:
        from services.quotes_service import get_quotes

        ok, reply, _ = get_quotes(symbol=symbol, exchange=exchange, api_key=api_key)
        return reply.get("data") if ok else None

    return fetch


def _leg_warnings(leg: dict[str, Any], quote: dict[str, Any] | None) -> list[str]:
    kind = str(leg.get("pricetype") or leg.get("price_type") or "").upper()
    name = str(leg.get("symbol") or "the order")
    quote = quote or {}
    ltp, bid, ask = (_positive(quote.get(k)) for k in ("ltp", "bid", "ask"))
    if ltp is None or quote.get("stale") or (bid and ask and bid > ask):
        return [f"{name}: the price was not checked, there is no current quote."]
    buying = str(leg.get("action") or "").upper() == "BUY"
    price, trigger = _positive(leg.get("price")), _positive(leg.get("trigger_price"))
    said = []
    if kind == "LIMIT" and price:
        market = (ask if buying else bid) or ltp
        gap = price / market - 1
        if abs(gap) > FAR:
            fills = (gap > 0) == buying
            said.append(
                f"{name}: limit {price:g} is far {'above' if gap > 0 else 'below'} the market ({market:g}), "
                + ("so it would fill at once at a poor price." if fills else "so it may never fill.")
            )
    elif kind in ("SL", "SL-M") and trigger:
        if (trigger <= ltp) if buying else (trigger >= ltp):
            said.append(f"{name}: trigger {trigger:g} is on the wrong side of {ltp:g}, so it triggers at once.")
        elif abs(trigger / ltp - 1) > FAR:
            said.append(f"{name}: trigger {trigger:g} is far from the market ({ltp:g}).")
        if kind == "SL" and price and ((price < trigger) if buying else (price > trigger)):
            said.append(f"{name}: limit {price:g} is {'below' if buying else 'above'} its trigger {trigger:g}, "
                        "so it may not fill after triggering.")
    return said


def price_warning(order: dict[str, Any], quote_of: Callable[[str, str], dict[str, Any] | None]) -> str | None:
    """What to tell the trader about the prices of ``order`` (or of each of its ``orders``), or None."""
    said: list[str] = []
    for leg in order.get("orders") or [order]:
        leg = {**{k: order[k] for k in ("action", "exchange", "pricetype") if k in order}, **leg}
        if str(leg.get("pricetype") or leg.get("price_type") or "").upper() not in _PRICED:
            continue
        symbol, exchange = str(leg.get("symbol") or ""), str(leg.get("exchange") or "")
        try:
            quote = quote_of(symbol, exchange) if symbol else None
            said += _leg_warnings(leg, quote)
        except Exception:
            logger.exception(f"Price of a waiting order for {symbol} could not be checked")
            said.append(f"{symbol}: the price was not checked, the quote could not be read.")
    return " ".join(said) or None


def warning_for_api_key(order: dict[str, Any], api_key: str) -> str | None:
    return price_warning(order, _quoted(api_key))
