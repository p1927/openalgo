"""Replay history honours the requested window, anchored on the simulator's day.

Trade backlog 2026-12-29-sim-replay-history-ignores-requested-range: every non-live request was
replaced by the replay day, so 30 days of daily bars came back as one and a past range as another day.
"""

from __future__ import annotations

import pandas as pd
import pytest

from broker.stock_simulator.api.data import BrokerData

SIM_NOW = "2026-10-14T11:00:00+05:30"
DAYS = ["2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15"]


class _Client:
    def mode(self):
        return {"mode": "replay"}

    def status(self):
        return {"clock": {"sim_now": SIM_NOW, "replay_date": SIM_NOW[:10]}}


@pytest.fixture
def broker(monkeypatch, tmp_path):
    # load_sim_config() needs a declared hub, data root and replay day; the bars come from the stub above.
    monkeypatch.setenv("TRADE_STACK_HUB_DIR", str(tmp_path))
    monkeypatch.setenv("NSE_REPLAY_DATE", SIM_NOW[:10])
    monkeypatch.setenv("NSE_REPLAY_DATA_ROOT", str(tmp_path))
    from trade_integrations.stock_simulator.catalog import ReplayCatalog

    stamps = pd.to_datetime([f"{d} 10:00" for d in DAYS]).tz_localize("Asia/Kolkata")
    frame = pd.DataFrame(
        {"ts_ist": stamps, "day": DAYS, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10}
    )
    monkeypatch.setattr(ReplayCatalog, "frame", lambda self, symbol, exchange, through=None: frame)
    out = BrokerData.__new__(BrokerData)
    out._client = _Client()
    return out


def _days(frame) -> list[str]:
    stamps = pd.to_datetime(frame["timestamp"], unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    return [str(d) for d in stamps.dt.date]


@pytest.mark.unit
def test_a_past_range_is_served_as_asked(broker):
    frame = broker.get_history("NIFTY", "NSE_INDEX", "D", "2026-10-09", "2026-10-12")
    assert _days(frame) == ["2026-10-09", "2026-10-12"]


@pytest.mark.unit
def test_a_wall_clock_range_keeps_its_length_and_ends_on_the_sim_day(broker):
    # a chart asks for "the last 5 days" from the real today, months after the replayed day
    frame = broker.get_history("NIFTY", "NSE_INDEX", "D", "2027-03-01", "2027-03-06")
    assert _days(frame) == ["2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"]


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["live", "off"])
def test_without_a_running_replay_recorded_bars_are_not_clipped_to_its_clock(broker, mode):
    # also the fallback after a failed live fetch: the parked replay clock is not "now"
    broker._client.mode = lambda: {"mode": mode}
    broker._client.get_history = lambda *args: (_ for _ in ()).throw(RuntimeError("vendor down"))
    for interval in ("D", "1m"):
        frame = broker.get_history("NIFTY", "NSE_INDEX", interval, "2026-10-13", "2026-10-15")
        assert _days(frame) == ["2026-10-13", "2026-10-14", "2026-10-15"]


@pytest.mark.unit
@pytest.mark.parametrize("interval", ["D", "1m"])
def test_an_index_forming_candle_is_not_rounded_to_a_tick(broker, monkeypatch, interval):
    # the quote leaves an index level unrounded; the chart's forming close must be the same number
    from trade_integrations.stock_simulator import quotes

    seen = []
    real = quotes.clip_forming_bars
    monkeypatch.setattr(quotes, "clip_forming_bars", lambda frame, **kw: seen.append(kw["tick"]) or real(frame, **kw))
    broker.get_history("NIFTY", "NSE_INDEX", interval, "2026-10-13", "2026-10-14")
    broker.get_history("RELIANCE", "NSE", interval, "2026-10-13", "2026-10-14")
    assert seen == [None, quotes.TICK]
