"""The day candle serves the vendor's day total (`volume_cum`) where there is one, as known at the sim clock.

A recording that starts after 09:15 has an unknown first bar (D506); that is not an unknown day total, and a
partial sum is not the total either (D410).
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

pytest.importorskip("trade_integrations", reason="Trade stock simulator integrations not on sys.path")

from broker.stock_simulator.api.data import BrokerData  # noqa: E402
from trade_integrations.stock_history.store.parquet_index_store import with_volume_delta  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def _data(cum, start="09:17"):
    ts = pd.date_range(f"2026-07-06 {start}", periods=len(cum), freq="1min", tz="Asia/Kolkata")
    bars = with_volume_delta(
        pd.DataFrame(
            {"timestamp": ts, "trading_day": "2026-07-06", "open": 1.0, "high": 1.0, "low": 1.0,
             "close": 1.0, "volume_cum": cum}
        )
    )
    frame = bars.assign(ts_ist=bars["timestamp"], day="2026-07-06").drop(columns=["timestamp"])

    class _Catalog:
        def frame(self, symbol, exchange, *, through=None):
            return frame

    data = BrokerData.__new__(BrokerData)
    return data, (_Catalog(), "INFY", "NSE", "2026-07-06", "2026-07-06")


def test_a_late_start_keeps_the_day_total_and_only_its_first_bucket_is_unknown():
    data, args = _data([500.0, 600.0, 600.0, 900.0, 950.0, 1000.0])
    assert data._history_daily(*args, until=None)[0]["volume"] == 1000
    five = data._history_intraday(*args, until=None, bar_minutes=5)
    assert [r["volume"] for r in five] == [None, 400]


def test_a_forming_bar_counts_only_its_elapsed_share_of_the_day_total():
    data, args = _data([500.0, 600.0, 1000.0])
    until = datetime(2026, 7, 6, 9, 19, 30, tzinfo=IST)
    assert data._history_daily(*args, until=until)[0]["volume"] == 800


def test_a_last_bar_without_a_day_total_leaves_the_day_unknown():
    data, args = _data([500.0, 600.0, None])
    assert data._history_daily(*args, until=None)[0]["volume"] is None
