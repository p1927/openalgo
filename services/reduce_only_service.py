"""Server-side proof that a basket only closes what is already held (fork sidecar).

Two order paths may act on a position without a fresh human decision about its size, and both
ask this module first:

* a stop-loss exit in semi-auto mode (``stop_loss_exit``) skips the Action Center, and
* a queued close approved later (``reduce_only`` on a single order or a basket, or on the
  closing legs of a basket that also opens something) is executed only if it still closes
  something.

The client flag is a request, never proof. Every checked leg must be opposite to the live
position of the same symbol, exchange and product, and no bigger than that position less the
exits already in flight; without a person's approval it must also be a MARKET order. An exit
this process sent moments ago, filled part included, is in flight until the position book has
visibly taken it off: counting a filled one again would refuse the next stop. An exit that
rested counts again from when the order book first shows it filled, however late. A leg of a
sent basket counts even when the broker answered with an error: the reply may be all that was
lost. Anything that cannot be read is a refusal, so nothing can grow or flip a position.

The check and the send run under :data:`LOCK` (:func:`send_reduce_only`), so two exits cannot
both be measured against the same open quantity.

The same proof lets an order above the exchange's freeze quantity go out in slices
(:func:`send_freeze_safe`, the one live send behind place, split and basket orders). An order
that is not proven reducing is sent exactly as it came.
"""

import re
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from database.settings_db import analyze_mode_pinned, get_analyze_mode
from utils.broker_backpressure import BrokerBusyError, BusyResponse
from utils.constants import CRYPTO_EXCHANGES
from utils.freeze_slices import exit_slices, partly_sent, send_exit_slices
from utils.httpx_client import watch_for_answers, watch_for_refused_token
from utils.logging import get_logger
from utils.order_outcome import Outcome, all_filled, judge, send_order
from utils.position_read import session_ended_message
from utils.sandbox_routing import has_own_paper_venue
from utils.square_off import option_group

logger = get_logger(__name__)

# ponytail: one process-wide lock (gunicorn runs a single worker, and it is green under
# eventlet); split per user only if exits ever queue behind each other.
LOCK = threading.Lock()

#: How long a sent exit is still counted against the position: a broker's position book can lag
#: its own fill, and a second exit measured against the old quantity would reverse the position.
RECENT_SEND_SECONDS = 30.0

#: How long a send is remembered at all: a session's order book never lists an older one.
_KEEP_SECONDS = 86400.0

_DONE = {"complete", "completed", "filled", "traded", "rejected", "cancelled", "canceled"}
_FAILED = {"rejected", "cancelled", "canceled"}
MAX_NAMED_STOPS = 20


@dataclass
class _Sent:
    """One exit this process sent."""

    user_id: str
    key: tuple[str, str, str, str]
    quantity: float
    orderid: str
    at: float  # monotonic
    held: float  # open quantity measured before the send
    resting: frozenset[str]  # order ids of the exits then unfinished in the book
    analyze: bool
    rests: bool  # not MARKET, or seen unfinished: it may fill long after ``at``
    since: float  # monotonic start of the RECENT_SEND_SECONDS it counts for
    seen: tuple[bool, str] = (False, "0")  # (finished, filled) as the book last showed it


_recent: list[_Sent] = []

#: leg key -> (open quantity, resting order ids) as a check saw them.
_Measured = dict[tuple[str, str, str, str], tuple[float, frozenset[str]]]


@dataclass
class _Proof:
    """What :func:`send_reduce_only` proved, for the sends it makes while holding :data:`LOCK`."""

    user_id: str
    measured: _Measured
    #: (leg key, quantity) of each proven order not yet sent: only these may go in slices.
    proven: list[tuple[tuple[str, str, str, str], float]]
    #: (order, slice orders attempted, their accepted results) for each leg that was sliced.
    sliced: list[tuple[dict, list[dict], list[dict]]] = field(default_factory=list)


#: Set while :data:`LOCK` is held around a reduce-only send. A thread pool doing the sending
#: must carry it over (``contextvars.copy_context``).
_PROOF: ContextVar[_Proof | None] = ContextVar("reduce_only_proof", default=None)


class _Unreadable(Exception):
    """A position or order figure that cannot be read, so nothing can be proven."""


def _unread(book: str, response: Any) -> str:
    """Fork (Trade D763): carries the read's own words, so a dead session says log in again."""
    said = response.get("message") if isinstance(response, dict) else None
    return f"{book} could not be read" + (f". {str(said).rstrip('.')}" if said else "")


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
    """The position book of the venue the order will go to (sandbox in analyze mode, unless the
    broker has its own paper account)."""
    if analyze and not has_own_paper_venue(broker):
        from services.sandbox_service import sandbox_get_positions

        ok, response, _ = sandbox_get_positions(api_key, {"apikey": api_key})
    elif auth_token:
        from services.positionbook_service import get_positionbook_with_auth

        ok, response, _ = get_positionbook_with_auth(auth_token, broker, None)
    else:  # a caller that goes by the API key alone (a Scalping stop, the agent)
        from services.positionbook_service import get_positionbook

        ok, response, _ = get_positionbook(api_key=api_key)
    rows = response.get("data") if ok and isinstance(response, dict) else None
    if not isinstance(rows, list):
        raise _Unreadable(_unread("the position book", response))
    return rows


