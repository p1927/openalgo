"""Stops, limits and GTT triggers crossed inside a replayed bar (stock_simulator only).

A replay LTP walks a straight line from a bar's open to its close, and a fast replay passes whole
bars between two looks, so the price a resting order waits for can trade without ever being quoted.
This reads the 1m bars that started since the order (or GTT leg) began resting and hands the engine
the first price that touched it.

Those marks are stored (``sandbox_replay_marks``), so a restart does not lose what traded meanwhile.

A step or a restart can carry the clock into a later day, so the bars are read from the oldest mark on. An
order is judged only up to its own session's close. What a bar fills is booked at that bar, not at the look
that found it, so the books do not depend on how often the engine looked.

A stop is also judged on the bar it was placed (or modified) in: when in that minute the range traded is
unknown, so it is taken as after placement (Trade D797, pessimistic by design). A limit is not.

# ponytail: the placing bar is one minute; a 5-minute archive bar older than that is left to the LTP.
"""

from __future__ import annotations

import heapq
import threading
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal

import pytz
from sqlalchemy import delete, insert, select

from database.sandbox_db import SandboxOrders, SandboxReplayMark, db_session
from database.sandbox_db import engine as sandbox_engine
from utils.logging import get_logger
from utils.stock_simulator_session import forces_sandbox_routing

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

#: orderid, or "gtt:<leg id>" -> (terms, replay epoch from which bars may fill it)
_since: dict[str, tuple[str, float]] = {}
_PLACING_BAR = 60  # seconds: how far before its mark a stop's bar may start
_restored = False  # the stored marks have been read by this process
_MARKS = SandboxReplayMark.__table__

# One sweep at a time: a tick must not be judged while another thread's sweep is still filling.
_sweep_lock = threading.RLock()
#: set while a sweep is filling from bars: the depth at the replay clock is not the book those bars traded
_from_bars = ContextVar("sandbox_fills_from_bars", default=False)
#: the replay minute the last finished sweep read the bars up to
_swept_minute: int | None = None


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
    return clock_of(status).timestamp()


def clock_of(status: dict) -> datetime:
    """The replay instant a ``replay`` status reply states, zone-aware."""
    stamp = datetime.fromisoformat(status["clock"]["sim_now"])
    return stamp if stamp.tzinfo else IST.localize(stamp)


def _as_text(*values) -> str:
    """One spelling per value, as a row read back after a restart must compare equal."""
    return "|".join(
        str(Decimal(str(v)).normalize()) if isinstance(v, (int, float, Decimal)) else str(v)
        for v in values
    )


def _store(statements) -> None:
    """Write marks on their own connection: never commits what a caller has staged."""
    try:
        with sandbox_engine.begin() as connection:
            for statement in statements:
                connection.execute(statement)
    except Exception:  # the mark stays in memory; only a restart would mark it afresh
        logger.exception("Could not store a replay mark")


def _mark(key: str, terms: str, since: float) -> None:
    _since[key] = (terms, since)
    _store([delete(_MARKS).where(_MARKS.c.key == key), insert(_MARKS).values(key=key, terms=terms, since=since)])


def _forget(keys) -> None:
    keys = list(keys)
    for key in keys:
        _since.pop(key, None)
    if keys:
        _store([delete(_MARKS).where(_MARKS.c.key.in_(keys))])


def _restore() -> None:
    """The marks a previous process left, once; what this one has marked since wins."""
    global _restored
    if _restored:
        return
    with sandbox_engine.connect() as connection:
        for row in connection.execute(select(_MARKS)):
            _since.setdefault(row.key, (row.terms, row.since))
    _restored = True


