"""The simulator's contracts are listed only from their first recorded bar (Trade D616)."""

from __future__ import annotations

import pytest

from broker.stock_simulator.api import listed
from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path
from database.symbol import (
    SymToken,
    db_session,
    engine,
    enhanced_search_symbols,
    fno_search_symbols_db,
    init_db,
)
from services import option_symbol_service

LATE = "NIFTY29SEP2625500CE"
REAL_UNLISTED = listed.unlisted_symbols  # the fixture below replaces it


def _row(symbol, strike, token):
    return SymToken(
        symbol=symbol,
        brsymbol=symbol,
        name="NIFTY",
        exchange="NFO",
        brexchange="NSE",
        token=token,
        expiry="29-SEP-26",
        strike=strike,
        lotsize=65,
        instrumenttype="CE",
        tick_size=0.05,
        contract_value=0,
    )


@pytest.fixture(autouse=True)
def _symtoken(monkeypatch):
    # A broker's own symtoken model (no contract_value) may have created the table first.
    SymToken.__table__.drop(engine, checkfirst=True)
    init_db()
    db_session.add_all(
        [_row("NIFTY29SEP2625000CE", 25000.0, "SIMaaa"), _row(LATE, 25500.0, "SIMbbb")]
    )
    db_session.commit()
    option_symbol_service.clear_strikes_cache()
    hidden = {LATE}
    monkeypatch.setattr(listed, "unlisted_symbols", lambda symbols: hidden & set(symbols))
    monkeypatch.setattr(
        option_symbol_service, "unlisted_symbols", lambda symbols: hidden & set(symbols)
    )
    yield hidden
    SymToken.query.delete()
    db_session.commit()
    option_symbol_service.clear_strikes_cache()


def _strikes():
    return option_symbol_service.get_available_strikes("NIFTY", "29SEP26", "CE", "NFO")


def test_search_and_strikes_leave_out_a_contract_until_it_is_listed(_symtoken):
    assert [r.symbol for r in enhanced_search_symbols("NIFTY", "NFO")] == ["NIFTY29SEP2625000CE"]
    assert [r["symbol"] for r in fno_search_symbols_db(underlying="NIFTY")] == [
        "NIFTY29SEP2625000CE"
    ]
    assert _strikes() == [25000.0]
    _symtoken.clear()  # the sim clock passed its first bar: the cached strikes are gated again on each call
    assert len(enhanced_search_symbols("NIFTY", "NFO")) == 2
    assert _strikes() == [25000.0, 25500.0]


def test_the_loaded_cache_fno_search_is_gated_too(_symtoken):
    from database.token_db_enhanced import BrokerSymbolCache

    cache = BrokerSymbolCache()
    assert cache.load_all_symbols("stock_simulator")

    def _search(**kw):
        return [
            r.symbol
            for r in cache.fno_search_symbols(
                exchange="NFO", underlying="NIFTY", instrumenttype="CE", **kw
            )
        ]

    assert _search() == ["NIFTY29SEP2625000CE"]
    _symtoken.add("NIFTY29SEP2625000CE")
    _symtoken.discard(LATE)
    assert _search(limit=1) == [LATE]  # gated before the limit


def test_an_expiry_with_no_listed_contract_is_not_an_expiry(_symtoken, monkeypatch):
    from datetime import date

    from broker.stock_simulator.api import expiry_reference
    from database.symbol import get_distinct_expiries
    from services.expiry_service import get_expiry_dates

    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda api_key: date(2026, 9, 1))
    later = "NIFTY27OCT2625500CE"
    row = _row(later, 25500.0, "SIMccc")
    row.expiry = "27-OCT-26"
    db_session.add(row)
    db_session.commit()

    def _expiries():
        return get_expiry_dates("NIFTY", "NFO", "options")[1]["data"], get_distinct_expiries(
            "NFO", "NIFTY", "options"
        )

    _symtoken.add(later)
    assert _expiries() == (["29-SEP-26"], ["29-SEP-26"])
    _symtoken.discard(later)  # its first bar is recorded
    assert _expiries() == (["29-SEP-26", "27-OCT-26"], ["29-SEP-26", "27-OCT-26"])


def test_another_brokers_rows_are_never_asked_about(monkeypatch):
    monkeypatch.setattr(
        listed, "unlisted_symbols", lambda symbols: pytest.fail("asked the simulator")
    )
    rows = [{"symbol": LATE, "token": "12345"}]
    assert listed.only_listed(rows) == rows


@pytest.mark.parametrize("mode", ["live", "off"])
def test_nothing_is_hidden_outside_a_replay_and_no_replay_status_is_asked(monkeypatch, mode):
    """D248: the one mode call. The replay status route builds the replay service, which in live
    mode fails when no replay day is recorded."""
    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.client import StockSimulatorClient

    monkeypatch.setattr(
        StockSimulatorClient,
        "mode",
        lambda self: {"mode": mode, "clock": {"session_open": mode == "live"}},
    )
    monkeypatch.setattr(
        StockSimulatorClient, "status", lambda self: pytest.fail("asked the replay status")
    )
    assert REAL_UNLISTED([LATE]) == set()
