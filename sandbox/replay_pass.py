"""What each replay may touch in the sandbox (stock_simulator only; Trade D632).

Every order, GTT, position and holding carries ``replay_run_id``, the pass that made it:

- NULL: live market time. The user's.
- ``FALLBACK``: the automatic market-closed replay. The user's too, and in live time it behaves
  like any NULL row.
- the simulator's run id (``(window, epoch)``, ADD stock_simulator): an **explicit** replay.

Only the last is ever cancelled or sold here. ``end_previous_pass()`` cancels the resting orders and
GTTs, and closes the positions, of an explicit run other than the current one (wrap, re-arm, disarm,
fallback, market open alike), at the last price the sandbox saw; the flat row stays so books show
the close, and a ``REPLAYEND-`` trade row (no charges) records it in the Trade Book. The close is
booked to the day the position was traded (the later of its last fill and the last instant the
pass was seen at), never to the day or the live session that found it ended (D749). A Sandbox
strategy run holding it ends that leg (``services/strategy_module/replay_end.py``).

While a replay runs, explicit or fallback, only its own rows are filled, triggered, squared off or
repriced (``of_this_pass``), and it may not trade into what it may not touch
(``held_contract_refusal``). A fill in live time makes the row a live one.

Called by everything that places, fills, reads or squares off the book.

# ponytail: "last price" is the row's ltp (the last fill or MTM read), not the tape's close of the
# ending pass; read the tape at that instant if the difference ever matters.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime

from sqlalchemy import delete, insert, or_, select

from database.sandbox_db import (
    SandboxGTT,
    SandboxGTTLeg,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxReplaySeen,
    db_session,
)
from database.sandbox_db import engine as sandbox_engine
from utils.logging import get_logger
from utils.stock_simulator_session import forces_sandbox_routing

logger = get_logger(__name__)

_lock = threading.Lock()

#: The stamp of the automatic market-closed replay.
FALLBACK = "fallback"

#: The pass the latest `end_previous_pass` call saw. Read under the locks instead of asking the simulator again there.
_latest_pass: str | None = None

#: run id -> the last instant (IST) of its replay clock seen here; stored once a minute for a restart
_last_seen: dict[str, datetime] = {}
_SEEN = SandboxReplaySeen.__table__


def _note_seen(run_id: str, at: datetime) -> None:
    before = _last_seen.get(run_id)
    _last_seen[run_id] = at
    if before is not None and before.replace(second=0, microsecond=0) == at.replace(second=0, microsecond=0):
        return
    try:  # its own connection: never commits what a caller has staged
        with sandbox_engine.begin() as connection:
            connection.execute(delete(_SEEN).where(_SEEN.c.run_id == run_id))
            connection.execute(insert(_SEEN).values(run_id=run_id, seen=at))
    except Exception:
        _last_seen.pop(run_id)  # written again at the next look
        logger.exception(f"Could not store the last instant of replay {run_id}")


def _seen_at(run_id: str) -> datetime | None:
    if run_id in _last_seen:
        return _last_seen[run_id]
    with sandbox_engine.connect() as connection:
        return connection.execute(select(_SEEN.c.seen).where(_SEEN.c.run_id == run_id)).scalar()


def is_explicit(stamp: str | None) -> bool:
    return stamp not in (None, FALLBACK)


def _users(model):
    """Rows the user made, in live time or under the fallback."""
    return or_(model.replay_run_id.is_(None), model.replay_run_id == FALLBACK)


def run_id_of_status(status: dict) -> str | None:
    """The pass a simulator status describes: None in live time, FALLBACK while the market is closed and
    nothing is armed, else the explicit replay's run id. Raises when an explicit replay reports none."""
    if status.get("mode") == "live":
        return None
    if status.get("reason") != "explicit":
        return FALLBACK
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.sim_runs import simulation_run_id

    run_id = simulation_run_id(status)
    if not run_id:
        raise RuntimeError("an explicit replay reports no run id")
    return run_id


#: What a screen names for live market time, which has no run id.
LIVE_PASS = "live"


def pass_token(run_id: str | None) -> str:
    """The name of a pass a screen sends back with an order: the run id, FALLBACK, or LIVE_PASS."""
    return run_id or LIVE_PASS


