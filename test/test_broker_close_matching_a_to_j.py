"""A one-symbol close finds the held row, and only that one (brokers aliceblue to jainamxts)."""

import importlib

import pytest

import restx_api  # noqa: F401
# isort: split
from utils.position_read import PositionReadError

XTS = ["compositedge", "iifl", "jainamxts", "ibulls", "fivepaisaxts", "wisdom"]
OPTION = "NIFTY27OCT2622400CE"


def plugin(monkeypatch, name, book, br=lambda s, e: s, token="999"):
    """The real plugin over a fake book; returns it and the orders it places."""
    m = importlib.import_module(f"broker.{name}.api.order_api")
    sent = []

    def place(data, auth):
        sent.append((data["action"], str(data["quantity"])))
        return None, {"status": "success"}, "1"

    monkeypatch.setattr(m, "_get_cached_positions", lambda auth: book)
    monkeypatch.setattr(m, "_invalidate_position_cache", lambda auth: None)
    monkeypatch.setattr(m, "place_order_api", place)
    monkeypatch.setattr(m, "place_exit", lambda f, d, a, c: f(d, a))
    monkeypatch.setattr(m, "get_br_symbol", br, raising=False)
    monkeypatch.setattr(m, "get_token", lambda s, e: token, raising=False)
    return m, sent


def close(m, symbol, exchange, product):
    return m.place_smartorder_api(
        {
            "symbol": symbol,
            "exchange": exchange,
            "product": product,
            "action": "SELL",
            "quantity": "0",
            "position_size": "0",
            "pricetype": "MARKET",
        },
        "tok",
    )


def xts_book(*rows):
    return {"type": "success", "result": {"positionList": list(rows)}}


def xts_row(product, qty=75, name="NIFTY 27OCT2026 CE 22400", token="999", segment="NSEFO"):
    return {
        "TradingSymbol": name,
        "ExchangeSegment": segment,
        "ExchangeInstrumentId": token,
        "ProductType": product,
        "Quantity": str(qty),
    }


@pytest.mark.parametrize("name", XTS)
@pytest.mark.parametrize("product", ["MIS", "NRML"])
def test_xts_closes_the_held_option_by_instrument(monkeypatch, name, product):
    other = "NRML" if product == "MIS" else "MIS"
    book = xts_book(xts_row(other, 150), xts_row(product))
    m, sent = plugin(monkeypatch, name, book)
    close(m, OPTION, "NFO", product)
    assert sent == [("SELL", "75")]


@pytest.mark.parametrize("name", XTS)
@pytest.mark.parametrize(
    "row",
    [xts_row("NRML"), xts_row("MIS", token="111"), xts_row("MIS", segment="BSEFO")],
    ids=["product", "instrument", "segment"],
)
def test_xts_leaves_another_position_alone(monkeypatch, name, row):
    m, sent = plugin(monkeypatch, name, xts_book(row))
    close(m, OPTION, "NFO", "MIS")
    assert not sent


def test_ibulls_does_not_read_a_row_without_a_quantity_as_flat(monkeypatch):
    row = xts_row("MIS")
    del row["Quantity"]
    m, sent = plugin(monkeypatch, "ibulls", xts_book(row))
    assert close(m, OPTION, "NFO", "MIS")[1]["status"] == "error"
    assert not sent


def firstock_row(product, qty, symbol):
    return {"tradingSymbol": symbol, "exchange": "NSE", "product": product, "netQuantity": str(qty)}


@pytest.mark.parametrize("product,code", [("MIS", "I"), ("CNC", "C"), ("NRML", "M")])
@pytest.mark.parametrize("held_as", ["M&M-EQ", "M%26M-EQ"])
def test_firstock_closes_the_product_asked_for(monkeypatch, product, code, held_as):
    other = "C" if code == "I" else "I"
    rows = [firstock_row(other, 10, held_as), firstock_row(code, 75, held_as)]
    book = {"status": "success", "data": rows}
    m, sent = plugin(monkeypatch, "firstock", book, br=lambda s, e: "M&M-EQ")
    close(m, "M&M", "NSE", product)
    assert sent == [("SELL", "75")]


@pytest.mark.parametrize("product,query", [("MIS", "intraday"), ("CNC", "cnc"), ("NRML", "margin")])
@pytest.mark.parametrize("qty", [75, "75", 75.0])
def test_indmoney_closes_the_product_asked_for(monkeypatch, product, query, qty):
    other = "cnc" if query == "intraday" else "intraday"
    rows = [
        {"security_id": "999", "exchange": "NSE", "query_product": p, "net_qty": n}
        for p, n in ((other, 10), (query, qty))
    ]
    m, sent = plugin(monkeypatch, "indmoney", rows)
    monkeypatch.setattr(m, "_position_exchange", lambda row: row["exchange"])
    close(m, "SBIN", "NSE", product)
    assert sent == [("SELL", "75")]


@pytest.mark.parametrize(
    "product,exchange,held",
    [
        ("MIS", "NSE", "INTRADAY"),
        ("CNC", "NSE", "CNC"),
        ("CNC", "NSE", "NORMAL"),
        ("NRML", "NFO", "NORMAL"),
    ],
)
def test_definedge_closes_what_its_book_shows(monkeypatch, product, exchange, held):
    row = {"tradingsymbol": "X", "exchange": exchange, "product_type": held, "net_quantity": "75"}
    m, sent = plugin(monkeypatch, "definedge", {"status": "SUCCESS", "positions": [row]})
    close(m, "X", exchange, product)
    assert sent == [("SELL", "75")]


def test_definedge_prefers_the_exact_product(monkeypatch):
    rows = [
        {"tradingsymbol": "X", "exchange": "NSE", "product_type": p, "net_quantity": n}
        for p, n in (("NORMAL", "10"), ("CNC", "75"))
    ]
    m, sent = plugin(monkeypatch, "definedge", {"status": "SUCCESS", "positions": rows})
    close(m, "X", "NSE", "CNC")
    assert sent == [("SELL", "75")]


@pytest.mark.parametrize("qty", [None, "", "n/a"])
def test_groww_does_not_read_a_bad_quantity_as_flat(monkeypatch, qty):
    row = {"trading_symbol": "SBIN", "exchange": "NSE", "product": "MIS", "net_quantity": qty}
    m, sent = plugin(monkeypatch, "groww", ({"status": "success", "data": [row]}, 200))
    assert close(m, "SBIN", "NSE", "MIS")[1]["status"] == "error"
    assert not sent


def test_fivepaisa_does_not_read_a_failed_lookup_as_flat(monkeypatch):
    m, sent = plugin(monkeypatch, "fivepaisa", {"body": {"NetPositionDetail": []}}, token=None)
    with pytest.raises(PositionReadError):
        m.get_open_position("SBIN", "NSE", "N", "C", "I", "tok")
    assert close(m, "SBIN", "NSE", "MIS")[1]["status"] == "error"
    assert not sent
