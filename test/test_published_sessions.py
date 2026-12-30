"""Trade fork: the NSE sessions published in Trade's calendar file are in this calendar too, so paper
trades the special sessions a replay trades."""

import sqlite3
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

from database import market_calendar_db as calendar

pytest.importorskip("nautilus_openalgo_bridge.config")


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'calendar.db'}")
    session = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(calendar, "engine", engine)
    monkeypatch.setattr(calendar, "db_session", session)
    previous_query = calendar.Base.__dict__["query"]  # a plain setattr: reading the property raises
    calendar.Base.query = session.query_property()
    calendar.clear_market_calendar_cache()
    try:
        calendar.init_db()
        yield session
    finally:
        calendar.Base.query = previous_query
        session.remove()
        calendar.clear_market_calendar_cache()
        engine.dispose()


def _hours(day: date) -> tuple[str, str] | None:
    window = calendar.get_effective_session_window(day, "NSE")
    if window is None:
        return None
    start, end = (
        datetime.fromtimestamp(window[k] / 1000, calendar.pytz.timezone("Asia/Kolkata")).strftime(
            "%H:%M"
        )
        for k in ("start_ms", "end_ms")
    )
    return start, end


def test_published_special_sessions_and_older_holidays_are_stored(seeded):
    assert _hours(date(2024, 3, 2)) == ("09:15", "12:30")  # short Saturday
    assert _hours(date(2025, 10, 21)) == ("13:45", "14:45")  # was a guess of 18:00
    assert _hours(date(2026, 2, 1)) == ("09:15", "15:30")  # Budget Sunday
    assert _hours(date(2024, 3, 8)) is None  # Mahashivratri, in a year OpenAlgo ships no list for
    assert _hours(date(2026, 1, 31)) is None  # an ordinary Saturday


def test_a_session_an_admin_edited_is_left_alone_on_the_next_start(seeded):
    holiday = calendar.Holiday.query.filter(
        calendar.Holiday.holiday_date == date(2025, 10, 21)
    ).one()
    row = calendar.HolidayExchange.query.filter_by(holiday_id=holiday.id, exchange_code="NSE").one()
    row.end_time += 15 * 60000
    seeded.commit()
    rows = calendar.Holiday.query.count()
    calendar.init_db()
    calendar.clear_market_calendar_cache()
    assert _hours(date(2025, 10, 21)) == ("13:45", "15:00")
    assert calendar.Holiday.query.count() == rows


def test_a_second_start_leaves_no_write_lock(seeded, tmp_path):
    calendar.init_db()
    with sqlite3.connect(tmp_path / "calendar.db", timeout=0.1) as other:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
