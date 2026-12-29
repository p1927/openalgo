"""Close all never sells a derivative hedge before, or without, buying back the short (Trade)."""

import ast
import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from utils.square_off import SquareOff

# No rows to order: the broker closes everything itself (alpaca, fyers), futures net per pair
# (coindcx), no close-all (stock_simulator).
NO_ROW_LOOP = {"alpaca", "coindcx", "fyers", "stock_simulator"}


def test_every_broker_close_all_uses_the_one_square_off_order():
    for path in Path(__file__).parents[1].glob("broker/*/api/order_api.py"):
        broker = path.parts[-3]
        source = path.read_text()
        for node in ast.parse(source).body:
            if isinstance(node, ast.FunctionDef) and node.name == "close_all_positions":
                body = ast.get_source_segment(source, node)
                assert broker in NO_ROW_LOOP or "SquareOff(" in body, broker


def test_square_off_order_and_hold():
    rows = [("NFO", 65), ("NSE", 10), ("NFO", -65), ("NSE", -10), ("NFO", -130)]
    book = SquareOff(rows, lambda r: r[1], lambda r: r[0])
    sent = []
    for row in book:
        sent.append(row)
        book.sent(row != ("NFO", -65))
    # Derivative shorts first; after a refusal the derivative long stays, cash still closes.
    assert sent == [("NFO", -65), ("NFO", -130), ("NSE", 10), ("NSE", -10)]
    assert book.held == [("NFO", 65)]


@pytest.mark.parametrize(
    ("broker", "rows"),
    [
        (
            "angel",
            {
                "status": True,
                "data": [
                    {
                        "netqty": q,
                        "symboltoken": s,
                        "exchange": "NFO",
                        "producttype": "CARRYFORWARD",
                    }
                    for s, q in (("LONG", "65"), ("SHORT", "-65"))
                ],
            },
        ),
        (
            "dhan",
            [
                {
                    "netQty": q,
                    "securityId": s,
                    "exchangeSegment": "NSE_FNO",
                    "productType": "MARGIN",
                }
                for s, q in (("LONG", 65), ("SHORT", -65))
            ],
        ),
    ],
)
@pytest.mark.parametrize("buy_back_accepted", [True, False])
def test_broker_close_all_buys_back_first_and_keeps_the_hedge(
    monkeypatch, broker, rows, buy_back_accepted
):
    api = importlib.import_module(f"broker.{broker}.api.order_api")
    sent = []

    def place(order, auth):
        sent.append(order["symbol"])
        ok = buy_back_accepted or order["action"] != "BUY"
        return SimpleNamespace(status=200), {}, "1" if ok else None

    monkeypatch.setattr(api, "get_positions", lambda *a, **k: rows)
    monkeypatch.setattr(api, "get_symbol", lambda token, exchange: token)
    monkeypatch.setattr(api, "place_order_api", place)

    answer, status = api.close_all_positions("key", "token")

    if buy_back_accepted:
        assert sent == ["SHORT", "LONG"] and status == 200
    else:
        assert sent == ["SHORT"] and status == 500
        assert "not sold" in answer["message"]


_ROW = {
    **dict.fromkeys(("netqty", "netQty", "Netqty", "NetQty", "qty", "net_qty", "Quantity"), "1"),
    **dict.fromkeys(("netQuantity", "quantity", "net_quantity", "size", "ntQty"), "1"),
    **dict.fromkeys(("flBuyQty", "buyquantity"), "1"),
    **dict.fromkeys(("exchange", "exch", "Exchange", "exc"), "NSE"),
    **dict.fromkeys(("exchangeSegment", "ExchangeSegment", "exchange_segment"), "NSECM"),
    **dict.fromkeys(("symbol", "tradingsymbol", "tradingSymbol", "trading_symbol", "Tsym"), "ABC"),
    **dict.fromkeys(("symboltoken", "token", "tok", "securityId", "security_id"), "1"),
    **dict.fromkeys(("ExchangeInstrumentId", "ExchangeInstrumentID", "instrument_token"), "1"),
    **dict.fromkeys(("Pcode", "prd", "prod", "product", "productType", "ProductType"), "MIS"),
    **dict.fromkeys(("producttype", "productname", "OrderFor", "ticker", "instrument"), "MIS"),
    "exSeg": "nse_cm",
    "ExchType": "C",
    "Exch": "N",
    "ScripCode": "1",
    "prdCode": "MIS",
    "stat": "Ok",
}
_LIST_BOOKS = {"aliceblue", "deltaexchange", "dhan", "dhan_sandbox", "flattrade", "indmoney"}
_LIST_BOOKS |= {"shoonya", "tradesmart", "zebu"}


