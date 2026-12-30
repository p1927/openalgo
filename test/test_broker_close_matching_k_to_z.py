"""A one-symbol close (smart order, position_size 0) finds the held row, brokers k to z. Fakes only."""

import importlib
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  # isort: skip
from utils.position_read import PositionReadError

SYM = "SBIN"


def _noren(product):
    return [{"tsym": SYM, "exch": "NSE", "prd": {"MIS": "I", "CNC": "C", "NRML": "M"}[product], "netqty": "10"}]


def _xts(product):
    return {"type": "success", "result": {"positionList": [{
        "TradingSymbol": "SBIN as XTS spells it", "ExchangeInstrumentId": 999,
        "ExchangeSegment": "NSECM", "ProductType": product, "Quantity": "10",
    }]}}  # fmt: skip


#: broker -> the book, shaped as that plugin's position book reads it, holding 10 of SYM.
BOOKS = {
    "kotak": lambda p: {"stat": "Ok", "data": [
        {"trdSym": SYM, "exSeg": "nse_cm", "prod": p, "flBuyQty": "10", "flSellQty": "0"}]},
    "motilal": lambda p: {"status": "SUCCESS", "data": [
        {"symboltoken": 999, "exchange": "NSE", "buyquantity": 10, "sellquantity": 0,
         "productname": {"MIS": "VALUEPLUS", "CNC": "DELIVERY", "NRML": "NORMAL"}[p]}]},
    "mstock": lambda p: {"status": True, "data": [
        {"symboltoken": "999", "exchange": "NSE", "instrumenttype": "", "netqty": "10",
         "producttype": {"MIS": "INTRADAY", "CNC": "DELIVERY", "NRML": "CARRYFORWARD"}[p]}]},
    "nubra": lambda p: {"portfolio": {"positions": [
        {"netQty": 10, "deliveryType": {"MIS": "IDAY", "CNC": "CNC", "NRML": "CNC"}[p]}]}},
    "nuvama": lambda p: {"data": {"pos": [{"sym": "999", "prdCode": p, "ntQty": "10"}]}},
    "pocketful": lambda p: {"status": "success", "data": [
        {"exchange": "NSE", "instrument_token": 999, "product": p, "net_quantity": 10}]},
    "rmoney": _xts,
    "rupeezy": lambda p: {"status": "success", "data": {"net": [
        {"ticker": "NSE:SBIN", "quantity": 10, "product": "INTRADAY" if p == "MIS" else "DELIVERY"}]}},
    "sahi": lambda p: {"positions": [
        {"symbol": SYM, "exchange_segment": "NSE", "net_qty": 10,
         "product": {"MIS": "I", "CNC": "C", "NRML": "M"}[p]}]},
    "samco": lambda p: {"status": "Success", "positionDetails": [
        {"tradingSymbol": SYM, "exchange": "NSE", "productCode": p, "netQuantity": "10",
         "transactionType": "BUY"}]},
    "shoonya": _noren,
    "tradesmart": _noren,
    "upstox": lambda p: {"status": "success", "data": [
        {"tradingsymbol": SYM, "exchange": "NSE", "quantity": 10, "product": "I" if p == "MIS" else "D"}]},
    "wisdom": _xts,
    "zebu": _noren,
    "zerodha": lambda p: {"status": "success", "data": {"net": [
        {"tradingsymbol": SYM, "exchange": "NSE", "product": p, "quantity": 10}]}},
}  # fmt: skip


def _plugin(monkeypatch, broker, book):
    m = importlib.import_module(f"broker.{broker}.api.order_api")
    sent = []

    def place(data, auth):
        sent.append((data["action"], int(float(data["quantity"]))))
        return SimpleNamespace(status=200), {"status": "success"}, "1"

    monkeypatch.setattr(m, "place_order_api", place)
    monkeypatch.setattr(m, "place_exit", lambda f, d, a, c: f(d, a), raising=False)
    monkeypatch.setattr(m, "_get_cached_positions", lambda auth: book)
    fakes = {
        "get_br_symbol": lambda s, e: s,
        "get_token": lambda s, e: "999",
        "resolve_instrument": lambda s, e: ("NSE:SBIN", "NSE_EQ", 1),
        "resolve_position": lambda row: (SYM, "NSE"),
    }
    for name, fake in fakes.items():
        if hasattr(m, name):
            monkeypatch.setattr(m, name, fake)
    return m, sent


def _close(m, product, exchange="NSE", symbol=SYM):
    data = {"symbol": symbol, "exchange": exchange, "product": product, "action": "BUY",
            "quantity": "0", "position_size": "0", "pricetype": "MARKET"}  # fmt: skip
    return m.place_smartorder_api(data, "tok")