def _orders(api_key: str, auth_token: str, broker: str, analyze: bool) -> list[dict[str, Any]]:
    if analyze and not has_own_paper_venue(broker):
        from services.sandbox_service import sandbox_get_orderbook

        ok, response, _ = sandbox_get_orderbook(api_key, {"apikey": api_key})
    elif auth_token:
        from services.orderbook_service import get_orderbook_with_auth

        ok, response, _ = get_orderbook_with_auth(auth_token, broker, None)
    else:  # Scalping's Close All goes by the API key alone
        from services.orderbook_service import get_orderbook

        ok, response, _ = get_orderbook(api_key=api_key)
    data = response.get("data") if ok and isinstance(response, dict) else None
    rows = data.get("orders") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise _Unreadable(_unread("the order book", response))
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


def _sent_ids(response: dict[str, Any]) -> frozenset[str]:
    """The order ids of the send that ``response`` answers."""
    rows = [response, *(response.get("results") or [])]
    ids = [r.get("orderid") for r in rows if isinstance(r, dict)]
    ids += [i for r in rows if isinstance(r, dict) for i in r.get("orderids") or []]  # slices
    return frozenset(str(i).strip() for i in ids if i)


def _on_leg(row: dict[str, Any], key: tuple[str, str, str, str]) -> bool:
    symbol, exchange, product, action = key
    # A row that omits exchange or product is counted: less headroom, never more.
    return (
        _text(row.get("symbol")) == symbol
        and _text(row.get("action")) == action
        and _text(row.get("exchange")) in ("", exchange)
        and _text(row.get("product")) in ("", product)
    )


def _pending(row: dict[str, Any]) -> float:
    """What an unfinished order may still trade."""
    pending = _number(row.get("quantity"), "order quantity") - _number(
        row.get("filled_quantity") or 0, "filled quantity"
    )
    # Some brokers report 0 pending for a field they do not send: take the larger.
    if row.get("pending_quantity") not in (None, ""):
        pending = max(pending, _number(row.get("pending_quantity"), "pending quantity"))
    return max(pending, 0.0)


def _outside_resting(
    row: dict[str, Any] | None, quantity: float, orderid: str, resting: dict[str, float]
) -> float:
    """At most how much of an order can have traded or be on its way, beyond what the first book
    read already counted as resting. ``row`` None: the book does not list it (yet)."""
    if row is not None:
        status = _text(row.get("order_status")).lower()
        filled = row.get("filled_quantity")
        if status == "rejected":
            return 0.0
        if status in _FAILED and filled not in (None, ""):
            quantity = _number(filled, "filled quantity")
        else:
            quantity = _number(row.get("quantity"), "order quantity")
    return max(quantity - resting.get(orderid, 0.0), 0.0)


def _observe(s: _Sent, row: dict[str, Any] | None, now: float) -> None:
    """A resting order's window restarts when the book first shows it finished, or filled
    further: the position book may not show that fill yet."""
    if row is None:
        return
    finished = _text(row.get("order_status")).lower() in _DONE
    s.rests = s.rests or not finished
    seen = (finished, str(row.get("filled_quantity") or 0))
    if s.rests and seen != s.seen:
        s.seen, s.since = seen, now


def _in_flight(
    rows: list[dict[str, Any]],
    user_id: str,
    key: tuple[str, str, str, str],
    open_quantity: float,
    analyze: bool,
    reread: Callable[[], list[dict[str, Any]]],
) -> tuple[float, float, frozenset[str]]:
    """``(resting, sent, resting_ids)``: quantity on its way out on this leg as unfinished orders
    in the book, and in exits sent moments ago (the traded part of a resting or cancelled one
    included) that the position may not show yet."""
    total = 0.0
    resting: dict[str, float] = {}
    for row in rows:
        if _text(row.get("order_status")).lower() in _DONE or not _on_leg(row, key):
            continue
        pending = _pending(row)
        total += pending
        if orderid := _order_id(row):
            resting[orderid] = resting.get(orderid, 0.0) + pending
    resting_ids = frozenset(resting)

    now = time.monotonic()
    mine = [s for s in _recent if s.user_id == user_id and s.key == key]
    listed = {_order_id(row): row for row in rows if _order_id(row)}
    unseen = []
    quantity = 0.0
    for s in mine:
        _observe(s, listed.get(s.orderid), now)
        if s.since < now - RECENT_SEND_SECONDS:
            continue
        part = _outside_resting(listed.get(s.orderid), s.quantity, s.orderid, resting)
        if part > 0:
            unseen.append(s)
            quantity += part
    if not unseen:
        return total, 0.0, resting_ids
    # A second read, taken after the positions: an exit that landed between the first two reads
    # must not pass for one of ours.
    not_landed = _not_landed(reread(), mine, unseen[0], resting, open_quantity, analyze)
    return total, min(quantity, not_landed), resting_ids