def _book(broker, row):
    if broker in _LIST_BOOKS:
        return [row]
    data = {"zerodha": {"net": [row]}, "rupeezy": {"net": [row]}, "nuvama": {"pos": [row]}}.get(broker, [row])
    status = {"angel": True, "arrow": "success", "motilal": "SUCCESS", "mstock": True, "zerodha": "success"}
    book = {
        "status": status.get(broker, "success"),
        "stat": "Ok",
        "type": "success",
        "data": data,
        "positions": [row],
        "result": {"positionList": [row]},
        "body": {"NetPositionDetail": [row]},
    }
    return (book, 200) if broker == "groww" else book


@pytest.mark.parametrize(
    "broker",
    sorted(
        p.parts[-3]
        for p in Path(__file__).parents[1].glob("broker/*/api/order_api.py")
        if p.parts[-3] not in NO_ROW_LOOP
    ),
)
def test_a_refused_exit_is_never_reported_as_squared_off(monkeypatch, broker):
    """An HTTP 200 error reply with no order id, for every broker's close all."""
    api = importlib.import_module(f"broker.{broker}.api.order_api")
    sent = []
    reply = {"status": "error", "message": "refused"}

    def place(*args, **kwargs):
        sent.append(args)
        res = SimpleNamespace(status=200, status_code=200, is_unanswered=False)
        return res, dict(reply), None

    def patch(name, value):
        if hasattr(api, name):
            monkeypatch.setattr(api, name, value)

    patch("get_positions", lambda *a, **k: _book(broker, dict(_ROW)))
    patch("_request_positions", lambda *a: _book(broker, dict(_ROW)))  # fivepaisa's order read
    patch("_read", lambda *a, **k: {"positions": [{**_ROW, "exchange_segment": "NSE"}]})
    if broker == "samco":
        patch("get_positions", lambda auth: {"positionDetails": [dict(_ROW)]})
    patch("read_position_book", lambda name, fetch, ok: fetch())
    for name in ("get_symbol", "get_oa_symbol", "oa_symbol_for", "get_br_symbol"):
        patch(name, lambda *a, **k: "ABC")
    patch("_position_book_ok", lambda *a: True)
    patch("extract_positions", lambda response: [dict(_ROW)])
    patch("resolve_position", lambda position: ("ABC", "NSE"))
    patch("position_net_qty", lambda position: 1)
    patch("_square_off", lambda *a: (sent.append(a) or (None, "refused")))
    patch("place_order_api", place)
    if broker == "paytm":
        patch("get_api_response", lambda *a, **k: sent.append(a) or dict(reply))

    body, status = api.close_all_positions("k", "a")

    assert sent, "the exit order was never attempted"
    assert status != 200, body


def test_fyers_close_all_http_200_error_reply_is_not_success(monkeypatch):
    api = importlib.import_module("broker.fyers.api.order_api")
    reply = SimpleNamespace(status_code=200, json=lambda: {"s": "error", "message": "refused"})
    monkeypatch.setattr(api, "get_httpx_client", lambda: SimpleNamespace(request=lambda *a, **k: reply))
    body, status = api.close_all_positions("k", "a")
    assert status != 200, body
