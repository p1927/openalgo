"""Which trading day the sandbox books' "today" is: the replayed day under a stock_simulator replay
(Trade D745), else the live session. The one answer for day P&L, day charges, the position rows'
today figure and the Trade Book. The session day itself is ``session.session_day``.

Live reads keep the funds row's ``today_*`` columns, which the SESSION_EXPIRY_TIME reset zeroes;
only a live booking is added to them, so a replay's result never shows in the live day (D749).
A replay reads ``sandbox_day_figures``, which every booking is added to and nothing but a funds
reset clears: seeking or re-arming within a replay day cannot lift its loss, and arming a replay
resets nothing of the live day's.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import func, insert, update

from database.sandbox_db import (
    SandboxDailyPnL,
    SandboxDayFigures,
    SandboxFunds,
    SandboxFundsDay,
    SandboxHoldings,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from sandbox import replay_range
from sandbox.replay_pass import is_explicit
from services.strategy_module.session import IST, session_day

ZERO = Decimal("0.00")


#: set while the close of an ended replay pass is booked: the instant (IST) it belongs to
_booking_at: ContextVar[datetime | None] = ContextVar("sandbox_booking_at", default=None)


@contextmanager
def booking_at(at: datetime | None):
    """Book what is committed inside as of replay instant ``at``; None changes nothing."""
    token = _booking_at.set(at)
    try:
        yield
    finally:
        _booking_at.reset(token)


def booking_instant() -> datetime | None:
    return _booking_at.get()


def replay_day() -> date | None:
    """The replayed trading day, or None in live time."""
    at = _booking_at.get()
    if at is not None:
        return session_day(at)
    now = replay_range.replay_now()
    return None if now is None else session_day(datetime.fromtimestamp(now, IST))


def stamped_on(broker_stamp, wall_stamp, day: date):
    """SQL: is this order or fill of replay ``day``, by the broker's clock (the replay's)?"""
    return func.date(func.coalesce(broker_stamp, wall_stamp)) == day.isoformat()


def mark_account(funds, live=True) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(positions unrealized, holdings unrealized, P&L of holding sales not yet settled, portfolio
    value) for a funds row. Value = cash + margin + holdings at cost + all three P&L figures.

    A holding sold today is a negative CNC row until T+1: its P&L is already fixed, so it is taken
    out of both unrealized figures. The third figure counts only sales of this live session.
    ``live``: leave an explicit replay's positions out, as the live day's history does (D749).
    """
    mine = {"user_id": funds.user_id}
    positions = (
        SandboxPositions.query.filter_by(**mine).filter(SandboxPositions.quantity != 0).all()
    )
    if live:
        positions = [p for p in positions if not is_explicit(p.replay_run_id)]
    holdings = {
        (h.symbol, h.exchange, "CNC"): h  # a holding is a delivery position
        for h in SandboxHoldings.query.filter_by(**mine).filter(SandboxHoldings.quantity != 0)
    }
    unrealized = sum((Decimal(str(p.pnl or 0)) for p in positions), ZERO)
    held = sum((Decimal(str(h.pnl or 0)) for h in holdings.values()), ZERO)
    cost = sum((h.quantity * h.average_price for h in holdings.values()), ZERO)
    sold_today = sold_earlier = ZERO
    for p in positions:
        h = holdings.get((p.symbol, p.exchange, p.product))
        if p.quantity >= 0 or h is None:
            continue
        sold = min(-p.quantity, h.quantity)
        profit = ((p.average_price - h.average_price) * sold).quantize(ZERO)
        unrealized -= Decimal(str(p.pnl or 0))
        held -= (Decimal(str(h.pnl or 0)) * sold / h.quantity).quantize(ZERO)
        last = _last_trade(p)
        if last is None or session_day(last.trade_timestamp) == live_session_day():
            sold_today += profit
        else:
            sold_earlier += profit
    value = (
        funds.available_balance
        + funds.used_margin
        + cost
        + unrealized
        + held
        + sold_today
        + sold_earlier
    ).quantize(ZERO)
    return unrealized, held, sold_today, value