def _not_landed(
    rows: list[dict[str, Any]],
    mine: list[_Sent],
    oldest: _Sent,
    resting: dict[str, float],
    open_quantity: float,
    analyze: bool,
) -> float:
    """At most how much of our own exits the position book has not taken off yet, beyond their
    ``resting`` part.

    Every exit the position could still have shown when ``oldest`` was measured is owed to it.
    It has fallen ``oldest.held - open_quantity`` since; what somebody else's exits cannot
    explain of that fall is ours having landed.

    ponytail: assumes the order book never trails the position book on somebody else's exit,
    and that no position is converted between products between ``oldest`` being sent and now."""
    key = oldest.key
    listed = {_order_id(row): row for row in rows if _order_id(row)}
    owed = [s for s in mine if s.at >= oldest.at - RECENT_SEND_SECONDS]
    total = sum(
        _outside_resting(listed.get(s.orderid), s.quantity, s.orderid, resting) for s in owed
    )
    if any(s.analyze != analyze for s in owed):
        return total  # the other venue's position: its fall proves nothing
    owed_ids = {s.orderid for s in owed} - {""}
    # An older MARKET send of ours was long filled when ``oldest`` was measured, unless the
    # book still showed it unfinished.
    older_ids = {s.orderid for s in mine} - owed_ids - oldest.resting - {""}
    others = 0.0
    for row in rows:
        orderid = _order_id(row)
        if orderid in owed_ids or not _on_leg(row, key):
            continue
        if orderid in older_ids and _text(row.get("pricetype")) == "MARKET":
            continue
        # Its whole size less what is counted as resting: with no fill fields an unfinished order
        # may have traded any part of itself.
        others += _outside_resting(row, 0.0, orderid, resting)
    landed = max(oldest.held - open_quantity - others, 0.0)
    return max(total - landed, 0.0)


def _cancel_advice(
    rows: list[dict[str, Any]], key: tuple[str, str, str, str], quantity: float, free: float
) -> str:
    """Which resting stop or limit orders stand in the way of a close that would otherwise fit
    (``free``: open less our sends not yet in the position), or "" when cancelling would not help.

    Nothing is cancelled here: that would strip the stop from a position whose close may then
    fail, and a broker's cancel reply does not prove the stop did not fill first."""
    named = []
    for row in rows:
        if _text(row.get("order_status")).lower() in _DONE or not _on_leg(row, key):
            continue
        pending = _pending(row)
        if not pending:
            continue
        pricetype = _text(row.get("pricetype"))
        orderid = _order_id(row)
        if pricetype == "MARKET" or not orderid:  # a close on its way, or nothing to name
            free -= pending
            continue
        at = "".join(
            f", {label} {row.get(field)}"
            for field, label in (("trigger_price", "trigger"), ("price", "price"))
            if str(row.get(field) or "") not in ("", "0", "0.0")
        )
        named.append(f"order {orderid} ({key[3]} {pending:g} {pricetype}{at})".replace("  ", " "))
    if not named or quantity > free + 1e-9:
        return ""
    them = "it" if len(named) == 1 else "them"
    return (
        f". Nothing was cancelled or sent: {' and '.join(named)} still resting. To close now, "
        f"cancel {them} in the Order Book, then send the close again. If the Order Book shows "
        f"{them} filled or part filled, check the position before sending anything. From that "
        "cancel the position has no stop or target until the new close fills, and whatever it "
        "leaves open stays without one until you place it again"
    )


def leftover_stops(
    api_key: str,
    auth_token: str,
    broker: str,
    analyze: bool,
    symbol: str,
    exchange: str,
    product: str,
    legs: list[tuple[str, str, str]] | None = None,
    side: str = "",
    remaining: float | None = None,
    sent: frozenset[str] = frozenset(),
    partial: bool = False,
) -> str:
    """What still rests on a position that was just closed, or "": unfinished LIMIT/SL
    orders and active GTTs, which would open a new position when they fill. Nothing is
    cancelled, and a book that cannot be read is said so, never passed as clean.
    An empty ``symbol`` means every position was closed: everything resting is named.
    ``legs`` names several closed (symbol, exchange, product) at once, from one read.

    A partial close gives ``remaining``, what is left open, and ``side``, the side that closes
    it: that side's resting orders are named only when together they are larger than what
    is left. ``sent`` are the ids of the close itself, which is not a leftover. ``partial``:
    a sliced close of which only some may have gone."""
    keys = [
        (_text(s), _text(e), _text(p or "MIS"))
        for s, e, p in (legs if legs is not None else [(symbol, exchange, product)])
        if _text(s)
    ]
    if legs is not None and not keys:
        return ""
    one = keys[0][0] if len({k[0] for k in keys}) == 1 else ""
    named, unread = [], []
    resting = 0.0  # what the named ones may still trade
    try:
        for row in _orders(api_key, auth_token, broker, analyze):
            if (
                _text(row.get("order_status")).lower() in _DONE
                or _text(row.get("pricetype")) == "MARKET"
                or (keys and not any(_on_leg(row, (*k, _text(row.get("action")))) for k in keys))
                or (side and _text(row.get("action")) != side)
                or _order_id(row) in sent
            ):
                continue
            if remaining is not None:
                resting += _pending(row)
            on = "" if one else f"{_text(row.get('symbol'))} "
            named.append(
                f"order {_order_id(row)} ({on}{_text(row.get('action'))} {_pending(row):g} "
                f"{_text(row.get('pricetype'))})"
            )
    except Exception:
        logger.exception("Order book not read for resting stops")
        unread.append("order book")
    try:
        from services.gtt_orderbook_service import get_gtt_orderbook_with_auth

        # No key: the broker's own book. With one, analyze mode reads the sandbox's.
        sandboxed = analyze and not has_own_paper_venue(broker)
        ok, response, status = get_gtt_orderbook_with_auth(
            auth_token, broker, {"apikey": api_key} if sandboxed else None
        )
        if not ok and status != 501:  # 501: this broker has no GTT
            raise _Unreadable(response.get("message"))
        for gtt in (response.get("data") or []) if ok else []:
            on_keys = [
                k
                for k in keys
                if _text(gtt.get("symbol")) == k[0] and _text(gtt.get("exchange")) in ("", k[1])
            ]
            if _text(gtt.get("status")) != "ACTIVE" or (keys and not on_keys):
                continue
            on_legs = [
                leg
                for leg in gtt.get("legs") or []
                if (not keys or _text(leg.get("product")) in ("", *(k[2] for k in on_keys)))
                and (not side or _text(leg.get("action")) == side)
            ]
            sides = [f"{_text(leg.get('action'))} {leg.get('quantity')}" for leg in on_legs]
            if sides:
                if remaining is not None:  # a GTT's legs are alternatives: one of them fires
                    resting += max(_number(leg.get("quantity"), "GTT quantity") for leg in on_legs)
                on = "" if one else f"{_text(gtt.get('symbol'))} "
                named.append(f"GTT {gtt.get('trigger_id')} ({on}{' or '.join(sides)})")
    except Exception:
        logger.exception("GTT book not read for resting stops")
        unread.append("GTT book")

    text = ""
    if remaining is not None and resting <= remaining + 1e-9:  # they fit what is left
        named = []
    if named:
        # A long book must still fit one Telegram message and a toast.
        if len(named) > MAX_NAMED_STOPS:
            more = len(named) - MAX_NAMED_STOPS
            named[MAX_NAMED_STOPS:] = [f"and {more} more in the Order Book and GTT tab"]
        if remaining is not None:
            advice = (
                f". That is more than the {remaining:g} left open after this close. Nothing was "
                "cancelled or changed, and the excess can open a new position when it fills: "
                "lower the quantity to what is left."
            )
        elif partial:  # how much of a sliced exit went is unknown
            advice = (
                ". Nothing was cancelled. Part of this position may be closed, so it can be for "
                "more than is left and open the opposite position: change it to what is left."
            )
        else:
            advice = (
                ". Nothing was cancelled, and it can open a new position when it fills: cancel it "
                f"if it belonged to {'this position' if one else 'a closed position'}."
            )
        text = f" Still resting{f' on {one}' if one else ''}: {', '.join(named)}{advice}"
    if unread:
        text += f" The {' and '.join(unread)} could not be read: check for a resting stop."
    return text


