"""2027 equity holidays reach a database that was already seeded with the earlier years."""

from datetime import date

import database.market_calendar_db as cal


def test_2027_is_seeded_into_an_already_seeded_database():
    cal.init_db()
    cal.HolidayExchange.query.delete()  # conftest points DATABASE_URL at a per-process tmp dir
    cal.Holiday.query.delete()
    # The record that 2027 was added, or an earlier test's startup keeps it from being added.
    cal.AddedYear.__table__.create(cal.engine, checkfirst=True)
    cal.db_session.query(cal.AddedYear).delete()
    cal.db_session.commit()
    cal.seed_holidays_2026()
    cal.ensure_market_calendar_tables_exists()
    assert cal.is_market_holiday(date(2027, 3, 22), "NFO")  # Holi
    assert cal.is_market_holiday(date(2027, 1, 26), "BSE")
    assert not cal.is_market_holiday(date(2027, 3, 23), "NFO")
    assert cal.Holiday.query.filter(cal.Holiday.year == 2026).count() > 0
    rows = cal.Holiday.query.count()
    cal.ensure_market_calendar_tables_exists()  # a second boot adds nothing
    assert cal.Holiday.query.count() == rows


def test_mcx_2027_is_added_to_rows_seeded_without_it():
    cal.init_db()
    cal.HolidayExchange.query.filter(cal.HolidayExchange.exchange_code == "MCX").delete()
    cal.db_session.commit()
    cal.ensure_market_calendar_tables_exists()
    cal.clear_market_calendar_cache()
    assert cal.is_market_holiday(date(2027, 1, 26), "MCX")
    assert not cal.is_market_holiday(date(2027, 3, 22), "MCX")  # evening session
    evening = cal.get_holiday_exchange_window(date(2027, 3, 22), "MCX")
    assert evening["end_ms"] - evening["start_ms"] == (6 * 60 + 55) * 60 * 1000
    rows = cal.HolidayExchange.query.count()
    cal.ensure_market_calendar_tables_exists()
    assert cal.HolidayExchange.query.count() == rows
