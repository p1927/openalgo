"""The metadata enrich call reads the master contract through a function that exists.

It imported ``get_symbol_from_cache``, which nothing defines, so every request answered 500.
"""

from database import historify_db
from database.token_db_enhanced import SymbolData
from services import historify_service


def test_enrich_saves_the_master_contract_fields(monkeypatch):
    row = SymbolData(
        symbol="RELIANCE",
        brsymbol="RELIANCE",
        name="RELIANCE INDUSTRIES",
        exchange="NSE",
        brexchange="NSE",
        token="1",
        lotsize=1,
        instrumenttype="EQ",
        tick_size=0.05,
    )
    saved = []
    monkeypatch.setattr(
        historify_service, "get_symbol_info", lambda s, e: row if s == "RELIANCE" else None
    )
    monkeypatch.setattr(
        historify_db, "upsert_symbol_metadata", lambda rows: saved.extend(rows) or len(rows)
    )

    ok, body, status = historify_service.enrich_and_save_metadata(
        [{"symbol": "reliance", "exchange": "nse"}, {"symbol": "unknown", "exchange": "nse"}]
    )

    assert (ok, status, body["count"]) == (True, 200, 2)
    assert saved[0]["name"] == "RELIANCE INDUSTRIES" and saved[0]["lotsize"] == 1
    assert saved[1] == {"symbol": "UNKNOWN", "exchange": "NSE"}
