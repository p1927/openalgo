"""Under a replay the strategy day limit, the strategy book's today figure, the order book and the
dated P&L history are of the replayed day (sandbox/book_day.py, Trade D745), and neither side's
losses can be lifted or hidden by the other."""

from datetime import date, datetime
from decimal import Decimal

import pytest
from test_gthread_sandbox_support import prepare_databases, release_sessions, reset_user

USER = "replay_books"
ONE, TWO = date(2026, 6, 29), date(2026, 6, 30)


@pytest.fixture(autouse=True)
def fresh_account():
    from database import strategy_book_db, strategy_module_db

    prepare_databases()
    reset_user(USER)
    strategy_book_db.init_strategy_book_db()
    strategy_module_db.init_db()
    release_sessions()
    yield
    release_sessions()


@pytest.fixture
def at(monkeypatch):
    """at(day) replays that day at 10:00; at(None) is live time."""
    from sandbox import replay_range
    from services.strategy_module.session import IST

    clock = {"now": None}
    monkeypatch.setattr(replay_range, "replay_now", lambda: clock["now"])

    def move(day: date | None):
        clock["now"] = day and IST.localize(datetime(day.year, day.month, day.day, 10)).timestamp()

    return move


def _run(strategy_id: int) -> int:
    from database import strategy_module_db as store

    return int(store.create_run(strategy_id=strategy_id, mode="sandbox", broker="sandbox").id)


def _banked(strategy_id: int, run_id: int = 0) -> float:
    from services.strategy_module import engine

    return engine._session_banked_pnl({"id": strategy_id, "daily_loss_limit_inr": 100}, run_id)


def _finish(run_id: int, pnl: float) -> None:
    from database import strategy_module_db as store

    assert store.finish_run(run_id, "manual", pnl_realized=pnl)


def test_the_day_limit_counts_the_replayed_day_and_keeps_live_apart(at):
    sid = 910001
    at(None)
    _finish(_run(sid), -30)
    at(ONE)
    assert _banked(sid) == 0  # a live loss of another day is not this replay day's
    _finish(_run(sid), -50)
    at(TWO)
    assert _banked(sid) == 0
    at(ONE)
    assert _banked(sid) == -50  # seeking back does not lift it
    at(None)
    assert _banked(sid) == -30  # arming a replay neither reset nor added to the live day


def test_a_run_that_saw_live_and_replay_counts_its_loss_in_both_and_its_profit_in_neither(at):
    for sid, pnl, counted in ((910002, -40, -40), (910003, 40, 0)):
        at(None)
        run_id = _run(sid)
        at(ONE)
        _banked(sid, run_id)  # the tick path: the running run is now on the replayed day too
        _finish(run_id, pnl)
        assert _banked(sid) == counted
        at(None)
        assert _banked(sid) == counted


def test_a_run_counts_on_every_replay_day_it_ran_in(at):
    sid = 910004
    at(ONE)
    run_id = _run(sid)
    at(TWO)
    _banked(sid, run_id)
    _finish(run_id, -20)
    assert _banked(sid) == -20
    at(ONE)
    assert _banked(sid) == -20


def test_the_strategy_book_today_is_the_replayed_day(at):
    from database import strategy_book_db as book

    def fill(orderid, action, price):
        book.record_order_tag(orderid, USER, "s", "ZEEL", "NSE", "NRML", mode=book.SANDBOX)
        book.apply_fill(orderid, 10, price, action, mode=book.SANDBOX)

    def today():
        return sum(
            leg["today_realized_pnl"]
            for leg in book.get_counted_legs(book.SANDBOX, user_id=USER)[0]
        )

    for orderid, action, price, day in (
        ("sb1", "BUY", 100, ONE),
        ("sb2", "SELL", 90, ONE),
        ("sb3", "BUY", 100, TWO),
        ("sb4", "SELL", 99, TWO),
    ):
        at(day)
        fill(orderid, action, price)
    assert today() == -10
    at(ONE)
    assert today() == -100
    at(None)
    assert today() == -110  # the live figure is the running session's, as before


def test_the_order_book_lists_the_replayed_days_orders(at):
    from database.sandbox_db import SandboxOrders, db_session
    from sandbox.order_manager import OrderManager

    for orderid, day in (("ob-one", ONE), ("ob-two", TWO)):
        stamp = datetime(day.year, day.month, day.day, 10)
        db_session.add(
            SandboxOrders(
                orderid=orderid,
                user_id=USER,
                symbol="ZEEL",
                exchange="NSE",
                action="BUY",
                quantity=1,
                price_type="MARKET",
                product="MIS",
                order_status="complete",
                pending_quantity=0,
                broker_timestamp=stamp,
                order_timestamp=datetime.now(),
            )
        )
    db_session.commit()

    def listed():
        ok, response, _status = OrderManager(USER).get_orderbook()
        assert ok
        return {o["orderid"] for o in response["data"]["orders"]}

    at(ONE)
    assert listed() == {"ob-one"}
    at(TWO)
    assert listed() == {"ob-two"}


def test_the_dated_history_under_a_replay_is_of_replayed_days(at):
    from database.sandbox_db import SandboxDailyPnL, db_session
    from sandbox.book_day import daily_pnl_records
    from sandbox.fund_manager import FundManager

    db_session.add(SandboxDailyPnL(user_id=USER, date=date(2026, 12, 1), realized_pnl=7))
    db_session.commit()

    def lose(amount):
        ok, message = FundManager(USER).release_margin(Decimal("0"), Decimal(-amount), "loss")
        assert ok, message
        db_session.commit()

    def history():
        return [(r.date, r.realized_pnl) for r in daily_pnl_records(USER)]

    at(ONE)
    lose(40)
    at(TWO)
    lose(5)
    assert history() == [(TWO, -5), (ONE, -40)]
    at(ONE)
    assert history() == [(ONE, -40)]  # nothing from after the replayed day
    at(None)
    assert history() == [(date(2026, 12, 1), 7)]


def test_an_older_run_table_gains_the_column():
    from sqlalchemy import inspect, text

    from database import strategy_module_db as store

    with store.engine.begin() as conn:
        conn.execute(text("ALTER TABLE sm_strategy_run DROP COLUMN book_days"))
    store.init_db()
    assert "book_days" in {c["name"] for c in inspect(store.engine).get_columns("sm_strategy_run")}
