"""Stops and limits crossed inside a replayed bar (stock_simulator only).

A replay LTP walks a straight line from a bar's open to its close, and a fast replay passes whole
bars between two looks, so the price a resting order waits for can trade without ever being quoted.
This reads the 1m bars that started since the order began resting and hands the engine the first
price that touched it.

# ponytail: the bar already forming when the order is placed, modified or first seen after a restart
# is left to the LTP, as are the bars of a finished replay day once the clock is on the next one.
"""

from __future__ import annotations

import heapq
from datetime import datetime
from decimal import Decimal

import pytz

from database.sandbox_db import SandboxOrders, db_session
from utils.logging import get_logger
from utils.stock_simulator_session import forces_sandbox_routing

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

#: orderid -> (terms, replay epoch from which bars may fill it)
_since: dict[str, tuple[tuple, float]] = {}


def replay_now() -> float | None:
    """The replay clock as an epoch, or None when no replay is running."""
    if not forces_sandbox_routing():
        return None
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.integration import simulator_status

    status = simulator_status()
    if status.get("mode") != "replay":
        return None
    stamp = datetime.fromisoformat(status["clock"]["sim_now"])
    return (stamp if stamp.tzinfo else IST.localize(stamp)).timestamp()


def _terms(order) -> tuple:
    return (
        order.order_status,  # a stop released by a quote starts resting at its limit now
        order.quantity,
        order.price,
        order.trigger_price,
        order.price_type,
        order.action,
    )


def note_resting(order) -> None:
    """An order starts resting now: bars that start from here on may fill it."""
    try:
        now = replay_now()
        if now is not None and order.price_type != "MARKET":
            _since[order.orderid] = (_terms(order), now)
    except Exception:  # the order is placed; the first sweep marks it instead
        logger.exception(f"Could not read the replay clock for order {order.orderid}")


def _bars(symbol: str, exchange: str) -> list[dict]:
    """The 1m bars of the replayed day up to the replay clock, the forming one clipped."""
    from database.auth_db import ApiKeys, decrypt_token
    from services.history_service import get_history

    key = ApiKeys.query.first()
    if key is None:
        return []
    # A window ending today is moved by the replay's history to the day being replayed.
    today = datetime.now(IST).date().isoformat()
    ok, response, _status = get_history(
        symbol,
        exchange,
        "1m",
        today,
        today,
        api_key=decrypt_token(key.api_key_encrypted),
        background=True,
    )
    if not ok:
        logger.warning(f"No replay bars for {symbol}: {response.get('message')}")
        return []
    return sorted(response["data"], key=lambda bar: bar["timestamp"])


def _touch(order, bar) -> Decimal | None:
    """The price at which this bar reached the order's waiting level, or None.

    A stop triggers at its trigger, or at the bar's open when the bar gapped past it, and a
    stop-market then pays the book around that; a limit fills at its limit.
    """
    buy = order.action == "BUY"
    low, high, open_ = (Decimal(str(bar[k])) for k in ("low", "high", "open"))
    if order.order_status == "trigger pending" or order.price_type == "SL-M":
        level = order.trigger_price
        if buy:
            return max(level, open_) if high >= level else None
        return min(level, open_) if low <= level else None
    level = order.price
    reached = low <= level if buy else high >= level
    return level if reached else None


def _book(price: Decimal) -> tuple[float, float]:
    """(bid, ask) around a touched price, by the replay quote's one rule."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.quotes import tick_bid_ask

    return tick_bid_ask(float(price))


def sweep(engine) -> None:
    """Fill or trigger the resting orders whose level traded inside a replayed bar."""
    from sandbox.replay_pass import end_previous_pass, of_this_pass
    from sandbox.squareoff_manager import SquareOffManager

    run_id = end_previous_pass()
    orders = SandboxOrders.query.filter(
        SandboxOrders.order_status.in_(["open", "trigger pending"]),
        SandboxOrders.price_type != "MARKET",
    ).all()
    now = replay_now() if orders else None
    if now is None:
        _since.clear()
        return

    pending = {order.orderid for order in orders}
    for orderid in _since.keys() - pending:
        _since.pop(orderid, None)

    bars_by_symbol: dict[tuple[str, str], list[dict]] = {}
    cuts = SquareOffManager().square_off_times
    queue: list[tuple[float, int, SandboxOrders, dict]] = []

    def queue_next(turn: int, order, since: float) -> None:
        """Queue the first bar after `since` whose range reaches the order."""
        cut = cuts.get(order.exchange) if order.product == "MIS" else None
        for bar in bars_by_symbol[order.symbol, order.exchange]:
            start = bar["timestamp"]
            if not since < start <= now:  # before it rested, or not replayed yet
                continue
            if cut and datetime.fromtimestamp(start, IST).time() >= cut:
                return  # squared off by then: the square-off job cancels the order
            if _touch(order, bar) is not None:
                heapq.heappush(queue, (start, turn, order, bar))
                return

    for turn, order in enumerate(orders):
        if not of_this_pass(order, run_id):
            continue  # the user's order rests while a replay runs
        terms, since = _since.get(order.orderid, (None, now))
        if terms != _terms(order) or since > now:  # first look, modified, or the replay wrapped
            _since[order.orderid] = (_terms(order), now)
            continue
        contract = (order.symbol, order.exchange)
        if contract not in bars_by_symbol:
            bars_by_symbol[contract] = _bars(*contract)
        queue_next(turn, order, since)

    while queue:  # by bar time: two levels met between looks fill in the order they traded
        start, turn, order, bar = heapq.heappop(queue)
        db_session.refresh(order)
        waiting = order.order_status
        if waiting not in ("open", "trigger pending"):
            continue
        price = _touch(order, bar)
        bid, ask = _book(price)
        engine._process_order(order, {"ltp": price, "bid": bid, "ask": ask})
        db_session.refresh(order)
        if order.order_status not in ("open", "trigger pending"):
            continue
        if order.order_status != waiting:  # an SL released: its limit waits for later bars
            _since[order.orderid] = (_terms(order), start)
        queue_next(turn, order, start)
