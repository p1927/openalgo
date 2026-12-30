"""Approve All releases a sell only behind the whole hedge buy (Trade D714): every order of it shown
filled, and for the quantity queued, not merely the part that was accepted."""

import json
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (the app's import order; a blueprint imported first hits a cycle)
import blueprints.orders as orders

SYMBOL = "NIFTY30DEC3024500CE"


def _row(api_type, data, broker_order_id):
    return SimpleNamespace(
        id=1,
        api_type=api_type,
        status="approved",
        user_id="u",
        order_data=json.dumps(data),
        broker_order_id=broker_order_id,
        broker_status="partial",
        approved_at_ist="2030-12-01 10:00:00 IST",
    )


def _buy(quantity, symbol=SYMBOL):
    return {"symbol": symbol, "exchange": "NFO", "action": "BUY", "quantity": str(quantity)}


def _filled(quantity, status="complete"):
    return {"symbol": SYMBOL, "action": "BUY", "quantity": quantity, "order_status": status}


def _unfilled(monkeypatch, row, book):
    import database.action_center_db as db

    monkeypatch.setattr(db, "get_pending_orders", lambda *a, **k: [row])
    monkeypatch.setattr(db, "get_ist_timestamp", lambda: "2030-12-01 11:00:00 IST")
    monkeypatch.setattr(orders, "_order_book_by_id", lambda user: book)
    return orders._unfilled_earlier_buys("u")


@pytest.mark.parametrize(
    "api_type,data",
    [
        ("splitorder", {**_buy(225), "splitsize": 75}),
        ("basketorder", {"orders": [_buy(75), _buy(75), _buy(75)]}),
        ("optionsorder", {"action": "BUY", "quantity": "225", "offset": "OTM2"}),
        ("optionsmultiorder", {"legs": [{"action": "BUY", "quantity": "225", "offset": "OTM2"}]}),
    ],
)
def test_a_part_placed_buy_is_not_a_filled_hedge(monkeypatch, api_type, data):
    row = _row(api_type, data, "a")  # one slice accepted and filled, the others refused
    assert _unfilled(monkeypatch, row, {"a": _filled(75)})


def test_every_slice_filled_is_a_hedge(monkeypatch):
    row = _row("splitorder", {**_buy(150), "splitsize": 75}, "a,b")
    assert not _unfilled(monkeypatch, row, {"a": _filled(75), "b": _filled("75")})


def test_an_order_missing_from_the_book_is_not_filled(monkeypatch):
    row = _row("smartorder", _buy(75), "a,b")
    assert _unfilled(monkeypatch, row, {"a": _filled(75)})


def test_an_unreadable_quantity_is_not_filled(monkeypatch):
    row = _row("placeorder", _buy(75), "a")
    assert _unfilled(monkeypatch, row, {"a": _filled(None)})


def test_a_sliced_buy_back_is_checked_on_every_slice():
    row = _row("placeorder", _buy(3600), None)
    reply = {"status": "success", "orderid": "a", "orderids": ["a", "b"]}
    assert orders._buy_order_ids(row, reply) == ["a", "b"]
