"""stock_simulator broker quiet edges: the idle stream says why, a failed live history says so.

Backlog: 2026-10-13-sim-stream-adapter-quiet-edges.
"""

from __future__ import annotations

import logging
import sys
import threading

import pandas as pd
import pytest

from broker.stock_simulator.api.data import BrokerData
from broker.stock_simulator.streaming.stock_simulator_adapter import Stock_simulatorWebSocketAdapter


class _Client:
    def __init__(self, mode: str, rows=None, error: Exception | None = None) -> None:
        self._mode, self._rows, self._error = mode, rows, error

    def mode(self):
        return {"mode": self._mode}

    def get_history(self, *_a, **_k):
        if self._error:
            raise self._error
        return {"data": self._rows}


def _data(client: _Client, monkeypatch) -> BrokerData:
    broker = BrokerData.__new__(BrokerData)
    broker._client = client
    monkeypatch.setattr(BrokerData, "_mode", lambda self: self._client.mode())
    monkeypatch.setattr(
        BrokerData,
        "_replay_history",
        lambda self, *a, **k: pd.DataFrame({"close": [1.0]}),
    )
    return broker


@pytest.mark.unit
def test_history_after_a_failed_live_fetch_is_marked_as_replay(monkeypatch, caplog):
    broker = _data(_Client("live", error=RuntimeError("indmoney down")), monkeypatch)
    with caplog.at_level(logging.WARNING):
        frame = broker.get_history("RELIANCE", "NSE", "D", "2026-10-01", "2026-10-14")
    assert frame.attrs["history_source"] == "replay_after_live_failure"
    assert any("falling back to replay" in r.getMessage() for r in caplog.records)


@pytest.mark.unit
def test_plain_replay_history_is_marked_replay(monkeypatch):
    broker = _data(_Client("replay"), monkeypatch)
    assert broker.get_history("RELIANCE", "NSE", "D", "2026-10-01", "2026-10-14").attrs["history_source"] == "replay"


@pytest.mark.unit
def test_live_history_answer_is_not_relabelled(monkeypatch):
    rows = [{"timestamp": 1, "close": 2.0}]
    broker = _data(_Client("live", rows=rows), monkeypatch)
    frame = broker.get_history("RELIANCE", "NSE", "D", "2026-10-01", "2026-10-14")
    assert "history_source" not in frame.attrs and list(frame["close"]) == [2.0]


@pytest.mark.unit
def test_option_history_in_live_mode_is_plain_replay_not_a_failure(monkeypatch):
    broker = _data(_Client("live", error=RuntimeError("must not be called for options")), monkeypatch)
    frame = broker.get_history("NIFTY28OCT2625000CE", "NFO", "D", "2026-10-01", "2026-10-14")
    assert frame.attrs["history_source"] == "replay"


@pytest.mark.unit
def test_unconfigured_stream_logs_once_and_idles(monkeypatch, caplog, module_sleep):
    """No control token: the stream used to sleep forever with no line saying why."""
    from trade_integrations.stock_simulator import client as sim_client

    monkeypatch.setattr(sim_client.StockSimulatorClient, "is_configured", property(lambda self: False))
    adapter = Stock_simulatorWebSocketAdapter.__new__(Stock_simulatorWebSocketAdapter)
    adapter.running, adapter._generation, adapter.lock = True, 1, threading.Lock()
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            adapter.running = False

    module_sleep(sys.modules[Stock_simulatorWebSocketAdapter.__module__], fake_sleep)
    with caplog.at_level(logging.WARNING, logger="stock_simulator_websocket"):
        adapter._stream_loop(1)
    warnings = [r for r in caplog.records if "no control token" in r.getMessage()]
    assert len(warnings) == 1 and len(sleeps) == 3


@pytest.mark.unit
def test_streamed_close_is_the_previous_close_never_the_ltp():
    adapter = Stock_simulatorWebSocketAdapter.__new__(Stock_simulatorWebSocketAdapter)
    adapter._last_ltp, adapter._last_sim_ts, adapter._last_quote, sent = {}, {}, {}, []
    adapter._mode_for = lambda *_a: 2
    adapter.publish_market_data = lambda _topic, data: sent.append(data)
    adapter._publish_quote("NIFTY", "NSE_INDEX", {"ltp": 101.0, "prev_close": 99.0}, is_live=False)
    adapter._publish_quote("NIFTY06OCT2625000CE", "NFO", {"ltp": 12.0, "prev_close": None}, is_live=False)
    assert sent[0]["close"] == 99.0
    assert "close" not in sent[1]  # unknown previous close: the client keeps its REST one


@pytest.mark.unit
def test_depth_carries_the_standard_quote_fields(monkeypatch):
    quote = {"ltp": 101.0, "open": 100.0, "high": 102.0, "low": 99.0, "prev_close": 98.0, "volume": 10, "oi": None}
    monkeypatch.setattr(BrokerData, "get_quotes", lambda self, *_a: dict(quote))
    depth = BrokerData.__new__(BrokerData).get_depth("NIFTY", "NSE_INDEX")
    assert [depth[k] for k in ("open", "high", "low", "prev_close", "volume", "oi", "ltq")] == [
        100.0, 102.0, 99.0, 98.0, 10, None, 0
    ]
    assert (depth["totalbuyqty"], depth["totalsellqty"]) == (100, 100)


@pytest.mark.unit
def test_a_simulator_restart_is_followed_by_a_resubscribe(monkeypatch):
    """The service restarting closes the stream; the adapter reconnects, asks for the same symbols again and
    publishes the restored replay's ticks. Its clients do nothing."""
    import json

    from websockets.sync.server import serve

    from trade_integrations.stock_simulator import client as sim_client

    asked: list[dict] = []

    def handler(ws):
        asked.append(json.loads(ws.recv(timeout=5)))
        n = len(asked)
        ws.send(json.dumps({"mode": {"mode": "replay"}, "quotes": [
            {"symbol": "NIFTY", "exchange": "NSE_INDEX", "data": {"ltp": 100.0 + n, "sim_ts": f"t{n}"}}]}))
        if n == 1:
            return  # the first process goes away mid-replay
        ws.recv(timeout=10)

    with serve(handler, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"ws://127.0.0.1:{server.socket.getsockname()[1]}/stream"
        monkeypatch.setattr(sim_client.StockSimulatorClient, "is_configured", property(lambda self: True))
        monkeypatch.setattr(sim_client.StockSimulatorClient, "stream_url", property(lambda self: url))
        adapter = Stock_simulatorWebSocketAdapter.__new__(Stock_simulatorWebSocketAdapter)
        adapter.running, adapter._generation, adapter.lock = True, 1, threading.Lock()
        adapter.subscriptions, adapter._last_ltp, adapter._last_sim_ts = {}, {}, {}
        adapter._last_quote = {}
        adapter.broker_name, published = "stock_simulator", []
        seen = threading.Event()

        def publish(topic, data):
            published.append(data["ltp"])
            if len(published) == 2:
                seen.set()

        adapter.publish_market_data = publish
        adapter.subscribe("NIFTY", "NSE_INDEX", mode=1)
        loop = threading.Thread(target=adapter._stream_loop, args=(1,), daemon=True)
        loop.start()
        try:
            assert seen.wait(15), (asked, published)
        finally:
            adapter.running = False
            loop.join(timeout=10)
            server.shutdown()

    assert published == [101.0, 102.0]
    assert asked == [{"action": "subscribe", "symbol": "NIFTY", "exchange": "NSE_INDEX"}] * 2