@pytest.mark.parametrize("product", ["MIS", "CNC", "NRML"])
@pytest.mark.parametrize("broker", sorted(BOOKS))
def test_close_finds_the_held_row(monkeypatch, broker, product):
    m, sent = _plugin(monkeypatch, broker, BOOKS[broker](product))
    _close(m, product)
    assert sent == [("SELL", 10)]


@pytest.mark.parametrize("product", ["MIS", "CNC"])
@pytest.mark.parametrize("broker", sorted(BOOKS))
def test_close_leaves_another_products_row(monkeypatch, broker, product):
    other = {"MIS": "CNC", "CNC": "MIS"}[product]
    m, sent = _plugin(monkeypatch, broker, BOOKS[broker](other))
    _close(m, product)
    assert not sent


@pytest.mark.parametrize("instrumenttype,raw,exchange", [("OPTIDX", "NSE", "NFO"), ("FUTIDX", "BSE", "BFO")])
def test_mstock_closes_an_fno_row_reported_on_the_cash_exchange(monkeypatch, instrumenttype, raw, exchange):
    book = BOOKS["mstock"]("NRML")
    book["data"][0].update(exchange=raw, instrumenttype=instrumenttype, symboltoken=999)
    m, sent = _plugin(monkeypatch, "mstock", book)
    _close(m, "NRML", exchange)
    assert sent == [("SELL", 10)]
    # The same row is not the cash instrument that shares its token.
    sent.clear()
    _close(m, "NRML", raw)
    assert not sent


def test_mstock_position_book_names_an_fno_carry_forward_row_nrml(monkeypatch):
    od = importlib.import_module("broker.mstock.mapping.order_data")
    monkeypatch.setattr(od, "get_symbol", lambda t, e: "NIFTY30DEC26FUT")
    book = {"data": [{"symboltoken": "1", "exchange": "NSE", "instrumenttype": "FUTIDX",
                      "producttype": "CARRYFORWARD", "netqty": "75"}]}  # fmt: skip
    row = od.transform_positions_data(od.map_position_data(book))[0]
    assert (row["exchange"], row["product"]) == ("NFO", "NRML")


def test_upstox_matches_by_instrument_token_when_the_name_differs(monkeypatch):
    book = BOOKS["upstox"]("MIS")
    book["data"][0].update(tradingsymbol="spelled differently", instrument_token="999")
    m, sent = _plugin(monkeypatch, "upstox", book)
    _close(m, "MIS")
    assert sent == [("SELL", 10)]


@pytest.mark.parametrize(
    "broker,book",
    [
        ("nubra", {"portfolio": {"positions": [{"netQty": "?", "deliveryType": "IDAY"}]}}),
        ("rupeezy", {"status": "success", "data": {"net": [
            {"ticker": "NSE:SBIN", "quantity": "?", "product": "INTRADAY"}]}}),
        ("upstox", {"status": "success", "data": ["not a row"]}),
    ],
)  # fmt: skip
def test_an_unreadable_row_is_not_flat(monkeypatch, broker, book):
    m, sent = _plugin(monkeypatch, broker, book)
    with pytest.raises(PositionReadError):
        m.get_open_position(SYM, "NSE", m.map_product_type("MIS") if broker != "nubra" else "MIS", "tok")
    assert not sent


def test_wisdom_row_without_a_quantity_sends_nothing(monkeypatch):
    book = _xts("MIS")
    del book["result"]["positionList"][0]["Quantity"]
    m, sent = _plugin(monkeypatch, "wisdom", book)
    with pytest.raises(ValueError):
        _close(m, "MIS")
    assert not sent


@pytest.mark.parametrize(
    "broker,symbol,row",
    [
        ("coindcx", "BTCINR", {"_kind": "spot", "market": "BTCINR", "size": 10}),
        ("deltaexchange", "BTCUSD", {"product_symbol": "BTCUSD", "size": 10}),
    ],
)
def test_crypto_close_finds_the_held_row(monkeypatch, broker, symbol, row):
    m, sent = _plugin(monkeypatch, broker, [row])
    if broker == "coindcx":
        info = SimpleNamespace(instrumenttype="SPOT", brsymbol=symbol)
        monkeypatch.setattr(m, "resolve_instrument", lambda s, e: info)
    else:
        monkeypatch.setattr(m, "get_br_symbol", lambda s, e: s)
    _close(m, "CNC", "CRYPTO", symbol)
    assert sent == [("SELL", 10)]
