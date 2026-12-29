"""An exchange filter with no contracts answers nothing, never another exchange's rows.

A broker whose contract holds no MCX (the stock_simulator replay broker) listed
its NFO futures a second time, labelled MCX, on /arbitrage.
"""

from types import SimpleNamespace

import database.qty_freeze_db as qf
import database.token_db_enhanced as tde


def _cache(monkeypatch):
    row = SimpleNamespace(
        symbol="NIFTY27JAN28FUT", brsymbol="NIFTYFUT", name="NIFTY", exchange="NFO",
        brexchange="NFO", token="1", expiry="27-JAN-28", strike=0.0, lotsize=65,
        instrumenttype="FUT", tick_size=0.05,
    )
    monkeypatch.setattr(qf, "_cache_loaded", True)
    monkeypatch.setattr(qf, "_freeze_qty_cache", {})
    cache = tde.BrokerSymbolCache()
    cache._snap = tde._build_snapshot([row], "stock_simulator")
    return cache


def test_an_exchange_without_contracts_returns_nothing(monkeypatch):
    cache = _cache(monkeypatch)
    assert [r.symbol for r in cache.fno_search_symbols(exchange="NFO", instrumenttype="FUT")]
    assert cache.fno_search_symbols(exchange="MCX", instrumenttype="FUT") == []
    assert cache.search_symbols("NIFTY", exchange="MCX") == []
    # No exchange asked: every exchange is searched.
    assert [r.symbol for r in cache.search_symbols("NIFTY")] == ["NIFTY27JAN28FUT"]
