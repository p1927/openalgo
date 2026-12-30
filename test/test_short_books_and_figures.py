"""Fork (Trade): a dropped row or a missing part of a figure is an error, not a smaller number.

The broker is faked below httpx's transport, so the plugin and the service are the real ones.
"""

import json

import httpx
import pytest

import database.settings_db as settings_db
from broker.tradejini.mapping import order_data as tradejini_mapping
from services.funds_service import get_funds_with_auth
from services.holdings_service import get_holdings_with_auth
from services.orderbook_service import get_orderbook_with_auth
from services.positionbook_service import get_positionbook_with_auth
from services.tradebook_service import get_tradebook_with_auth


@pytest.fixture(autouse=True)
def live_mode(monkeypatch):
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setenv("BROKER_API_KEY", "key:::id:::secret")
    monkeypatch.setenv("BROKER_API_SECRET", "secret")


@pytest.fixture
def replies(monkeypatch):
    """Answer by a piece of the URL: (status, body) or an exception; "" answers the rest."""
    routes = {}

    def handle(_transport, request):
        url = str(request.url)
        piece = next((p for p in routes if p and p in url), "")
        reply = routes[piece]
        if isinstance(reply, type):
            raise reply("faked", request=request)
        return httpx.Response(reply[0], content=json.dumps(reply[1]).encode(), request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return routes


GOOD_SYM = {"id": "SBIN_EQ_NSE", "sym": "SBIN", "exch": "NSE", "trdSym": "SBIN-EQ"}


@pytest.mark.parametrize(
    "read,row",
    [
        (get_orderbook_with_auth, "bad"),
        (get_tradebook_with_auth, {"sym": GOOD_SYM, "fillQty": "x"}),
        (get_positionbook_with_auth, {"sym": GOOD_SYM, "netQty": 5, "netAvgPrice": "x"}),
        (get_holdings_with_auth, {"sym": GOOD_SYM, "qty": "x"}),
    ],
)
def test_tradejini_row_that_cannot_be_read_fails_the_book(replies, read, row):
    data = {"holdings": [row]} if read is get_holdings_with_auth else [row]
    replies[""] = (200, {"s": "ok", "d": data})
    ok, response, _ = read("token", "tradejini", None)
    assert not ok, response
    assert response["status"] == "error"


@pytest.mark.parametrize(
    "mapper,data",
    [
        (tradejini_mapping.map_position_data, [{"netQty": 5, "netAvgPrice": "x"}]),
        (tradejini_mapping.transform_holdings_data, [{"qty": 1}]),
    ],
)
def test_tradejini_mapping_drops_no_row(mapper, data):
    with pytest.raises(Exception, match="."):
        mapper(data)


ZERODHA_MARGINS = {
    "status": "success",
    "data": {
        segment: {
            "utilised": {"debits": 0},
            "available": {"collateral": 0, "live_balance": 500},
        }
        for segment in ("equity", "commodity")
    },
}


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, (429, {}), (503, {})])
def test_funds_with_the_position_part_unread_is_an_error(replies, failure):
    replies.update({"": (200, ZERODHA_MARGINS), "/portfolio/positions": failure})
    ok, response, _ = get_funds_with_auth("token", "zerodha", None)
    assert not ok, response


@pytest.mark.parametrize(
    "positions",
    [
        (200, {"status": "success", "data": {"net": []}}),
        # Refused, not unanswered: an account without that product still sees its cash.
        (403, {"status": "error", "message": "not enabled"}),
    ],
)
def test_funds_keep_the_cash_when_the_part_was_answered(replies, positions):
    replies.update({"": (200, ZERODHA_MARGINS), "/portfolio/positions": positions})
    ok, response, _ = get_funds_with_auth("token", "zerodha", None)
    assert ok and float(response["data"]["availablecash"]) == 1000, response