def stale_pass_refusal(run_id: str | None, named: str | None) -> str | None:
    """Why an order composed under pass ``named`` is refused now that ``run_id`` is running; None when it is
    still the same pass, or names none (a request that names no pass follows the current one)."""
    if named is None or named == pass_token(run_id):
        return None
    return (
        "The replay changed since this order was prepared, so it was not sent. "
        "Check the new day and prices, then place the order again."
    )


def _current_run_id() -> str | None:
    """The pass now running: None in live time (or when the simulator is not the broker), FALLBACK
    while the market is closed and nothing is armed (stopped included), else the explicit replay's
    run id. Raises when it cannot be asked: an order of unknown pass must not fill."""
    if not forces_sandbox_routing():
        return None
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.integration import simulator_status

    status = simulator_status()
    run_id = run_id_of_status(status)
    if run_id not in (None, FALLBACK) and (status.get("clock") or {}).get("sim_now"):
        from sandbox.book_day import IST
        from sandbox.replay_range import clock_of

        _note_seen(run_id, clock_of(status).astimezone(IST).replace(tzinfo=None))
    return run_id


def cache_pass() -> str:
    """The pass a read cache keys on, so a re-arm, date change or seek never serves the last pass's prices.
    A pass that cannot be asked gets a token no other read shares: that read is not served from a cache."""
    try:
        return pass_token(_current_run_id())
    except Exception:
        logger.exception("Could not ask the replay pass; this read is not cached")
        return f"unknown-{uuid.uuid4().hex}"


def of_this_pass(row, run_id: str | None) -> bool:
    """May the market of pass ``run_id`` fill, square off or reprice this row? Live time: any."""
    return run_id is None or row.replay_run_id == run_id


def current_run_id() -> str | None:
    """The pass now running (``_current_run_id``)."""
    return _current_run_id()


def of_current_pass(row) -> bool:
    return of_this_pass(row, _current_run_id())


def may_settle_expired(row, run_id: str | None) -> bool:
    """May this expired position be settled now? A row of the running pass, or a live-made one while the simulator
    is ``off`` (stopped, market closed): the clock is then the wall clock and no replay runs to protect it from.

    ``run_id`` is ``current_run_id()``, asked before the caller claims the row: asking stores the replay's last
    instant on its own connection, which a caller already writing would block until SQLite gives up."""
    if of_this_pass(row, run_id):
        return True
    if run_id != FALLBACK or row.replay_run_id is not None:
        return False
    from trade_integrations.stock_simulator.integration import simulator_status

    return simulator_status().get("mode") == "off"


def held_contract_refusal(
    run_id: str | None, user_id: str, symbol: str, exchange: str, product: str
) -> str | None:
    """Why the replay of pass ``run_id`` may not trade this: the fill would change a row it must
    leave alone. An explicit replay keeps off the whole contract; the fallback off what was made in
    live time and the order would net into (the same product, or for CNC the holding)."""
    if run_id is None:
        return None
    contract = {"user_id": user_id, "symbol": symbol, "exchange": exchange}
    positions = SandboxPositions.query.filter_by(**contract).filter(SandboxPositions.quantity != 0)
    holdings = SandboxHoldings.query.filter_by(**contract).filter(SandboxHoldings.quantity != 0)
    if run_id == FALLBACK:
        held = positions.filter_by(product=product, replay_run_id=None).first() or (
            product == "CNC" and holdings.filter_by(replay_run_id=None).first()
        )
        if not held:
            return None
        return (
            f"You hold {symbol} from live market time, so the market-closed replay cannot trade it. "
            "Trade it when the market opens."
        )
    if not (positions.filter(_users(SandboxPositions)).first() or holdings.first()):
        return None
    return (
        f"You already hold {symbol} from outside this replay, so the replay cannot trade it. "
        "Trade it after the replay ends, or replay with a contract you do not hold."
    )


def _stale(model, run_id, criterion):
    query = model.query.filter(~_users(model), criterion)
    if run_id is not None:
        query = query.filter(model.replay_run_id != run_id)
    return query.all()


