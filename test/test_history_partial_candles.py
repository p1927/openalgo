"""A candle built over minutes with no recorded bar says so (a minute with no trade is recorded, volume 0)."""

import pandas as pd
import pytest

from broker.stock_simulator.api.data import BrokerData
from services.history_service import get_history_with_auth

DAY = "2026-10-14"


def _minutes(start, end):
    return list(pd.date_range(f"{DAY} {start}", f"{DAY} {end}", freq="1min", tz="Asia/Kolkata"))


@pytest.fixture
def replay(monkeypatch, tmp_path):
    """A replay at `now` over a 1-minute tape holding `stamps` (bar_minutes as given)."""
    monkeypatch.setenv("TRADE_STACK_HUB_DIR", str(tmp_path))
    monkeypatch.setenv("NSE_REPLAY_DATE", DAY)
    monkeypatch.setenv("NSE_REPLAY_DATA_ROOT", str(tmp_path))
    from trade_integrations.stock_simulator.catalog import ReplayCatalog

    def make(stamps, now="15:40", grain=1):
        class _Client:
            def mode(self):
                return {"mode": "replay"}

            def status(self):
                return {"clock": {"sim_now": f"{DAY}T{now}:00+05:30", "replay_date": DAY}}

        frame = pd.DataFrame(
            {
                "ts_ist": stamps,
                "day": DAY,
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 0,
                "bar_minutes": grain,
            }
        )
        monkeypatch.setattr(
            ReplayCatalog, "frame", lambda self, symbol, exchange, through=None: frame
        )
        broker = BrokerData.__new__(BrokerData)
        broker._client = _Client()
        return broker

    return make


def _get(broker, interval):
    return broker.get_history("NIFTY", "NSE_INDEX", interval, DAY, DAY)


def _at(hhmm):
    return int(pd.Timestamp(f"{DAY} {hhmm}+05:30").timestamp())


HOLED = _minutes("09:15", "09:21") + _minutes("09:25", "15:30")  # 09:22-09:24 not recorded


def test_the_candle_over_the_hole_says_so_and_the_others_do_not(replay):
    frame = _get(replay(HOLED), "5m")
    assert frame.attrs["partial_candles"] == [{"timestamp": _at("09:20"), "missing_minutes": 3}]
    assert "09:20" in frame.attrs["warnings"][0]
    assert list(frame.columns) == ["timestamp", "open", "high", "low", "close", "volume", "oi"]


def test_the_day_candle_counts_the_missing_minutes(replay):
    assert _get(replay(HOLED), "D").attrs["partial_candles"][0]["missing_minutes"] == 3


@pytest.mark.parametrize("interval", ["1m", "5m", "1h", "D"])
def test_a_whole_tape_and_a_forming_candle_are_not_partial(replay, interval):
    frame = _get(replay(_minutes("09:15", "15:30"), now="11:02"), interval)
    assert not frame.empty and "partial_candles" not in frame.attrs


def test_five_minute_bars_cover_their_five_minutes(replay):
    stamps = list(pd.date_range(f"{DAY} 09:15", f"{DAY} 15:25", freq="5min", tz="Asia/Kolkata"))
    for interval in ("1h", "D"):
        assert "partial_candles" not in _get(replay(stamps, grain=5), interval).attrs


def test_the_history_reply_carries_the_warning(replay, monkeypatch):
    from types import SimpleNamespace

    from services import history_service

    broker = replay(HOLED)

    class _Module:
        @staticmethod
        def BrokerData(token):
            return SimpleNamespace(get_history=broker.get_history)

    monkeypatch.setattr(history_service, "validate_symbol_exchange", lambda *a, **k: (True, None))
    monkeypatch.setattr(history_service, "import_broker_module", lambda name: _Module)
    ok, body, _ = get_history_with_auth(
        "t", None, "stock_simulator", "NIFTY", "NSE_INDEX", "5m", DAY, DAY
    )
    assert ok
    assert body["partial_candles"] and body["warnings"]


def test_an_option_candle_over_a_hole_says_so(replay, tmp_path):
    broker = replay(HOLED)
    opt = tmp_path / "replay" / "india-bars-1m" / "options" / "NIFTY"
    opt.mkdir(parents=True)
    stamps = _minutes("09:15", "09:16") + _minutes("09:19", "09:24")
    pd.DataFrame(
        {
            "timestamp": stamps,
            "trading_day": DAY,
            "strike": 24000.0,
            "option_type": "CE",
            "expiry": "2026-10-20",
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 0.0,
            "open_interest": 1.0,
        }
    ).to_parquet(opt / "2026-10-20.parquet")
    frame = broker.get_history("NIFTY20OCT2624000CE", "NFO", "5m", DAY, DAY)
    assert frame.attrs["partial_candles"] == [{"timestamp": _at("09:15"), "missing_minutes": 2}]
    assert "missing_minutes" not in frame.columns
