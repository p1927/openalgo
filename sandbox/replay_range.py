"""Stops, limits and GTT triggers crossed inside a replayed bar (stock_simulator only).

A replay LTP walks a straight line from a bar's open to its close, and a fast replay passes whole
bars between two looks, so the price a resting order waits for can trade without ever being quoted.
This reads the 1m bars that started since the order (or GTT leg) began resting and hands the engine
the first price that touched it.

# ponytail: the bar already forming when the order is placed, modified or first seen after a restart
# is left to the LTP, as are the bars of a finished replay day once the clock is on the next one.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytz

from database.sandbox_db import SandboxOrders, db_session
from utils.logging import get_logger
from utils.stock_simulator_session import forces_sandbox_routing

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

#: orderid, or "gtt:<leg id>" -> (terms, replay epoch from which bars may fill it)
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


def _leg_terms(leg) -> tuple:
    return (
        leg.trigger_price,
        leg.trigger_direction,
        leg.action,
        leg.quantity,
        leg.price,
        leg.pricetype,
    )


def note_gtt(gtt) -> None:
    """A GTT's legs start resting now (placed or re-priced)."""
    try:
        now = replay_now()
        if now is not None:
            for leg in gtt.legs:
                _since[f"gtt:{leg.id}"] = (_leg_terms(leg), now)
    except Exception:  # the GTT is placed; the first sweep marks it instead
        logger.exception(f"Could not read the replay clock for GTT {gtt.gtt_id}")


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
    if order.order_status == "trigger pending" or order.price_type == "SL-M":
        return _crossed(order.trigger_price, buy, bar)
    level = order.price
    reached = Decimal(str(bar["low"])) <= level if buy else Decimal(str(bar["high"])) >= level
    return level if reached else None


def _crossed(level, rising: bool, bar) -> Decimal | None:
    """The price at which this bar triggered a level, from below (``rising``) or from above."""
    low, high, open_ = (Decimal(str(bar[k])) for k in ("low", "high", "open"))
    if rising:
        return max(level, open_) if high >= level else None
    return min(level, open_) if low <= level else None


def _book(price: Decimal) -> tuple[float, float]:
    """(bid, ask) around a touched price, by the replay quote's one rule."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.quotes import tick_bid_ask

    return tick_bid_ask(float(price))


def sweep(engine) -> None:
    """Fill or trigger the resting orders and GTTs whose level traded inside a replayed bar."""
    from sandbox import gtt_manager
    from sandbox.replay_pass import end_previous_pass, of_this_pass

    run_id = end_previous_pass()
    orders = SandboxOrders.query.filter(
        SandboxOrders.order_status.in_(["open", "trigger pending"]),
        SandboxOrders.price_type != "MARKET",
    ).all()
    legs = gtt_manager.get_active_legs()
    now = replay_now() if orders or legs else None
    if now is None:
        _since.clear()
        return

    pending = {order.orderid for order in orders} | {f"gtt:{leg.id}" for leg, _gtt in legs}
    for orderid in _since.keys() - pending:
        _since.pop(orderid, None)

    bars_by_symbol: dict[tuple[str, str], list[dict]] = {}
    for order in orders:
        if not of_this_pass(order, run_id):
            continue  # the user's order rests while a replay runs
        terms, since = _since.get(order.orderid, (None, now))
        if terms != _terms(order) or since > now:  # first look, modified, or the replay wrapped
            _since[order.orderid] = (_terms(order), now)
            continue
        contract = (order.symbol, order.exchange)
        if contract not in bars_by_symbol:
            bars_by_symbol[contract] = _bars(*contract)
        for bar in bars_by_symbol[contract]:
            if not since < bar["timestamp"] <= now:  # before it rested, or not replayed yet
                continue
            price = _touch(order, bar)
            if price is None:
                continue
            waiting = order.order_status
            bid, ask = _book(price)
            engine._process_order(order, {"ltp": price, "bid": bid, "ask": ask})
            db_session.refresh(order)
            if order.order_status not in ("open", "trigger pending"):
                break
            if order.order_status != waiting:  # an SL released: its limit waits for later bars
                _since[order.orderid] = (_terms(order), bar["timestamp"])
                since = bar["timestamp"]

    gtts: dict[str, list] = {}
    for leg, gtt in legs:
        if of_this_pass(gtt, run_id):
            gtts.setdefault(gtt.gtt_id, []).append((leg, gtt))
    for rows in gtts.values():
        _sweep_gtt(rows, now, bars_by_symbol)


def _sweep_gtt(rows: list, now: float, bars_by_symbol: dict) -> None:
    """Fire the leg of one GTT whose trigger a replayed bar reached first.

    Bar by bar, so an OCO's stop and target take the one that traded earlier. When one bar holds
    both, a leg the bar opened past goes first, then the one that fills worse (a SELL's lower
    trigger, a BUY's upper one).
    """
    from sandbox import gtt_manager

    resting = []
    for leg, gtt in rows:
        key = f"gtt:{leg.id}"
        terms, since = _since.get(key, (None, now))
        if terms != _leg_terms(leg) or since > now:  # first look, modified, or the replay wrapped
            _since[key] = (_leg_terms(leg), now)
            continue
        resting.append((leg, gtt, since))
    if not resting:
        return

    contract = (resting[0][1].symbol, resting[0][1].exchange)
    if contract not in bars_by_symbol:
        bars_by_symbol[contract] = _bars(*contract)
    for bar in bars_by_symbol[contract]:
        touched = []
        for leg, _gtt, since in resting:
            if not since < bar["timestamp"] <= now:
                continue
            rising = leg.trigger_direction == "above"
            price = _crossed(leg.trigger_price, rising, bar)
            if price is not None:
                gapped = price != leg.trigger_price
                is_stop = rising == (leg.action == "BUY")
                touched.append((not gapped, not is_stop, leg.id, price))
        if not touched:
            continue
        _gap, _target, leg_id, price = min(touched)
        bid, ask = _book(price)
        quote = {"ltp": price, "bid": bid, "ask": ask}
        if gtt_manager.try_claim_trigger(leg_id) and gtt_manager.fire_leg(
            leg_id, execution_price=price, quote=quote
        ):
            _rest_child_from(leg_id, bar["timestamp"])
        return  # fired, or left pending for the next look


def _rest_child_from(leg_id: int, since: float) -> None:
    """A fired leg's limit that did not fill may be filled by the bars after the trigger's."""
    child = SandboxOrders.query.filter_by(gtt_leg_id=leg_id, order_status="open").first()
    if child is not None:
        _since[child.orderid] = (_terms(child), since)
