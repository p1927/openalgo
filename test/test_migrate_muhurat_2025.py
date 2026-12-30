"""Trade fork: 21 October 2025's Muhurat session is the published 13:45 to 14:45 on every exchange,
on a new install and on one that was seeded with the old 18:00 guess."""

import sqlite3
from datetime import date

import pytest
from sqlalchemy.orm import scoped_session, sessionmaker

import database.market_calendar_db as mc
from database.engine_factory import create_db_engine

DAY = date(2025, 10, 21)
PUBLISHED = (1761034500000, 1761038100000)  # 13:45 - 14:45 IST
GUESS = (1761049800000, 1761054300000)  # 18:00 - 19:15
MCX_GUESS = (1761049800000, 1761072300000)  # 18:00 - 00:15 the next morning
EXCHANGES = ("NSE", "BSE", "NFO", "BFO", "CDS", "BCD", "MCX", "NCO")


@pytest.fixture
def calendar(tmp_path, monkeypatch):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'calendar.db').as_posix()}")
    session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
    monkeypatch.setattr(mc, "engine", engine)
    monkeypatch.setattr(mc, "db_session", session)
    previous_query = mc.Base.__dict__["query"]  # reading the property on the base raises
    mc.Base.query = session.query_property()
    try:
        mc.clear_market_calendar_cache()
        yield mc
    finally:
        mc.clear_market_calendar_cache()
        mc.Base.query = previous_query
        session.remove()
        engine.dispose()


def _rows() -> dict:
    holiday = mc.Holiday.query.filter(mc.Holiday.holiday_date == DAY).one()
    return {
        row.exchange_code: (row.start_time, row.end_time)
        for row in mc.HolidayExchange.query.filter_by(holiday_id=holiday.id)
    }


def _set(exchange: str, window: tuple[int, int] | None) -> None:
    holiday = mc.Holiday.query.filter(mc.Holiday.holiday_date == DAY).one()
    query = mc.HolidayExchange.query.filter_by(holiday_id=holiday.id, exchange_code=exchange)
    if window is None:
        query.delete()
    else:
        query.update({"start_time": window[0], "end_time": window[1]})
    mc.db_session.commit()


def test_a_new_install_holds_the_published_session(calendar):
    calendar.ensure_market_calendar_tables_exists()
    assert _rows() == dict.fromkeys(EXCHANGES, PUBLISHED)


def test_an_existing_install_moves_off_the_guess_and_keeps_an_admins_hours(calendar, tmp_path):
    calendar.ensure_market_calendar_tables_exists()
    for exchange in EXCHANGES[:-1]:
        _set(exchange, MCX_GUESS if exchange == "MCX" else GUESS)
    _set("NCO", None)  # never shipped
    admins = (PUBLISHED[0], PUBLISHED[1] + 900000)
    _set("BCD", admins)

    calendar.ensure_market_calendar_tables_exists()

    assert _rows() == dict.fromkeys(EXCHANGES, PUBLISHED) | {"BCD": admins}
    with sqlite3.connect(tmp_path / "calendar.db", timeout=0.1) as other:  # no write lock left
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
