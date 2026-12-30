"""An unknown candle volume is null in the history reply: never 0, never NaN."""

import json

import pandas as pd

from broker.stock_simulator.api.data import BrokerData
from services.history_service import _records


class _Catalog:
    def frame(self, symbol, exchange):
        ts = pd.date_range("2026-07-06 09:15", periods=10, freq="1min", tz="Asia/Kolkata")
        return pd.DataFrame(
            {"ts_ist": ts, "day": "2026-07-06", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
             "volume": [None] * 5 + [7.0] * 5}
        )


def test_unknown_volume_stays_unknown_and_is_valid_json():
    data = BrokerData.__new__(BrokerData)
    args = (_Catalog(), "INFY", "NSE", "2026-07-06", "2026-07-06")
    rows = data._history_intraday(*args, until=None, bar_minutes=5)
    assert [r["volume"] for r in rows] == [None, 35]
    assert data._history_daily(*args, until=None)[0]["volume"] == 35
    reply = _records(pd.DataFrame(rows))
    assert reply[0]["volume"] is None
    json.dumps(reply, allow_nan=False)


def test_scalping_chart_history_keeps_an_unknown_volume_null(monkeypatch):
    from flask import Flask

    from blueprints import scalping

    rows = [{"timestamp": 1751773500 + 60 * i, "open": 1, "high": 1, "low": 1, "close": 1, "volume": v}
            for i, v in enumerate((None, 7))]
    monkeypatch.setattr(scalping, "_get_api_key", lambda: "k")
    monkeypatch.setattr(scalping, "get_history", lambda **_kw: (True, {"data": rows}, 200))
    with Flask(__name__).test_request_context("/scalping/api/history?symbol=INFY&exchange=NSE"):
        response, status = scalping.chart_history.__wrapped__()
    assert status == 200
    assert [c["volume"] for c in response.get_json()["candles"]] == [None, 7.0]
