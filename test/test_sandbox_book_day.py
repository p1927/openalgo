"""A replay's "today" is the replayed day (sandbox/book_day.py): the live day's figures are not
reset by arming one, and going back to a replayed day does not lift what was lost on it."""

from datetime import date, datetime
from decimal import Decimal

import pytest
from test_gthread_sandbox_support import prepare_databases, release_sessions, reset_user

USER = "sandbox_book_day"


@pytest.fixture(autouse=True)
def fresh_account():
    prepare_databases()
    reset_user(USER)
    release_sessions()
    yield
    release_sessions()


def test_live_and_each_replayed_day_keep_their_own_figures(monkeypatch):
    from database.sandbox_db import db_session
    from sandbox import replay_range
    from sandbox.fund_manager import FundManager
    from services.strategy_module.session import IST

    clock = {"now": None}
    monkeypatch.setattr(replay_range, "replay_now", lambda: clock["now"])

    def at(day: date | None):
        clock["now"] = day and IST.localize(datetime.combine(day, datetime.min.time())).timestamp() + 36000

    def lose(amount):
        ok, message = FundManager(USER).release_margin(Decimal("0"), Decimal(-amount), "loss")
        assert ok, message
        db_session.commit()

    def today():
        return FundManager(USER).get_funds()["today_realized_pnl"]

    one, two = date(2026, 6, 29), date(2026, 6, 30)
    at(None)
    lose(100)
    at(one)
    assert today() == 0  # arming a replay shows that day, and resets nothing
    lose(40)
    at(two)
    assert today() == 0
    lose(5)
    at(one)
    assert today() == -40  # back to it: the loss is still there
    at(None)
    assert today() == -145  # the live column is the running session's, as before