def name_stops_after_partial(
    response: Any, api_key: str | None, auth_token: str, broker: str, analyze: bool,
    order: dict[str, Any],
) -> None:
    """A sliced exit of which only some may have gone leaves stops sized for the whole position.

    Added to ``message``: it is what every caller shows for a failure (D696)."""
    # A LIMIT or stop order sent in slices closed nothing yet: its slices are what rests.
    if not partly_sent(response) or _text(order.get("pricetype") or "MARKET") != "MARKET":
        return
    warning = leftover_stops(
        api_key, auth_token, broker, analyze,
        order.get("symbol", ""), order.get("exchange", ""), order.get("product", ""),
        partial=True,
    )
    if warning:
        response["message"] = f"{str(response.get('message')).rstrip('.')}.{warning}"


def add_leftover_stops(
    response: dict[str, Any],
    api_key: str | None,
    auth_token: str,
    broker: str,
    analyze: bool,
    symbol: str = "",
    exchange: str = "",
    product: str = "",
    legs: list[tuple[str, str, str]] | None = None,
    **partial: Any,
) -> None:
    """Name the stops, targets and GTTs a close left resting, in ``warning`` (D696).
    ``partial``: ``side``, ``remaining``, ``sent`` of :func:`leftover_stops`."""
    warning = leftover_stops(
        api_key, auth_token, broker, analyze, symbol, exchange, product, legs=legs, **partial
    )
    if warning:
        response["warning"] = warning.strip()


def shown_open(
    symbol: str, exchange: str, product: str, api_key: str | None, auth_token: str, broker: str, analyze: bool
) -> bool:
    """Whether the position book shows this position open. False when it cannot be read."""
    try:
        rows = _positions(api_key, auth_token, broker, analyze)
        return bool(_held(rows, _text(symbol), _text(exchange), _text(product)))
    except Exception:
        logger.exception("Could not read the positions after a close that found nothing")
        return False


def book_cover(positions: list[dict[str, Any]], group: tuple[str, str, str]) -> tuple[float, float]:
    """``(short, long)`` quantity a position book holds in ``group``, netted per symbol and product.
    Raises on an unreadable quantity."""
    net: dict[tuple[str, str], float] = {}
    for row in positions:
        if option_group(row.get("symbol"), row.get("exchange")) != group:
            continue
        leg = (_text(row.get("symbol")), _text(row.get("product")))
        net[leg] = net.get(leg, 0.0) + _number(row.get("quantity"), "position quantity")
    return sum(-q for q in net.values() if q < 0), sum(q for q in net.values() if q > 0)


def uncovered_increase(short: float, long: float, sold: float, bought: float = 0.0) -> float:
    """How much more short option is left without a long after selling ``sold`` of the longs and
    buying ``bought`` of the shorts back: the one counting of D703, for every caller.

    ponytail: longs cover shorts one for one across expiries, strikes and products; a future or
    the holding behind a covered call is not counted as cover, nor are exits still in flight on
    another symbol. Ask the broker's margin calculator if one of these ever matters."""
    return max(short - bought - (long - sold), 0.0) - max(short - long, 0.0)