def _stale_rows(run_id):
    return (
        _stale(SandboxOrders, run_id, SandboxOrders.order_status.in_(["open", "trigger pending"])),
        _stale(SandboxGTT, run_id, SandboxGTT.gtt_status == "active"),
        _stale(SandboxPositions, run_id, SandboxPositions.quantity != 0),
    )


def gtt_stamp(leg_id: int) -> str | None:
    """A GTT's child order belongs to whoever placed the GTT, not to whoever is watching."""
    return (
        db_session.query(SandboxGTT.replay_run_id)
        .join(SandboxGTTLeg, SandboxGTTLeg.gtt_id == SandboxGTT.gtt_id)
        .filter(SandboxGTTLeg.id == leg_id)
        .scalar()
    )


def end_previous_pass() -> str | None:
    """Cancel and close what an explicit replay pass other than the current one left behind.
    Returns the pass now running (``_current_run_id``), asked once, before any lock is taken."""
    global _latest_pass
    run_id = _current_run_id()  # the only ask of the simulator: an HTTP call, never made under a lock
    _latest_pass = run_id
    if not any(_stale_rows(run_id)):
        return run_id

    from sandbox.execution_engine import ExecutionEngine
    from sandbox.fund_manager import FundManager

    # Position lock first: a fill already holds it when it calls here. The funds lock, as at expiry
    # settlement, is held until each closed row is committed with the margin it releases.
    with ExecutionEngine._position_lock, FundManager._lock, _lock:
        run_id = _latest_pass  # the newest pass any caller saw: another caller may have moved on meanwhile
        orders, gtts, positions = _stale_rows(run_id)
        failure = _cancel_resting(orders, gtts)
        for position in positions:  # one order that will not cancel must not keep these open
            _close(position)
        if failure:
            raise RuntimeError(failure)
    # Outside the locks: a Sandbox strategy run holding one of them is told, as it got no fill.
    from services.strategy_module import replay_end

    replay_end.settle(run_id)
    return run_id


def _cancel_resting(orders, gtts) -> str | None:
    """Cancel every resting order and GTT; the message of the failures, None when all were cancelled."""
    from sandbox.gtt_manager import GTTManager
    from sandbox.order_manager import OrderManager

    logger.info(f"Replay pass ended: cancelling {len(orders)} resting orders and {len(gtts)} GTTs")
    why = "Cancelled: its replay ended (another day, a new pass or a stop)"
    cancels = [(OrderManager(o.user_id).cancel_order, (o.orderid, why)) for o in orders]
    cancels += [(GTTManager(g.user_id).cancel_gtt, (g.gtt_id,)) for g in gtts]
    failures = []
    for cancel, args in cancels:
        ok, response, _status = cancel(*args)
        if not ok:
            # The row stays stale: the next call retries, and nothing fills meanwhile.
            failures.append(f"could not cancel {args[0]} of the ended pass: {response}")
    return "; ".join(failures) or None


def _close(position) -> None:
    """Close one replay position, booking its P&L to the day it was traded; the flat row stays."""
    from sandbox.book_day import booking_at, last_fill_at

    at = max(
        filter(None, (last_fill_at(position), _seen_at(position.replay_run_id))), default=None
    )
    with booking_at(at):
        _book_close(position)


def _book_close(position) -> None:
    from sandbox.charge_manager import stage_close_trade
    from sandbox.position_manager import (
        _notify_position_feed_closed,
        claim_position_for_settlement,
        close_position_row,
        tell_strategy_book,
    )

    db_session.refresh(position)
    if not position.quantity:
        return
    if not claim_position_for_settlement(position, position.quantity):
        db_session.rollback()
        return  # settled or changed elsewhere; still stale, so the next call looks again
    quantity = position.quantity
    price = close_position_row(
        position, position.ltp or position.average_price, "replay pass ended"
    )
    stage_close_trade(position, quantity, price, expiry=False)
    feed = (position.user_id, position.symbol, position.exchange)
    db_session.commit()
    tell_strategy_book(position, quantity, price)

    if not (
        SandboxPositions.query.filter_by(user_id=feed[0], symbol=feed[1], exchange=feed[2])
        .filter(SandboxPositions.quantity != 0)
        .count()
    ):
        _notify_position_feed_closed(*feed)
