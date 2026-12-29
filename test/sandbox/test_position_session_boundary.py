"""Sandbox position book: the session boundary must be compared in the DB's clock.

``sandbox_positions.updated_at`` is written by ``func.now()`` — UTC on the
default SQLite database. ``get_open_positions()`` used to build the session
boundary from naive *local* wall time, so on any host whose timezone is not
UTC the two clocks are mixed and positions last updated inside the UTC-offset
window (for IST, anything before 08:30 local: overnight crypto and
international-market trades) were silently dropped from the position book
(#1789).
"""

import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

# Repo root on the path before importing: test/sandbox/ is itself a package
# named "sandbox", so without this the import below resolves to this test
# package rather than the real one.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sandbox.session_boundary import last_session_expiry_utc  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")


class TestBoundaryConversion:
    """The boundary is a host wall-clock time resolved into naive UTC."""

    def test_utc_host_matches_naive_wall_clock(self):
        now = datetime(2026, 8, 12, 14, 7, tzinfo=UTC)
        assert last_session_expiry_utc("03:00", now) == datetime(2026, 8, 12, 3, 0)

    def test_afternoon_on_ist_host_is_previous_day_utc(self):
        # 14:07 IST == 08:37 UTC; the most recent 03:00 IST is 21:30 UTC the
        # day before. The old naive comparison used 03:00 as a raw wall value
        # and wrongly cut off updates from 21:30–03:00 UTC.
        now = datetime(2026, 8, 12, 14, 7, tzinfo=IST)
        assert last_session_expiry_utc("03:00", now) == datetime(2026, 8, 11, 21, 30)

    def test_before_expiry_on_ist_host_rolls_back_another_day(self):
        # 01:00 IST is still the previous trading session.
        now = datetime(2026, 8, 12, 1, 0, tzinfo=IST)
        assert last_session_expiry_utc("03:00", now) == datetime(2026, 8, 10, 21, 30)

    def test_negative_offset_host(self):
        # 03:00 EDT (August, UTC-4) == 07:00 UTC the same day.
        now = datetime(2026, 8, 12, 14, 7, tzinfo=NY)
        assert last_session_expiry_utc("03:00", now) == datetime(2026, 8, 12, 7, 0)

    def test_offset_subtracted_for_every_timezone(self):
        """Boundary(UTC) == boundary wall time minus the host offset."""
        for tz, offset_hours in ((UTC, 0), (IST, 5.5), (NY, -4)):
            now = datetime(2026, 8, 12, 14, 7, tzinfo=tz)
            resolved = last_session_expiry_utc("03:00", now)
            naive_today = datetime(2026, 8, 12, 3, 0)
            assert resolved == naive_today - timedelta(hours=offset_hours)


TEST_USER = "TEST_SB_BOUNDARY_1"


@pytest.fixture()
def positions_around_boundary():
    """Rows straddling the session boundary, so the assertions hold whatever
    wall clock and host timezone the suite runs under."""
    from database.sandbox_db import SandboxPositions, db_session

    SandboxPositions.query.filter_by(user_id=TEST_USER).delete()
    db_session.commit()

    # The position manager resolves 03:00 in IST (the trading session's zone), whatever the host's is.
    boundary = last_session_expiry_utc("03:00", datetime.now(IST))
    rows = [
        # Open MIS updated after the UTC boundary -> current session, shown.
        SandboxPositions(
            user_id=TEST_USER,
            symbol="SBTEST1",
            exchange="NSE",
            product="MIS",
            quantity=10,
            average_price=Decimal("100"),
            updated_at=boundary + timedelta(minutes=30),
        ),
        # Open MIS the square-off could not fill: it still holds margin, shown.
        SandboxPositions(
            user_id=TEST_USER,
            symbol="SBTEST2",
            exchange="NSE",
            product="MIS",
            quantity=10,
            average_price=Decimal("100"),
            updated_at=boundary - timedelta(minutes=30),
        ),
        # Open NRML updated before the boundary -> carried forward, shown.
        SandboxPositions(
            user_id=TEST_USER,
            symbol="SBTEST3",
            exchange="NSE",
            product="NRML",
            quantity=10,
            average_price=Decimal("100"),
            updated_at=boundary - timedelta(minutes=30),
        ),
        # Closed long ago with no today-PnL -> hidden.
        SandboxPositions(
            user_id=TEST_USER,
            symbol="SBTEST4",
            exchange="NSE",
            product="MIS",
            quantity=0,
            average_price=Decimal("100"),
            updated_at=boundary - timedelta(minutes=30),
        ),
    ]
    db_session.add_all(rows)
    db_session.commit()
    yield boundary
    SandboxPositions.query.filter_by(user_id=TEST_USER).delete()
    db_session.commit()