def covers_a_short(rows: list[dict[str, Any]], symbol: str, exchange: str, product: str) -> bool:
    """Whether selling the long ``symbol`` under ``product``, going by ``rows``, would leave more short
    options without a long (counted as D703 does). False when ``rows`` cannot be read."""
    symbol, exchange, product = _text(symbol), _text(exchange), _text(product or "MIS")
    if option_group(symbol, exchange) is None:
        return False
    try:
        held = _held(rows, symbol, exchange, product)
        return held > 0 and bool(_uncovers(rows, {(symbol, exchange, product, "SELL"): held}))
    except _Unreadable:
        logger.exception("Could not read the positions to check a hedge sale")
        return False


def hedge_uncovered_by(
    symbol: str, exchange: str, product: str, api_key: str | None, auth_token: str | None, broker: str | None,
    analyze: bool,
) -> str | None:
    """Why closing this one position would sell a long that covers a held short, or None (Trade D743, counted
    over the account's position book as D703 counts it). An unreadable book holds. Never holds a buy-back."""
    symbol, exchange, product = _text(symbol), _text(exchange), _text(product or "MIS")
    if option_group(symbol, exchange) is None:
        return None
    try:
        rows = _positions(api_key, auth_token, broker, analyze)
        held = _held(rows, symbol, exchange, product)
        if held <= 0 or not _uncovers(rows, {(symbol, exchange, product, "SELL"): held}):
            return None
    except Exception as exc:
        logger.exception("Could not read the positions to check a hedge sale")
        why = f" ({exc})" if isinstance(exc, _Unreadable) else ""
        return (
            f"{symbol} was not sold: the positions could not be read{why}, so it may be covering a short. "
            "Nothing was sent. Try again in a moment."
        )
    return (
        f"{symbol} was not sold: it covers a short {symbol[-2:]} you still hold. Nothing was sent. "
        "Buy the short back first, or close all positions."
    )


def _uncovers(
    positions: list[dict[str, Any]], need: dict[tuple[str, str, str, str], float]
) -> str | None:
    """Why these reducing legs would leave more short options without a long than now, or None.

    Selling the long leg of a spread only reduces that symbol, and still grows the risk."""
    groups = {option_group(key[0], key[1]) for key in need if key[3] == "SELL"} - {None}
    for group in groups:
        traded = {"SELL": 0.0, "BUY": 0.0}
        for (symbol, exchange, _, action), quantity in need.items():
            if option_group(symbol, exchange) == group:
                traded[action] += quantity
        more = uncovered_increase(*book_cover(positions, group), traded["SELL"], traded["BUY"])
        if more > 1e-9:
            return (
                f"{group[0]}: selling this {group[2]} would leave {more:g} more of the short "
                f"{group[2]} uncovered; buy the short back in the same basket"
            )
    return None


def refusal(
    orders: list[dict[str, Any]],
    user_id: str,
    api_key: str,
    auth_token: str,
    broker: str,
    analyze: bool,
    market_only: bool = True,
    measured: _Measured | None = None,
) -> str | None:
    """Why these orders are not provably reduce-only, or None when they are. Call under :data:`LOCK`.

    ``market_only`` is False for an order a person approved: they chose a resting price, and may
    sell a hedge. Without that approval no short option may be left with less cover.
    ``measured`` is filled per leg for :func:`note_sent`."""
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
            if quantity <= 0 or (key[1] not in CRYPTO_EXCHANGES and quantity != int(quantity)):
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
            resting, sent, resting_ids = _in_flight(
                book,
                user_id,
                key,
                open_quantity,
                analyze,
                lambda: _orders(api_key, auth_token, broker, analyze),
            )
            if measured is not None:
                measured[key] = (open_quantity, resting_ids)
            in_flight = resting + sent
            if quantity > open_quantity - in_flight + 1e-9:  # fractional (crypto) float error
                return (
                    f"{symbol}: {action} {quantity:g} is more than the {open_quantity:g} open "
                    f"less {in_flight:g} already exiting"
                    + _cancel_advice(book, key, quantity, open_quantity - sent)
                )
        return _uncovers(positions, need) if market_only else None
    except _Unreadable as exc:
        return str(exc)
    except Exception:
        logger.exception("Reduce-only check failed; treating the order as unverified")
        return "the position could not be verified"


def _without_unsent(orders: list[dict[str, Any]], response: Any) -> list[dict[str, Any]]:
    """``orders`` less the sells a basket withheld (``not_sent``): they are on no one's way out."""
    results = response.get("results") if isinstance(response, dict) else None
    unsent = [
        (_text(row.get("symbol")), float(row.get("quantity") or 0))
        for row in results or []
        if isinstance(row, dict) and row.get("not_sent")
    ]
    kept = []
    for order in orders:
        leg = (_text(order.get("symbol")), float(order.get("quantity") or 0))
        if _text(order.get("action")) == "SELL" and leg in unsent:
            unsent.remove(leg)
        else:
            kept.append(order)
    return kept


def note_sent(
    user_id: str,
    orders: list[dict[str, Any]],
    response: dict[str, Any],
    measured: _Measured,
    analyze: bool,
) -> None:
    """Remember what was just sent, so the next check counts it even if the book lags."""
    now = time.monotonic()
    _recent[:] = [s for s in _recent if s.at >= now - _KEEP_SECONDS]
    results = response.get("results") if isinstance(response, dict) else None
    if results is None and len(orders) == 1 and _order_id(response):  # a single placeorder
        results = [{**orders[0], "status": "success", "orderid": response["orderid"]}]
    # Matched on size too: freeze slices share a symbol and reply in any order, and an id on the
    # wrong slice would count a lost one as smaller than it is.
    accepted: dict[tuple[str, float], list[str]] = {}
    for result in results if isinstance(results, list) else []:
        if isinstance(result, dict) and result.get("status") == "success":
            size = (_text(result.get("symbol")), float(result.get("quantity") or 0))
            accepted.setdefault(size, []).append(_order_id(result))
    for order in orders:
        key = _leg_key(order)
        quantity = float(order.get("quantity") or 0)
        # No order id (error, lost reply): it may still be at the broker, so it counts.
        sent = accepted.get((key[0], quantity)) or []
        _recent.append(
            _Sent(
                user_id,
                key,
                quantity,
                sent.pop(0) if sent else "",
                now,
                *measured[key],
                analyze,
                rests=_text(order.get("pricetype") or "MARKET") != "MARKET",
                since=now,
            )
        )


