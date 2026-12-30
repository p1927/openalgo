"""Paytm's trade book values a completed order by its quantity, and no other order at all."""

from broker.paytm.api import order_api
from broker.paytm.mapping import order_data
from broker.paytm.mapping.order_data import transform_tradebook_data
from database import settings_db
from services.tradebook_service import get_tradebook_with_auth


def test_a_completed_order_is_worth_its_whole_quantity():
    [trade] = transform_tradebook_data(
        [
            {
                "display_status": "Successful",
                "quantity": 75,
                "remaining_quantity": 0,
                "avg_traded_price": 10.0,
            }
        ]
    )
    assert trade["trade_value"] == 750.0


def test_an_unfinished_order_has_no_known_value():
    rows = [
        {
            "display_status": status,
            "quantity": 75,
            "remaining_quantity": 25,
            "avg_traded_price": 10.0,
        }
        for status in ("Pending", "Cancelled", "Rejected")
    ]
    rows.append({"display_status": "Successful", "quantity": 75})  # no price stated
    assert [t["trade_value"] for t in transform_tradebook_data(rows)] == [None] * 4


def test_only_an_order_shown_to_have_traded_is_a_trade_and_its_size_is_not_guessed(monkeypatch):
    """A fake Paytm order book, read through the trade book service."""
    book = [
        {
            "order_no": order_no,
            "display_status": status,
            "quantity": 75,
            "avg_traded_price": price,
            "txn_type": "B",
            "exchange": "NSE",
            "instrument": "OPTIDX",
            "product": "I",
            "security_id": "1",
        }
        for order_no, status, price in (
            ("done", "Successful", 10.0),
            ("part", "Cancelled", 10.0),
            ("rejected", "Rejected", 0),
            ("pending", "Pending", 0.0),
            ("cancelled", "Cancelled", None),
        )
    ]
    monkeypatch.setattr(order_api, "get_api_response", lambda *a, **k: {"data": book})
    monkeypatch.setattr(order_data, "get_symbol", lambda **k: "NIFTY")
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)

    ok, response, _ = get_tradebook_with_auth("token", "paytm", None)

    assert ok
    assert {t["orderid"]: t["quantity"] for t in response["data"]} == {"done": 75, "part": None}
