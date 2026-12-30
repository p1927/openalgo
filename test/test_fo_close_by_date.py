"""The NFO and BFO close is the one of the day asked about (15:30, 15:40 from 3 Aug 2026, 15:45 from 7 Dec 2026)."""

from datetime import date

import pytest

import database.market_calendar_db as calendar


@pytest.mark.parametrize(
    "day,close",
    [
        (date(2026, 7, 14), 55800000),
        (date(2026, 8, 3), 56400000),
        (date(2026, 12, 4), 56400000),
        (date(2026, 12, 7), 56700000),
    ],
)
def test_the_shipped_close_is_dated(day, close):
    assert calendar.dated_end_offset("NFO", calendar.FO_CLOSE, day) == close
    assert calendar.dated_end_offset("NSE", 55800000, day) == 55800000


def test_an_admin_close_is_answered_as_stored():
    assert calendar.dated_end_offset("NFO", 50000000, date(2026, 7, 14)) == 50000000