def _terms(order) -> str:
    return _as_text(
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
            _mark(order.orderid, _terms(order), now)
    except Exception:  # the order is placed; the first sweep marks it instead
        logger.exception(f"Could not read the replay clock for order {order.orderid}")


def _leg_terms(leg) -> str:
    return _as_text(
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
                _mark(f"gtt:{leg.id}", _leg_terms(leg), now)
    except Exception:  # the GTT is placed; the first sweep marks it instead
        logger.exception(f"Could not read the replay clock for GTT {gtt.gtt_id}")


def _bars(symbol: str, exchange: str, since_day: date | None = None) -> list[dict]:
    """The 1m bars from ``since_day`` (default: the replayed day) up to the replay clock, the forming one clipped."""
    from database.auth_db import ApiKeys, decrypt_token
    from services.history_service import get_history

    key = ApiKeys.query.first()
    if key is None:
        return []
    # A window ending today is moved by the replay's history to the day being replayed.
    start = end = datetime.now(IST).date()
    now = replay_now()
    if since_day is not None and now is not None and since_day < datetime.fromtimestamp(now, IST).date():
        start, end = since_day, datetime.fromtimestamp(now, IST).date()  # a past window is served as asked
    ok, response, _status = get_history(
        symbol,
        exchange,
        "1m",
        start.isoformat(),
        end.isoformat(),
        api_key=decrypt_token(key.api_key_encrypted),
        background=True,
    )
    if not ok:
        logger.warning(f"No replay bars for {symbol}: {response.get('message')}")
        return []
    # An untraded strike is never filled or triggered (Trade D685): its flat bars are not prints.
    return sorted((bar for bar in response["data"] if not bar.get("untraded")), key=lambda bar: bar["timestamp"])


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


def _rank(at_open: bool, is_stop: bool) -> tuple[bool, bool]:
    """Which of the levels one bar holds goes first. The path inside a bar is unknown: a level the bar opened
    past traded first, then a stop goes before a target, so the worse exit is the one taken."""
    return not at_open, not is_stop


def _order_rank(order, bar) -> tuple[bool, bool]:
    buy, open_ = order.action == "BUY", Decimal(str(bar["open"]))
    triggering = order.order_status == "trigger pending" or order.price_type == "SL-M"
    level = order.trigger_price if triggering else order.price
    # a trigger waits for the price to come to it from the other side than a limit does
    at_open = open_ >= level if buy == triggering else open_ <= level
    return _rank(at_open, order.price_type in ("SL", "SL-M"))  # a released SL limit is still the stop


def _book(price: Decimal) -> tuple[float, float]:
    """(bid, ask) around a touched price, by the replay quote's one rule."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.quotes import tick_bid_ask

    return tick_bid_ask(float(price))


def sweep(engine) -> None:
    """Fill or trigger the resting orders and GTTs whose level traded inside a replayed bar."""
    with _sweep_lock:
        _judge_bars(engine)


def sweep_new_bar(engine) -> None:
    """Call before judging a price: sweep if a bar has completed since the last sweep.

    A tick or quote shows only where the price is now, so a level an earlier bar reached must fill
    first. Within the forming bar the clipped range is the path the ticks walk.
    """
    with _sweep_lock:
        now = replay_now()
        if now is not None and int(now // 60) != _swept_minute:
            _judge_bars(engine)


def filling_from_bars() -> bool:
    """Whether this fill was reached by a replayed bar; no recorded book belongs to it (D698)."""
    return _from_bars.get()


def _judge_bars(engine) -> None:
    token = _from_bars.set(True)
    try:
        _sweep(engine)
    finally:
        _from_bars.reset(token)


def _sweep(engine) -> None:
    global _swept_minute
    from sandbox import gtt_manager
    from sandbox.book_day import booking_at
    from sandbox.replay_pass import end_previous_pass, of_this_pass
    from sandbox.session_boundary import day_order_lapsed
    from sandbox.squareoff_manager import SquareOffManager

    run_id = end_previous_pass()
    _restore()
    orders = SandboxOrders.query.filter(
        SandboxOrders.order_status.in_(["open", "trigger pending"]),
        SandboxOrders.price_type != "MARKET",
    ).order_by(SandboxOrders.id).all()  # a tie in one bar goes by age, never by the database's row order
    legs = gtt_manager.get_active_legs()
    now = replay_now() if orders or legs else None
    if now is None:
        _forget(_since)
        return

    pending = {order.orderid for order in orders} | {f"gtt:{leg.id}" for leg, _gtt in legs}
    _forget(_since.keys() - pending)

    bars_by_symbol: dict[tuple[str, str], list[dict]] = {}
    square_off = SquareOffManager()
    marked = [since for _terms_, since in _since.values() if since <= now]
    since_day = datetime.fromtimestamp(min(marked), IST).date() if marked else None
    queue: list[tuple[float, tuple, int, SandboxOrders, dict]] = []  # bar time, _rank, table order

    def queue_next(turn: int, order, since: float) -> None:
        """Queue the first bar after `since` whose range reaches the order."""
        for bar in bars_by_symbol[order.symbol, order.exchange]:
            start = bar["timestamp"]
            if not since < start <= now:  # before it rested, or not replayed yet
                continue
            at = datetime.fromtimestamp(start, IST)
            if day_order_lapsed(order, at):
                return  # its session closed before this bar
            cut = square_off.cutoff(order.exchange, at.date()) if order.product == "MIS" else None
            if cut and at.time() >= cut:
                if at.date() < datetime.fromtimestamp(now, IST).date():
                    continue
                return  # squared off by then: the square-off job cancels the order
            if _touch(order, bar) is not None:
                heapq.heappush(queue, (start, _order_rank(order, bar), turn, order, bar))
                return

    for turn, order in enumerate(orders):
        if not of_this_pass(order, run_id):
            continue  # the user's order rests while a replay runs
        terms, since = _since.get(order.orderid, (None, now))
        if terms != _terms(order) or since > now:  # first look, modified, or the replay wrapped
            _mark(order.orderid, _terms(order), now)
            continue
        contract = (order.symbol, order.exchange)
        if contract not in bars_by_symbol:
            bars_by_symbol[contract] = _bars(*contract, since_day)
        queue_next(turn, order, since - _PLACING_BAR if order.order_status == "trigger pending" else since)

    gtts: dict[str, list] = {}
    for leg, gtt in legs:
        if of_this_pass(gtt, run_id):
            gtts.setdefault(gtt.gtt_id, []).append((leg, gtt))
    for turn, rows in enumerate(gtts.values(), start=len(orders)):
        touch = _first_gtt_touch(rows, now, bars_by_symbol, since_day)
        if touch is not None:
            start, rank, leg_id, price = touch
            heapq.heappush(queue, (start, rank, turn, None, (leg_id, price)))

    while queue:  # by bar time: two levels met between looks fill in the order they traded
        start, _, turn, order, bar = heapq.heappop(queue)
        if order is None:  # a GTT leg: fire it, then its child waits like any order
            with booking_at(_traded_at(f"gtt:{bar[0]}", start)):
                child = _fire_leg(*bar, start)
            if child is not None:
                queue_next(turn, child, start)
            continue
        db_session.refresh(order)
        waiting = order.order_status
        if waiting not in ("open", "trigger pending"):
            continue
        price = _touch(order, bar)
        bid, ask = _book(price)
        with booking_at(_traded_at(order.orderid, start)):
            engine._process_order(order, {"ltp": price, "bid": bid, "ask": ask})
        db_session.refresh(order)
        if order.order_status not in ("open", "trigger pending"):
            continue
        if order.order_status != waiting:  # an SL released: its limit waits for later bars
            _mark(order.orderid, _terms(order), start)
        queue_next(turn, order, start)
    _swept_minute = int(now // 60)


def _traded_at(key: str, start: float) -> datetime:
    """When a bar's fill happened: the bar's start, or for the placing bar of a stop the instant it came to rest."""
    return datetime.fromtimestamp(max(start, _since[key][1]), IST)


def _first_gtt_touch(rows: list, now: float, bars_by_symbol: dict, since_day: date | None) -> tuple | None:
    """(bar time, rank, leg id, price) of the leg of one GTT whose trigger a replayed bar reached first.

    Bar by bar, so an OCO's stop and target take the one that traded earlier. When one bar holds
    both, ``_rank`` picks (a SELL's stop is its lower trigger, a BUY's its upper one).
    """
    resting = []
    for leg, gtt in rows:
        key = f"gtt:{leg.id}"
        terms, since = _since.get(key, (None, now))
        if terms != _leg_terms(leg) or since > now:  # first look, modified, or the replay wrapped
            _mark(key, _leg_terms(leg), now)
            continue
        resting.append((leg, gtt, since))
    if not resting:
        return None

    contract = (resting[0][1].symbol, resting[0][1].exchange)
    if contract not in bars_by_symbol:
        bars_by_symbol[contract] = _bars(*contract, since_day)
    for bar in bars_by_symbol[contract]:
        touched = []
        for leg, _gtt, since in resting:
            rising = leg.trigger_direction == "above"
            is_stop = rising == (leg.action == "BUY")
            if not (since - _PLACING_BAR if is_stop else since) < bar["timestamp"] <= now:
                continue
            price = _crossed(leg.trigger_price, rising, bar)
            if price is not None:
                gapped = price != leg.trigger_price
                touched.append((_rank(gapped, is_stop), leg.id, price))
        if touched:
            rank, leg_id, price = min(touched)
            return bar["timestamp"], rank, leg_id, price
    return None


def _fire_leg(leg_id: int, price: Decimal, start: float) -> SandboxOrders | None:
    """Fire a leg against the touched price. Returns its child order if that is left resting."""
    from sandbox import gtt_manager

    bid, ask = _book(price)
    quote = {"ltp": price, "bid": bid, "ask": ask}
    reached = datetime.fromtimestamp(start, IST).replace(tzinfo=None)
    if not (
        gtt_manager.try_claim_trigger(leg_id, at=reached)
        and gtt_manager.fire_leg(leg_id, execution_price=price, quote=quote)
    ):
        return None
    child = SandboxOrders.query.filter_by(gtt_leg_id=leg_id, order_status="open").first()
    if child is not None:  # a limit the touched price did not fill: later bars may
        _mark(child.orderid, _terms(child), start)
    return child
