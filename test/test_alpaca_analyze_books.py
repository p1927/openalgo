"""Alpaca analyze mode is its own paper account: every book and order goes there, not the sandbox."""

from unittest.mock import patch

import pytest

from broker.alpaca.api import order_api
from database import settings_db
from services import holdings_service, orderbook_service, positionbook_service, tradebook_service

ORDER = {"id": "o1", "symbol": "AAPL", "qty": "10", "filled_qty": "10", "side": "buy",
         "type": "market", "status": "filled", "filled_avg_price": "100"}
FILL = {"id": "f1", "activity_type": "FILL", "order_id": "o1", "symbol": "AAPL", "side": "buy",
        "qty": "10", "price": "100", "transaction_time": "2026-12-29T15:00:00Z"}
POSITION = {"symbol": "AAPL", "qty": "10", "side": "long", "avg_entry_price": "100",
            "current_price": "110", "unrealized_pl": "100"}


@pytest.fixture(autouse=True)
def _settings_db():
    settings_db.init_db()


def _read(service, fn, answer):
    with patch("database.settings_db.get_analyze_mode", return_value=True):
        with patch.object(order_api, "alpaca_request", return_value=(200, answer)):
            ok, body, code = getattr(service, fn)("k", "alpaca", {"apikey": "k"})
    assert (ok, code) == (True, 200), body
    return body["data"]


def test_order_book():
    data = _read(orderbook_service, "get_orderbook_with_auth", [ORDER])
    assert data["orders"][0]["orderid"] == "o1"
    assert data["orders"][0]["order_status"] == "complete"
    assert data["statistics"]["total_completed_orders"] == 1


def test_trade_book():
    row = _read(tradebook_service, "get_tradebook_with_auth", [FILL])[0]
    assert (row["orderid"], row["action"], row["quantity"], row["average_price"]) == ("o1", "BUY", 10, 100)


def test_position_book_and_holdings_keep_the_quantity():
    row = _read(positionbook_service, "get_positionbook_with_auth", [dict(POSITION)])[0]
    assert (row["quantity"], row["average_price"], row["ltp"]) == (10, 100, 110)
    data = _read(holdings_service, "get_holdings_with_auth", [dict(POSITION)])
    assert data["holdings"][0]["pnlpercent"] == 10
    assert data["statistics"]["totalholdingvalue"] == 1100


def test_trade_book_reads_every_page_of_today():
    page = [{**FILL, "id": str(i)} for i in range(100)]
    with patch.object(order_api, "alpaca_request", side_effect=[(200, page), (200, [FILL])]) as sent:
        assert len(order_api.get_trade_book("k")) == 101
    assert sent.call_args.kwargs["params"]["page_token"] == "99"
    assert "after" in sent.call_args.kwargs["params"]