def daily_pnl_records(user_id: str, limit: int | None = None) -> list[SandboxDailyPnL]:
    """The dated P&L history, newest first: the live snapshots, or under a replay the replayed days
    up to the one on the clock. Those are unsaved rows built from the day figures: realized and
    charges, nothing unrealized, and today's portfolio value (as the missed-snapshot catch-up does)."""
    day = replay_day()
    if day is None:
        query = SandboxDailyPnL.query.filter_by(user_id=user_id).order_by(
            SandboxDailyPnL.date.desc()
        )
        return query.limit(limit).all()
    funds = SandboxFunds.query.filter_by(user_id=user_id).first()
    held = mark_account(funds, live=False)[3] if funds else ZERO
    query = SandboxDayFigures.query.filter(
        SandboxDayFigures.user_id == user_id, SandboxDayFigures.day <= day
    ).order_by(SandboxDayFigures.day.desc())
    return [
        SandboxDailyPnL(
            user_id=user_id,
            date=row.day,
            realized_pnl=row.realized_pnl,
            positions_unrealized_pnl=ZERO,
            holdings_unrealized_pnl=ZERO,
            total_mtm=row.realized_pnl,
            charges=row.charges,
            portfolio_value=held,
        )
        for row in query.limit(limit).populate_existing().all()
    ]


def record_day_figures(
    user_id: str, realized: Decimal, charges: Decimal, replayed: date | None
) -> None:
    """Add a booking to its trading day (``replayed``, else the live session); the caller commits.
    A live one also dates the funds row's today_* columns."""
    if not realized and not charges:
        return
    if not replayed:
        day = live_session_day()
        dated = db_session.execute(
            update(SandboxFundsDay).where(SandboxFundsDay.user_id == user_id).values(day=day),
            execution_options={"synchronize_session": False},
        )
        if not dated.rowcount:
            db_session.execute(insert(SandboxFundsDay).values(user_id=user_id, day=day))
    day = replayed or live_session_day()
    # Statements, not a flush: the caller's half-built fill stays pending until its commit.
    # The funds write before this holds the write lock, so no other writer adds the row in between.
    table = SandboxDayFigures
    added = db_session.execute(
        update(table)
        .where(table.user_id == user_id, table.day == day)
        .values(realized_pnl=table.realized_pnl + realized, charges=table.charges + charges),
        execution_options={"synchronize_session": False},
    )
    if not added.rowcount:
        db_session.execute(
            insert(table).values(
                user_id=user_id,
                day=day,
                realized_pnl=realized,
                charges=charges,
                replayed=bool(replayed),
            )
        )


def live_session_day() -> date:
    return session_day(datetime.now(IST))


def figures_day(user_id: str) -> date | None:
    """The session the funds row's today_* columns were last booked in."""
    return db_session.query(SandboxFundsDay.day).filter(SandboxFundsDay.user_id == user_id).scalar()


def live_today_figures(funds) -> tuple[Decimal, Decimal]:
    """(realized P&L, charges) of the live session: zero when the row's figures are an earlier one's."""
    if figures_day(funds.user_id) not in (None, live_session_day()):
        return ZERO, ZERO
    return Decimal(str(funds.today_realized_pnl or 0)), Decimal(str(funds.today_charges or 0))


def today_figures(funds) -> tuple[Decimal, Decimal]:
    """(realized P&L, charges) of the books' today, for a funds row."""
    day = replay_day()
    if day is None:
        return live_today_figures(funds)
    row = (
        SandboxDayFigures.query.filter_by(user_id=funds.user_id, day=day)
        .populate_existing()
        .first()
    )
    return (row.realized_pnl, row.charges) if row else (ZERO, ZERO)


def of_another_day(position, day: date | None) -> bool:
    """Under a replay (``day``), was the row last filled on another trading day? Its today figure
    is then not today's. The row's own timestamps are wall time, so its last trade says."""
    if day is None:
        return False
    last = last_fill_at(position)
    return last is not None and session_day(last) != day


def last_fill_at(position) -> datetime | None:
    """When the row was last filled, by the broker's clock."""
    last = _last_trade(position)
    # both stamps are stored as IST wall time
    return (last.broker_timestamp or last.trade_timestamp) if last else None


def _last_trade(position):
    return (
        SandboxTrades.query.filter_by(
            user_id=position.user_id,
            symbol=position.symbol,
            exchange=position.exchange,
            product=position.product,
        )
        .order_by(SandboxTrades.id.desc())
        .first()
    )


def roll_position_day(position) -> None:
    """Call before a fill's trade row is added: a new day (live session or replay day) starts the row's
    figure at zero, whether or not the reset job or a positionbook read got there first."""
    day = replay_day()
    if day is None:
        last = _last_trade(position)  # live: the wall clock's session, not a replay stamp
        stale = last is not None and session_day(last.trade_timestamp) != live_session_day()
    else:
        stale = of_another_day(position, day)
    if stale:
        position.today_realized_pnl = ZERO