def send_reduce_only(
    orders: list[dict[str, Any]],
    user_id: str,
    api_key: str,
    auth_token: str,
    broker: str,
    send: Callable[[bool], tuple[bool, dict[str, Any], int]],
    market_only: bool = True,
    expected: bool | None = None,
) -> tuple[str | None, tuple[bool, dict[str, Any], int] | None]:
    """``(refusal, None)`` when not provably reduce-only and nothing was sent, else
    ``(None, send(analyze))``. One lock covers the check and the send.

    A leg closed with a stop or target still resting on it puts ``warning`` in the response
    (:func:`leftover_stops`): after a part close, only one larger than what is left.

    ``analyze`` is the venue the orders were measured against. When it is the sandbox, ``send``
    must refuse the live pipe: a mode switched in between would send a real order sized against
    a paper position."""
    with LOCK:
        analyze = bool(get_analyze_mode())
        if expected is not None and analyze != expected:  # switched since the caller's check
            return "the Sandbox/Live mode changed before the position was checked", None
        measured: _Measured = {}
        reason = refusal(
            orders, user_id, api_key, auth_token, broker, analyze, market_only, measured
        )
        if reason:
            return reason, None
        if bool(get_analyze_mode()) != analyze:  # the books read above are the other venue's
            return "the Sandbox/Live mode changed while the position was being checked", None
        proof = _Proof(user_id, measured, [(_leg_key(o), float(o["quantity"])) for o in orders])
        token = _PROOF.set(proof)
        response: dict[str, Any] = {}  # stays empty when send raises: all of it may be on its way
        try:
            with analyze_mode_pinned(analyze):
                result = send(analyze)
            response = result[1]
        finally:
            _PROOF.reset(token)
            unsliced = list(orders)
            for order, slices, accepted in proof.sliced:
                note_sent(user_id, slices, {"results": accepted}, measured, analyze)
                for i, leg in enumerate(unsliced):
                    if _leg_key(leg) == _leg_key(order) and str(leg.get("quantity")) == str(
                        order.get("quantity")
                    ):
                        del unsliced[i]
                        break
            note_sent(user_id, _without_unsent(unsliced, response), response, measured, analyze)

    if result[0] and isinstance(response, dict):  # outside the lock: it only reads
        need: dict[tuple[str, str, str, str], float] = {}
        for order in _without_unsent(orders, response):
            need[_leg_key(order)] = need.get(_leg_key(order), 0.0) + float(order["quantity"])
        sent = _sent_ids(response)
        warning = ""
        rows = response.get("results") or []
        for key, quantity in need.items():
            of_leg = [r for r in rows if isinstance(r, dict) and _text(r.get("symbol")) == key[0]]
            failed = [r for r in of_leg if r.get("status") == "error" and not r.get("not_sent")]
            left = measured[key][0] - quantity
            partial: dict[str, Any] = {"side": key[3], "remaining": left} if left > 1e-9 else {}
            if failed:  # a refused leg sold nothing; with any other doubt, never say "cancel it"
                if len(failed) == len(of_leg) and not any(r.get("outcome_unknown") for r in failed):
                    continue
                partial = {"partial": True}
            warning += leftover_stops(
                api_key, auth_token, broker, analyze, *key[:3], sent=sent, **partial
            )
        if warning:
            response["warning"] = warning.strip()
    return None, result


def _freeze_sizes(order: dict[str, Any]) -> list[int]:
    """The slices a live order would need. One entry: it goes as it came."""
    try:
        quantity = float(order["quantity"])
        if quantity != int(quantity):
            return [0]
        return exit_slices(order.get("symbol"), order.get("exchange"), int(quantity))
    except Exception as exc:
        logger.debug(f"No freeze slicing for {order.get('symbol')}: {exc}")
        return [0]


def _send_slices(
    broker_module: Any, order: dict[str, Any], auth_token: str, sizes: list[int]
) -> tuple[list[dict], list[dict], Callable[[], tuple]]:
    """``(attempted, accepted, send)``: ``send()`` fills the two lists as the slices go."""
    attempted: list[dict] = []
    accepted: list[dict] = []

    def place(data: dict, auth: str):
        attempted.append(data)
        answer = send_order(broker_module, data, auth)
        response, _, orderid = answer
        if getattr(response, "status", None) in (200, 201) and orderid:
            accepted.append(
                {
                    "symbol": data.get("symbol"),
                    "quantity": data["quantity"],
                    "status": "success",
                    "orderid": orderid,
                }
            )
        return answer

    return attempted, accepted, lambda: send_exit_slices(place, order, auth_token, sizes)


