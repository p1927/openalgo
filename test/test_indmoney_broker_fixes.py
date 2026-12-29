"""IndMoney: exits are sized per product, failed reads are not empty, reused tokens, ticks."""

import pandas as pd
import pytest

import broker.indmoney.api.order_api as oa
import broker.indmoney.database.master_contract_db as mc
import broker.indmoney.mapping.transform_data as td
import services.orderbook_service as orderbooks
import services.positionbook_service as positionbooks


def _row(product, qty, token="111"):
    return {"security_id": token, "net_qty": qty, "exchange_segment": "NFO", "query_product": product}


@pytest.mark.parametrize(
    "rows,product,expected",
    [
        ([_row("margin", 75), _row("intraday", 150)], "MIS", "150"),
        ([_row("margin", 75), _row("intraday", 150)], "NRML", "75"),
        ([_row("margin", 75)], "MIS", "0"),  # target 0 must not sell the NRML holding
        ([_row("intraday", 0), _row("intraday", 75)], "MIS", "75"),
        ([{**_row("", 75), "query_product": None, "product": "MARGIN"}], "NRML", "75"),
    ],
)
def test_open_position_is_the_requested_products(monkeypatch, rows, product, expected):
    monkeypatch.setattr(oa, "get_token", lambda symbol, exchange: "111")
    monkeypatch.setattr(oa, "get_br_symbol", lambda symbol, exchange: symbol)
    monkeypatch.setattr(oa, "_position_exchange", lambda row: "NFO")
    monkeypatch.setattr(oa, "_get_cached_positions", lambda auth: rows)

    assert oa.get_open_position("NIFTYX", "NFO", product, "auth") == expected


def test_a_failed_segment_is_an_error_in_the_position_book(monkeypatch):
    def api(endpoint, auth, method="GET", payload="", params=None):
        if params and params["segment"] == "commodity":
            return {"status": "failure", "error": {"msg": "down"}}
        return []

    monkeypatch.setattr(oa, "get_api_response", api)
    monkeypatch.setattr("database.settings_db.get_analyze_mode", lambda: False)

    ok, response, status = positionbooks.get_positionbook_with_auth("auth", "indmoney", None)

    assert (ok, status, response["status"]) == (False, 500, "error")


def test_a_failure_answer_is_an_error_in_the_order_book(monkeypatch):
    monkeypatch.setattr("database.settings_db.get_analyze_mode", lambda: False)
    reply = {"status": "failure", "error": {"msg": "session expired"}}
    monkeypatch.setattr(oa, "get_api_response", lambda *a, **k: reply)

    ok, response, status = orderbooks.get_orderbook_with_auth("auth", "indmoney", None)

    assert (ok, status, response["message"]) == (False, 500, "session expired")


def test_a_reused_token_replaces_the_expired_contract():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import scoped_session, sessionmaker

    engine = create_engine("sqlite://")
    mc.Base.metadata.create_all(engine)
    session = scoped_session(sessionmaker(bind=engine))
    saved = mc.db_session, mc.SymToken.query
    mc.db_session, mc.SymToken.query = session, session.query_property()
    try:
        def row(symbol, token, exchange):
            return {"symbol": symbol, "brsymbol": symbol, "token": token, "exchange": exchange}

        session.bulk_insert_mappings(
            mc.SymToken,
            [row("OLD", "5", "NFO"), row("SHARE", "5", "NSE"), row("SIM", "SIM-5", "NFO")],
        )
        session.commit()
        new = [row("NEW", "5", "NFO"), row("BSEX", "5", "BSE")]
        mc.delete_matching_symtoken_rows(
            [(r["symbol"], r["exchange"]) for r in new], [(r["token"], r["exchange"]) for r in new]
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("database.master_contract_status_db.update_status", lambda *a, **k: None)
            mc.copy_from_dataframe(pd.DataFrame(new))

        assert sorted(r.symbol for r in session.query(mc.SymToken)) == ["BSEX", "NEW", "SHARE", "SIM"]
    finally:
        mc.db_session, mc.SymToken.query = saved
        session.remove()


@pytest.mark.parametrize("action,expected", [("BUY", 123.6), ("SELL", 123.35)])
def test_a_market_order_is_priced_on_the_tick(monkeypatch, action, expected):
    class Data:
        def __init__(self, token):
            pass

        def get_quotes(self, symbol, exchange):
            return {"ltp": 123.47}

    monkeypatch.setattr(td, "session", {"username": "u"})
    monkeypatch.setattr(td, "get_auth_token", lambda user: "auth")
    monkeypatch.setattr(td, "BrokerData", Data)
    monkeypatch.setattr(td, "get_symbol_info", lambda s, e: type("I", (), {"tick_size": 0.05}))

    order = {
        "symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "action": action, "product": "MIS",
        "pricetype": "MARKET", "quantity": "75",
    }

    assert td.transform_data(order, "111")["limit_price"] == expected