def test_position_book_filters_on_the_utc_boundary(positions_around_boundary):
    """get_open_positions() keeps exactly the rows the UTC boundary admits."""
    from sandbox.position_manager import PositionManager

    success, response, status = PositionManager(TEST_USER).get_open_positions(update_mtm=False)
    assert success is True and status == 200
    shown = {row["symbol"] for row in response["data"]}
    assert shown == {"SBTEST1", "SBTEST2", "SBTEST3"}


def test_order_book_keeps_a_resting_order_from_an_earlier_session():
    from database.sandbox_db import SandboxOrders, db_session
    from sandbox.order_manager import OrderManager

    SandboxOrders.query.filter_by(user_id=TEST_USER).delete()
    old = datetime.now() - timedelta(days=3)
    for orderid, status in (("sb-old-open", "open"), ("sb-old-done", "complete")):
        db_session.add(SandboxOrders(
            orderid=orderid, user_id=TEST_USER, symbol="SBTEST2", exchange="NSE", action="SELL", quantity=10,
            price_type="MARKET", product="MIS", order_status=status, filled_quantity=0, pending_quantity=10,
            order_timestamp=old, update_timestamp=old,
        ))
    db_session.commit()
    try:
        _ok, response, _status = OrderManager(TEST_USER).get_orderbook()
        assert [row["orderid"] for row in response["data"]["orders"]] == ["sb-old-open"]
    finally:
        SandboxOrders.query.filter_by(user_id=TEST_USER).delete()
        db_session.commit()


def test_marking_a_position_keeps_its_last_fill_time(positions_around_boundary, monkeypatch):
    """The catch-up square-off finds a left-over MIS by updated_at: showing its price must not move it."""
    from database.sandbox_db import SandboxPositions
    from sandbox.position_manager import PositionManager

    boundary = positions_around_boundary
    quote = {"ltp": 105}
    monkeypatch.setattr(PositionManager, "_fetch_quote", lambda *a: quote)
    monkeypatch.setattr(PositionManager, "_fetch_quotes_from_websocket", lambda *a: {})
    monkeypatch.setattr(
        PositionManager,
        "_fetch_quotes_batch",
        lambda self, symbols: {s: quote for s in symbols},
    )
    manager = PositionManager(TEST_USER)
    assert manager.get_open_positions(update_mtm=True)[0]
    manager.get_position_for_symbol("SBTEST3", "NSE", "NRML")

    rows = SandboxPositions.query.filter_by(user_id=TEST_USER).populate_existing().all()
    stale = {row.symbol: row for row in rows if row.symbol in ("SBTEST2", "SBTEST3")}
    assert {float(row.ltp) for row in stale.values()} == {105.0}
    assert {row.updated_at for row in stale.values()} == {boundary - timedelta(minutes=30)}


def _scheduled_daily_reset():
    """The job `_schedule_square_off_jobs` registers for SESSION_EXPIRY_TIME."""
    from sandbox.squareoff_thread import _schedule_square_off_jobs

    jobs = {}

    class Scheduler:
        def add_job(self, func, *args, **kwargs):
            jobs[kwargs["id"]] = func
            return SimpleNamespace(id=kwargs["id"])

    _schedule_square_off_jobs(Scheduler())
    jobs["daily_pnl_reset"]()


def _catch_up_daily_reset():
    from sandbox.catch_up_processor import catch_up_daily_pnl_reset

    catch_up_daily_pnl_reset()


@pytest.mark.parametrize("reset", [_scheduled_daily_reset, _catch_up_daily_reset])
def test_the_daily_pnl_reset_keeps_the_last_fill_time(positions_around_boundary, reset):
    """A reset is not a fill: a left-over MIS stamped "now" is never squared off by the catch-up."""
    from database.sandbox_db import SandboxPositions, db_session

    boundary = positions_around_boundary
    SandboxPositions.query.filter_by(user_id=TEST_USER, symbol="SBTEST2").update(
        {"today_realized_pnl": Decimal("5"), "updated_at": boundary - timedelta(minutes=30)}
    )
    db_session.commit()

    reset()

    row = SandboxPositions.query.filter_by(user_id=TEST_USER, symbol="SBTEST2").populate_existing().one()
    assert row.today_realized_pnl == 0
    assert row.updated_at == boundary - timedelta(minutes=30)
