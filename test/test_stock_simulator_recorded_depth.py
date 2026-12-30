"""The simulator's depth is the recorded book where one exists, so paper part-fills against it (D698)."""

import pytest

from broker.stock_simulator.api.data import BrokerData
from sandbox import depth_fill

_QUOTE = {"ltp": 100.0, "mode": "replay", "sim_ts": "2026-12-28T10:15:00+05:30"}


class _Client:
    def __init__(self, rows):
        self.rows, self.asked = rows, None

    def get_market_depth(self, symbol, exchange, *, at):
        self.asked = (symbol, exchange, at)
        return {"data": self.rows}


def _broker(monkeypatch, rows):
    broker = BrokerData.__new__(BrokerData)
    broker._client = _Client(rows)
    monkeypatch.setattr(BrokerData, "get_quotes", lambda self, s, e: dict(_QUOTE))
    return broker


def _row(level, side, price, quantity):
    return {"level": level, "side": side, "price": price, "quantity": quantity, "total_buy": 70, "total_sell": 30}


def test_a_recorded_book_is_served_and_limits_a_paper_fill(monkeypatch):
    broker = _broker(
        monkeypatch,
        [_row(2, "sell", 100.2, 20), _row(1, "sell", 100.1, 10), _row(1, "buy", 99.9, 70), _row(2, "buy", None, None)],
    )
    depth = broker.get_depth("SBIN", "NSE")
    assert broker._client.asked == ("SBIN", "NSE", _QUOTE["sim_ts"])
    assert "synthetic_book" not in depth
    assert depth["asks"] == [{"price": 100.1, "quantity": 10}, {"price": 100.2, "quantity": 20}]
    assert depth["bids"] == [{"price": 99.9, "quantity": 70}]
    assert (depth["totalbuyqty"], depth["totalsellqty"]) == (70, 30)

    depth_fill.reset()
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda s, e: depth)
    levels = depth_fill.opposite_side("SBIN", "NSE", "BUY")
    assert depth_fill.take(("SBIN", "NSE", "BUY"), levels, "BUY", None, 100)[0] == 30


def test_with_no_recorded_book_the_one_level_book_stays_marked_synthetic(monkeypatch):
    pytest.importorskip("trade_integrations")  # this repository's CI has no Trade checkout
    depth = _broker(monkeypatch, []).get_depth("SBIN", "NSE")
    assert depth["synthetic_book"] is True
    assert (depth["totalbuyqty"], depth["totalsellqty"]) == (100, 100)


def test_a_stale_quotes_depth_says_so(monkeypatch):
    """D752: the depth card marks an old price, so the read carries the flag."""
    broker = _broker(monkeypatch, [])
    monkeypatch.setattr(BrokerData, "get_quotes", lambda self, s, e: {**_QUOTE, "stale": True})
    depth = broker.get_depth("SBIN", "NSE")
    assert depth["stale"] is True and depth["bids"] == [] and depth["asks"] == []


def test_a_replayed_forming_minute_serves_the_book_known_at_its_held_price(monkeypatch):
    """D798: the price holds the bar's open, so a book recorded later in that minute is not served."""
    pytest.importorskip("trade_integrations")
    from datetime import datetime

    from trade_integrations.stock_simulator.quotes import to_openalgo_quote

    bar = {"open": 100.0, "high": 130.0, "low": 90.0, "close": 120.0, "bar_ts": "2026-12-28T10:15:00+05:30"}
    now = datetime.fromisoformat("2026-12-28T10:15:45+05:30")
    books = {"2026-12-28T10:14:59+05:30": 100.05, "2026-12-28T10:15:40+05:30": 120.05}

    class _Tape:
        def get_market_depth(self, symbol, exchange, *, at):
            seen = [ts for ts in books if datetime.fromisoformat(ts) <= datetime.fromisoformat(at)]
            return {"data": [_row(1, "sell", books[max(seen)], 10)]}

    broker = BrokerData.__new__(BrokerData)
    broker._client = _Tape()
    quote = to_openalgo_quote(symbol="SBIN", exchange="NSE", bar=bar, sim_ts=now)
    monkeypatch.setattr(BrokerData, "get_quotes", lambda self, s, e: {**quote, "mode": "replay"})
    assert broker.get_depth("SBIN", "NSE")["asks"] == [{"price": 100.05, "quantity": 10}]