def send_freeze_safe(
    broker_module: Any,
    order_data: dict[str, Any],
    auth_token: str,
    broker: str | None,
    api_key: str | None,
) -> tuple:
    """:func:`_send_freeze_safe`, with a dead session said as such (fork, Trade D763).

    A token the broker refused placed nothing. Noren says that with HTTP 200 and
    no order id, which otherwise reads as an order that was sent."""
    with watch_for_refused_token() as refused:
        response, data, orderid = _send_freeze_safe(
            broker_module, order_data, auth_token, broker, api_key
        )
    sent = orderid or (isinstance(data, dict) and data.get("orderids"))
    if refused and broker and not sent and isinstance(data, dict):
        data = {**data, "status": "error", "message": session_ended_message(broker)}
    return response, data, orderid


def _send_freeze_safe(
    broker_module: Any,
    order_data: dict[str, Any],
    auth_token: str,
    broker: str | None,
    api_key: str | None,
) -> tuple:
    """Send one live order through the plugin: ``(response, data, orderid)``.

    Above the freeze quantity, an order that only reduces the live position goes in whole-lot
    slices (utils/freeze_slices.py). Anything not proven reducing is sent unaltered, and the
    exchange's limit applies to it."""
    # The order schema takes "buy" too, and some plugins send whatever is not "BUY" as a sell.
    action = order_data.get("action")
    if isinstance(action, str) and action != action.upper():
        order_data = {**order_data, "action": action.upper()}
    sizes = _freeze_sizes(order_data)
    if len(sizes) == 1 or not broker:
        return send_order(broker_module, order_data, auth_token)

    proof = _PROOF.get()
    if proof is not None:  # LOCK is held, and only the proven legs may be sliced
        try:  # one atomic take: basket legs are sent from several threads
            proof.proven.remove((_leg_key(order_data), float(order_data["quantity"])))
        except ValueError:
            return send_order(broker_module, order_data, auth_token)
        attempted, accepted, send = _send_slices(broker_module, order_data, auth_token, sizes)
        try:
            answer = send()
        finally:
            proof.sliced.append((order_data, attempted, accepted))
        name_stops_after_partial(answer[1], api_key, auth_token, broker, False, order_data)
        return answer

    from database.auth_db import get_username_by_apikey

    user_id = (get_username_by_apikey(api_key) if api_key else None) or ""
    measured: _Measured = {}
    with LOCK:
        # A resting price or stop is fine here: the caller asked for this order, and slicing
        # adds nothing to it.
        reason = refusal(
            [order_data], user_id, api_key, auth_token, broker, False, False, measured
        )
        if not reason:
            attempted, accepted, send = _send_slices(broker_module, order_data, auth_token, sizes)
            try:
                answer = send()
            finally:
                note_sent(user_id, attempted, {"results": accepted}, measured, False)
            name_stops_after_partial(answer[1], api_key, auth_token, broker, False, order_data)
            return answer
    logger.info(f"{order_data.get('symbol')}: above the freeze quantity, not sliced: {reason}")
    return send_order(broker_module, order_data, auth_token)


def _may_have_gone(answers: list, res: Any, status: Any) -> bool:
    """Whether an order that came back without an order id may still be at the broker."""
    if isinstance(res, BusyResponse):
        return False
    if any(a.is_write and a.was_sent for a in answers):
        return judge(answers)[0] is not Outcome.REFUSED
    return not (isinstance(status, int) and 400 <= status < 500 and status != 408)


