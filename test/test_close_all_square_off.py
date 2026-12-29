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
