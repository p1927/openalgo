"""The simulator's contracts are listed only from their first recorded bar (Trade D614)."""

from __future__ import annotations

import pytest

from broker.stock_simulator.api import listed
from database.symbol import SymToken, db_session, enhanced_search_symbols, fno_search_symbols_db, init_db
from services import option_symbol_service

LATE = "NIFTY29SEP2625500CE"


def _row(symbol, strike, token):
    return SymToken(
        symbol=symbol, brsymbol=symbol, name="NIFTY", exchange="NFO", brexchange="NSE", token=token,
        expiry="29-SEP-26", strike=strike, lotsize=65, instrumenttype="CE", tick_size=0.05, contract_value=0,
    )


@pytest.fixture(autouse=True)
def _symtoken(monkeypatch):
    init_db()
    SymToken.query.delete()
    db_session.add_all([_row("NIFTY29SEP2625000CE", 25000.0, "SIMaaa"), _row(LATE, 25500.0, "SIMbbb")])
    db_session.commit()
    option_symbol_service.clear_strikes_cache()
    hidden = {LATE}
    monkeypatch.setattr(listed, "unlisted_symbols", lambda symbols: hidden & set(symbols))
    monkeypatch.setattr(option_symbol_service, "unlisted_symbols", lambda symbols: hidden & set(symbols))
    yield hidden
    SymToken.query.delete()
    db_session.commit()
    option_symbol_service.clear_strikes_cache()


def _strikes():
    return option_symbol_service.get_available_strikes("NIFTY", "29SEP26", "CE", "NFO")


def test_search_and_strikes_leave_out_a_contract_until_it_is_listed(_symtoken):
    assert [r.symbol for r in enhanced_search_symbols("NIFTY", "NFO")] == ["NIFTY29SEP2625000CE"]
    assert [r["symbol"] for r in fno_search_symbols_db(underlying="NIFTY")] == ["NIFTY29SEP2625000CE"]
    assert _strikes() == [25000.0]
    _symtoken.clear()  # the sim clock passed its first bar: the cached strikes are gated again on each call
    assert len(enhanced_search_symbols("NIFTY", "NFO")) == 2
    assert _strikes() == [25000.0, 25500.0]


def test_another_brokers_rows_are_never_asked_about(monkeypatch):
    monkeypatch.setattr(listed, "unlisted_symbols", lambda symbols: pytest.fail("asked the simulator"))
    rows = [{"symbol": LATE, "token": "12345"}]
    assert listed.only_listed(rows) == rows