class CloseAllGuard:
    """What one live Close All may send (Trade D751), asked for each square-off order of the plugin.

    An exit an earlier Close All sent, or may have sent, is not sent again until the books show what
    became of it, for at most :data:`RECENT_SEND_SECONDS` (longer only while the order book shows it
    resting). A long option is not sold until every buy-back of a short it may cover is shown filled.
    """

    def __init__(self, broker: str, api_key: str | None, auth_token: str | None, analyze: bool) -> None:
        self._user = f"close_all:{broker}"
        self._broker = broker
        #: Where Scalping's Close All records what it sent (:func:`note_scalping_close_all`).
        self._users = (self._user, f"scalping_close_all:{broker}")
        self._books = (api_key, auth_token, broker, analyze)
        self._analyze = analyze
        #: Order ids of the option buy-backs per (underlying, exchange, CE|PE), "" when unknown.
        self._buy_backs: dict[tuple[str, str, str], list[str]] = {}
        self._filled: dict[tuple[str, str, str], bool] = {}
        self.held_back = False
        self.notes: list[str] = []  # held back without an error answer to report them

    def claim(self, place: Callable, order: dict[str, Any]) -> tuple[tuple | None, dict, Callable]:
        """``(answer, order, place)``: an ``answer`` stands in for the send, else ``order`` goes
        through ``place``."""
        symbol, key = str(order.get("symbol")), _leg_key(order)
        quantity = float(order.get("quantity") or 0)
        group = option_group(key[0], key[1])
        if group and key[3] == "SELL" and not self._bought_back(group):
            self.held_back = True
            message = (
                f"{symbol}: not sold, a short it covers is not yet shown bought back. Once the "
                "Order Book shows the buy-back filled, press Close All again"
            )
            return (SimpleNamespace(status=409), {"status": "error", "message": message}, None), order, place
        gone, ids = 0.0, []
        for user in self._users:
            sent, sent_ids = self.outstanding(key, quantity, user)
            gone, ids = gone + sent, ids + sent_ids
        if group and key[3] == "BUY" and gone:
            self._buy_backs.setdefault(group, []).extend(ids)
        if gone < quantity:
            rest = quantity - gone
            if gone:
                order = {**order, "quantity": str(int(rest)) if rest == int(rest) else str(rest)}
            return None, order, self._watched(place, key, group, quantity)
        self.held_back = True
        message = (
            f"{symbol}: not sent again, its exit order went moments ago and positions do not show it "
            f"yet. If it is still open in {RECENT_SEND_SECONDS:.0f} seconds, press Close All again"
        )
        if all(ids):  # accepted then: the plugin goes on as it did, and the answer names it
            self.notes.append(message)
            return (SimpleNamespace(status=200), {"status": "success", "orderid": ids[0]}, ids[0]), order, place
        return (SimpleNamespace(status=409), {"status": "error", "message": message}, None), order, place

    def outstanding(
        self, key: tuple[str, str, str, str], quantity: float, user: str = ""
    ) -> tuple[float, list[str]]:
        """How much of this leg's ``quantity`` earlier Close Alls have on its way, and their order ids.

        ``user`` names whose record is read, by default live Close All's own."""
        user = user or self._user
        mine = [s for s in _recent if s.user_id == user and s.key == key]
        if not mine:
            return 0.0, []
        resting: set[str] = set()
        failed: set[str] = set()
        try:
            book = _orders(*self._books)
            _, sent, _ = _in_flight(
                book, user, key, quantity, self._analyze, lambda: _orders(*self._books)
            )
            ours = {s.orderid for s in mine} - {""}
            for row in book:
                orderid, status = _order_id(row), _text(row.get("order_status")).lower()
                if orderid not in ours:
                    continue
                if status not in _DONE:
                    resting.add(orderid)
                    sent += _pending(row)
                elif status == "rejected":
                    failed.add(orderid)
        except Exception:
            # Unreadable: what was sent in the window still counts, for that long and no longer.
            logger.exception("Could not read the order book for an earlier Close All")
            since = time.monotonic() - RECENT_SEND_SECONDS
            sent = sum(s.quantity for s in mine if s.since >= since)
        if sent <= 0:
            return 0.0, []
        since = time.monotonic() - RECENT_SEND_SECONDS
        return sent, [
            s.orderid
            for s in mine
            if (s.since >= since or s.orderid in resting) and s.orderid not in failed
        ]

    def _watched(
        self,
        place: Callable,
        key: tuple[str, str, str, str],
        group: tuple[str, str, str] | None,
        held: float,
    ) -> Callable:
        """``place`` that remembers each order the broker has, or may have, and holds the position's
        one-exit claim (D859) while it sends."""

        def note(data: dict[str, Any], orderid: str) -> None:
            order = {
                "symbol": key[0], "exchange": key[1], "product": key[2], "action": key[3],
                "quantity": data.get("quantity"),
            }
            results = [{**order, "status": "success", "orderid": orderid}] if orderid else []
            with LOCK:
                note_sent(self._user, [order], {"results": results}, {key: (held, frozenset())}, self._analyze)
            if group and key[3] == "BUY":
                self._buy_backs.setdefault(group, []).append(orderid)

        def send(data: dict[str, Any], auth: str) -> tuple:
            # Imported here: close_position_service imports this module.
            from services.close_position_service import EXIT_UNDER_WAY, exit_claim

            with exit_claim(self._broker, *key[:3]) as is_ours:
                if not is_ours:  # a single exit is sending it: left, never waited for (D743(2))
                    self.held_back = True
                    if group and key[3] == "BUY":  # not shown bought back: the long it covers stays
                        self._buy_backs.setdefault(group, []).append("")
                    message = EXIT_UNDER_WAY.format(symbol=key[0])
                    return SimpleNamespace(status=409), {"status": "error", "message": message}, None
                return claimed_send(data, auth)

        def claimed_send(data: dict[str, Any], auth: str) -> tuple:
            with watch_for_answers() as answers:
                try:
                    res, response, orderid = place(data, auth)
                except BrokerBusyError:  # refused before it was sent
                    raise
                except Exception:
                    if _may_have_gone(answers, None, None):
                        note(data, "")
                    raise
            status = getattr(res, "status", None)
            if status in (200, 201) and orderid:
                note(data, str(orderid))
            elif _may_have_gone(answers, res, status):
                note(data, "")
            return res, response, orderid

        return send

    def _bought_back(self, group: tuple[str, str, str]) -> bool:
        """Whether every buy-back of ``group`` is shown filled (looked for up to 3.5 s, as D714)."""
        ids = self._buy_backs.get(group)
        if not ids:
            return True
        if group not in self._filled:

            def status_of(order_id: str) -> str:
                for row in _orders(*self._books):
                    if _order_id(row) == order_id:
                        status = _text(row.get("order_status")).lower()
                        return "complete" if status in _DONE - _FAILED else status
                return ""

            self._filled[group] = all(ids) and all_filled(ids, status_of)
        return self._filled[group]


def note_scalping_close_all(
    broker: str, leg: tuple[str, str, str], action: str, quantity: float, orderid: str, held: float
) -> None:
    """Remember what Scalping's Close All sent, or may have sent, so that a live Close All pressed
    before the books show it does not send it again (D751)."""
    order = {"symbol": leg[0], "exchange": leg[1], "product": leg[2], "action": action, "quantity": quantity}
    results = [{**order, "status": "success", "orderid": orderid}] if orderid else []
    key = _leg_key(order)
    with LOCK:
        note_sent(
            f"scalping_close_all:{broker}", [order], {"results": results},
            {key: (held, frozenset())}, False,
        )


def reset_recent() -> None:
    """Forget every remembered send (tests)."""
    _recent.clear()
