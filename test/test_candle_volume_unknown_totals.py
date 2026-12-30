"""A volume summed over candles is unknown when any candle's volume is unknown: never a partial total (D410)."""

from datetime import date

from services.agent.tools.market import candle_columns, roll_up_candles, summarise_candles
from services.indicator_service import prior_period_ohlc


def _rows(*volumes):
    return [
        {"timestamp": f"2026-09-{14 + i}", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": v}
        for i, v in enumerate(volumes)
    ]


def test_the_agent_summary_reports_no_total_when_a_volume_is_unknown():
    rows = _rows(100, None, 50)
    assert "total_volume" not in summarise_candles(rows, candle_columns(rows[0]))
    rows = _rows(100, 0, 50)
    assert summarise_candles(rows, candle_columns(rows[0]))["total_volume"] == 150


def test_a_rolled_up_candle_has_no_volume_when_a_day_is_unknown():
    for volumes, total in (((100, None), None), ((None, None), None), ((100, 0), 100)):
        rows = _rows(*volumes)
        columns = candle_columns(rows[0])
        assert roll_up_candles(rows, columns, "W")[0]["volume"] == total


def test_the_previous_week_has_no_volume_when_a_day_is_unknown():
    for volumes, total in (((100, None), None), ((None, None), None), ((100, 0), 100.0)):
        row = prior_period_ohlc(_rows(*volumes), "previous_week", now=date(2026, 9, 23))
        assert row["volume"] == total
