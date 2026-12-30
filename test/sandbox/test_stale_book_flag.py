"""D752: a paper book priced on an old replay quote says so, so a snapshot card can mark it."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from database.sandbox_db import SandboxHoldings, SandboxPositions, db_session, init_db
from sandbox import holdings_manager as hm_mod
from sandbox import position_manager as pm_mod

USER = "stale-book-user"
SYM = "ZEEL"


@pytest.fixture
def books(monkeypatch):
    init_db()
    info = SimpleNamespace(contract_value=1.0)
    monkeypatch.setattr(pm_mod, "get_symbol_info", lambda s, e: info)

    def clear():
        SandboxPositions.query.filter_by(user_id=USER).delete()
        SandboxHoldings.query.filter_by(user_id=USER).delete()
        db_session.commit()

    clear()
    db_session.add(
        SandboxPositions(
            user_id=USER,
            symbol=SYM,
            exchange="NSE",
            product="CNC",
            quantity=1,
            average_price=Decimal("100"),
            ltp=Decimal("100"),
        )
    )
    yield
    clear()


@pytest.mark.parametrize("stale", [True, False])
def test_position_row_says_its_price_is_old(books, monkeypatch, stale):
    db_session.commit()
    manager = pm_mod.PositionManager(USER)
    # The websocket cache carries the flag too, not only the price
    cache = SimpleNamespace(
        get_all_data=lambda s, e: {
            "last_update": pm_mod.time.time(),
            "ltp": {"value": 90.0, **({"stale": True} if stale else {})},
        }
    )
    monkeypatch.setattr(pm_mod, "get_market_data_service", lambda: cache)
    ok, answer, _ = manager.get_open_positions()
    assert ok
    row = next(r for r in answer["data"] if r["symbol"] == SYM)
    assert row["ltp"] == 90.0
    assert row.get("stale", False) is stale


def test_cached_tick_keeps_the_flag_only_while_stale():
    from services.market_data_service import get_market_data_service

    service = get_market_data_service()
    for stale in (True, False):
        for mode in (1, 2, 3):
            data = {"ltp": 90.0, **({"stale": True} if stale else {})}
            service.process_market_data(
                {"symbol": "STALEFLAG", "exchange": "NSE", "mode": mode, "data": data}
            )
            cached = service.get_all_data("STALEFLAG", "NSE")["ltp"]
            assert cached.get("stale", False) is stale


def test_holding_row_says_its_price_is_old(books, monkeypatch):
    from database import auth_db

    db_session.add(
        SandboxHoldings(
            user_id=USER,
            symbol=SYM,
            exchange="NSE",
            quantity=1,
            average_price=Decimal("100"),
            ltp=Decimal("100"),
            settlement_date=date(2024, 3, 1),
        )
    )
    db_session.commit()
    monkeypatch.setattr(
        auth_db,
        "ApiKeys",
        SimpleNamespace(
            query=SimpleNamespace(first=lambda: SimpleNamespace(api_key_encrypted="x"))
        ),
    )
    monkeypatch.setattr(auth_db, "decrypt_token", lambda _: "k")
    quotes = {"results": [{"symbol": SYM, "exchange": "NSE", "data": {"ltp": 90.0, "stale": True}}]}
    monkeypatch.setattr(hm_mod, "get_multiquotes", lambda **_: (True, quotes, 200))
    ok, answer, _ = hm_mod.HoldingsManager(USER).get_holdings()
    assert ok
    assert answer["data"]["holdings"][0]["stale"] is True
