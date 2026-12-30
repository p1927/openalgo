"""An unknown candle volume is null in the history reply: never 0, never NaN."""

import json
from contextlib import contextmanager
from types import SimpleNamespace

import duckdb
import pandas as pd
import pytest
from flask import Blueprint, Flask
from flask_restx import Api

from broker.stock_simulator.api.data import BrokerData
from database import historify_db
from limiter import limiter
from restx_api import ticker
from services.history_service import _records


class _Catalog:
    def frame(self, symbol, exchange, *, through=None):
        ts = pd.date_range("2026-07-06 09:15", periods=15, freq="1min", tz="Asia/Kolkata")
        return pd.DataFrame(
            {"ts_ist": ts, "day": "2026-07-06", "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
             "volume": [None] * 7 + [7.0] * 8}
        )


def test_unknown_volume_stays_unknown_and_is_valid_json():
    data = BrokerData.__new__(BrokerData)
    args = (_Catalog(), "INFY", "NSE", "2026-07-06", "2026-07-06")
    rows = data._history_intraday(*args, until=None, bar_minutes=5)
    assert [r["volume"] for r in rows] == [None, None, 35]  # a partly known candle is unknown
    assert data._history_daily(*args, until=None)[0]["volume"] is None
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


def test_scalping_chart_history_window_ends_on_the_market_day(monkeypatch):
    from datetime import datetime

    from flask import Flask

    from blueprints import scalping

    asked = {}
    monkeypatch.setattr(scalping, "_get_api_key", lambda: "k")
    monkeypatch.setattr(scalping, "market_now", lambda: scalping.IST.localize(datetime(2026, 7, 6, 10, 15)))
    monkeypatch.setattr(scalping, "get_history", lambda **kw: (asked.update(kw), (True, {"data": []}, 200))[1])
    with Flask(__name__).test_request_context("/scalping/api/history?symbol=INFY&exchange=NSE"):
        scalping.chart_history.__wrapped__()
    assert asked["end_date"] == "2026-07-06"


@pytest.mark.parametrize("fmt", ["txt", "json"])
def test_the_ticker_api_serves_a_bar_with_unknown_volume(monkeypatch, fmt):
    class _Broker:
        def __init__(self, _token):
            pass

        def get_history(self, *_args):
            return pd.DataFrame(
                {"timestamp": [1783309500, 1783309560], "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
                 "volume": [None, 7.0]}
            )

    monkeypatch.setattr(ticker, "get_auth_token_broker", lambda _key: ("token", "stock_simulator"))
    monkeypatch.setattr(ticker, "import_broker_module", lambda _name: SimpleNamespace(BrokerData=_Broker))
    app = Flask(__name__)
    app.config["RATELIMIT_ENABLED"] = False
    limiter.init_app(app)
    blueprint = Blueprint("api", __name__)
    Api(blueprint).add_namespace(ticker.api, "/ticker")
    app.register_blueprint(blueprint)

    reply = app.test_client().get(
        f"/ticker/NSE:INFY?apikey=k&interval=1m&from=2026-07-06&to=2026-07-06&format={fmt}"
    )

    assert reply.status_code == 200, reply.get_data(as_text=True)
    if fmt == "json":
        assert [r["volume"] for r in json.loads(reply.data, parse_constant=pytest.fail)["data"]] == [None, 7.0]
    else:
        assert [line.rsplit(",", 1)[1] for line in reply.get_data(as_text=True).splitlines()] == ["", "7"]


def test_a_historify_download_stores_a_bar_with_unknown_volume(monkeypatch, tmp_path):
    path = str(tmp_path / "historify.duckdb")

    @contextmanager
    def connection():
        with duckdb.connect(path) as conn:
            yield conn

    monkeypatch.setattr(historify_db, "get_connection", connection)
    monkeypatch.setattr(historify_db, "HISTORIFY_DB_PATH", path)
    historify_db.init_database()
    rows = [{"timestamp": 1783309500, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": None, "oi": 0}]

    assert historify_db.upsert_market_data(pd.DataFrame(rows), "NIFTY", "NSE_INDEX", "1m") == 1
