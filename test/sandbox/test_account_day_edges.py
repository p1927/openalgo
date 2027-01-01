"""The paper account around the square-off time, short sessions and replays. Fake quotes, temporary database."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
import pytz
from sqlalchemy import text

from database.sandbox_db import (
    SandboxDailyPnL,
    SandboxDayFigures,
    SandboxFunds,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
)
from sandbox import catch_up_processor, session_boundary
from sandbox import squareoff_manager as so_mod
from sandbox.order_manager import OrderManager

USER = "day-edge-user"
IST = pytz.timezone("Asia/Kolkata")
QUOTE = {"ltp": 200.0, "bid": 200.0, "ask": 200.0}


@pytest.fixture
def om(monkeypatch):
    init_db()
    monkeypatch.setattr(session_boundary, "market_closed", lambda *a: False)
    monkeypatch.setattr(OrderManager, "_mis_after_square_off_refusal", lambda *a, **k: None)
    for model in (
        SandboxOrders,
        SandboxPositions,
        SandboxFunds,
        SandboxTrades,
        SandboxDayFigures,
        SandboxDailyPnL,
    ):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()
    manager = OrderManager(USER)
    manager.fund_manager.initialize_funds()
    yield manager
    db_session.rollback()  # the suite shares one database: leave no row for other tests
    for model in (SandboxOrders, SandboxPositions, SandboxTrades, SandboxDailyPnL):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def _buy(om, product="MIS"):
    ok, body, _ = om.place_order(
        {
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": "BUY",
            "quantity": 10,
            "price_type": "MARKET",
            "product": product,
        },
        prefetched_quote=QUOTE,
    )
    assert ok, body
    return body["orderid"]


def _row():
    db_session.expire_all()
    return SandboxPositions.query.filter_by(user_id=USER).one()


def test_a_restart_the_next_morning_squares_off_yesterdays_mis(om, monkeypatch):
    """No login, so no catch-up ran, and the sweep's own memory of yesterday is gone."""
    _buy(om)
    old = datetime.utcnow() - timedelta(days=2)
    db_session.execute(
        text("UPDATE sandbox_positions SET updated_at = :t WHERE user_id = :u"),
        {"t": old, "u": USER},
    )
    db_session.commit()
    monkeypatch.setattr(
        catch_up_processor, "_missed_square_off", lambda p, t: (datetime.now() - timedelta(days=1), Decimal("210"))
    )
    morning = IST.localize(datetime.combine(datetime.now(IST).date(), time(10, 0)))
    monkeypatch.setattr(so_mod, "expiry_reference_now", lambda: morning)
    so_mod.SquareOffManager().check_and_square_off()
    assert _row().quantity == 0
    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    assert (funds.realized_pnl, funds.today_realized_pnl, funds.used_margin) == (100, 0, 0)


@pytest.mark.parametrize(
    ("window", "cutoff"),
    [
        ((time(9, 15), time(15, 30)), time(15, 15)),  # a normal day keeps the configured time
        ((time(13, 45), time(14, 45)), time(14, 30)),  # closes before it
        ((time(18, 0), time(19, 15)), time(19, 0)),  # opens after it
        (None, time(15, 15)),
    ],
)
def test_the_square_off_follows_a_short_session(monkeypatch, window, cutoff):
    day = date(2026, 10, 20)

    def session(_day, _exchange):
        if window is None:
            return None
        start_end = window
        start, end = (IST.localize(datetime.combine(day, t)).timestamp() * 1000 for t in window)
        return {
            "start_ms": start,
            "end_ms": end,
            "is_special": start_end != (time(9, 15), time(15, 30)),
        }

    monkeypatch.setattr(so_mod, "get_effective_session_window", session)
    assert so_mod.SquareOffManager().cutoff("NSE", day) == cutoff


def _as_replay(orderid):
    SandboxOrders.query.filter_by(orderid=orderid).update({"replay_run_id": "run-1"})
    db_session.commit()


def test_the_live_history_row_leaves_a_replays_position_and_charges_out(om, monkeypatch):
    from sandbox.squareoff_thread import capture_daily_pnl_snapshot

    replayed = _buy(om)
    row = _row()
    row.replay_run_id, row.pnl = "run-1", Decimal("500")
    db_session.commit()
    monkeypatch.setattr(catch_up_processor, "is_pnl_snapshot_day", lambda day: True)
    capture_daily_pnl_snapshot()
    db_session.expire_all()
    saved = SandboxDailyPnL.query.filter_by(user_id=USER, date=datetime.now().date()).one()
    assert (saved.positions_unrealized_pnl, saved.total_mtm) == (0, 0)

    _as_replay(replayed)
    yesterday = datetime.now() - timedelta(days=1)
    db_session.execute(
        text(
            "UPDATE sandbox_trades SET trade_timestamp = :t, total_charges = 7 WHERE user_id = :u"
        ),
        {"t": yesterday.replace(hour=12), "u": USER},
    )
    db_session.commit()
    SandboxDailyPnL.query.filter_by(user_id=USER).delete()
    db_session.commit()
    catch_up_processor.catch_up_daily_pnl_snapshot()
    db_session.expire_all()
    missed = SandboxDailyPnL.query.filter_by(user_id=USER, date=yesterday.date()).first()
    assert missed is None or missed.charges == 0

def _day_figures(day, realized, replayed=False):
    db_session.add(
        SandboxDayFigures(
            user_id=USER, day=day, realized_pnl=Decimal(realized), charges=0, replayed=replayed
        )
    )
    db_session.commit()


def test_backfill_covers_every_missed_trading_day_and_no_replayed_one(om, monkeypatch):
    """A week of downtime, and a T+1 sale booked to an earlier day, still reach the history;
    a replayed day's figures do not."""
    monkeypatch.setattr(catch_up_processor, "is_pnl_snapshot_day", lambda day: True)
    today = datetime.now().date()
    last, live_gap, replay_gap, yesterday = (today - timedelta(days=n) for n in (5, 4, 3, 1))
    db_session.add(SandboxDailyPnL(user_id=USER, date=last, realized_pnl=1, total_mtm=1))
    db_session.commit()
    _day_figures(live_gap, "250.00")
    _day_figures(replay_gap, "999.00", replayed=True)
    _day_figures(yesterday, "40.00")

    catch_up_processor.catch_up_daily_pnl_snapshot()
    db_session.expire_all()

    rows = {r.date: r for r in SandboxDailyPnL.query.filter_by(user_id=USER).all()}
    assert rows[live_gap].realized_pnl == Decimal("250.00")
    assert rows[yesterday].realized_pnl == Decimal("40.00")
    assert replay_gap not in rows  # replayed figures are no live snapshot
    assert rows[last].realized_pnl == 1  # an existing snapshot is left alone


def test_a_replay_booking_marks_its_day_as_replayed(om):
    from sandbox.book_day import live_session_day, record_day_figures

    replay_day, live_day = date(2025, 3, 3), live_session_day()
    record_day_figures(USER, Decimal("5"), Decimal("0"), replay_day)
    record_day_figures(USER, Decimal("7"), Decimal("0"), None)
    db_session.commit()
    flags = {r.day: r.replayed for r in SandboxDayFigures.query.filter_by(user_id=USER).all()}
    assert flags[replay_day] is True
    assert flags[live_day] is False

