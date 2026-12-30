"""Fork (Trade): a book with one segment or half unread is an error, not a shorter book."""


import httpx
import pytest

from broker.groww.api import order_api as groww
from broker.hdfcsky.api import order_api as hdfcsky


@pytest.fixture
def replies(monkeypatch):
    """Answer by a piece of the request URL: (status, body), or an exception class."""
    routes = {}

    def handle(_transport, request):
        for piece, reply in routes.items():
            if piece in str(request.url):
                if isinstance(reply, type):
                    raise reply("faked", request=request)
                return httpx.Response(reply[0], json=reply[1], request=request)
        raise AssertionError(f"no reply for {request.url}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setenv("BROKER_API_KEY", "key:::id:::secret")
    return routes


def _listing(*rows):
    return 200, {"status": "SUCCESS", "payload": {"order_list": list(rows), "positions": []}}


FAILURE = {"status": "FAILURE", "error": {"code": "GA000", "message": "boom"}}
CASH_ROW = {"groww_order_id": "1"}


@pytest.mark.parametrize("status", [429, 500, 503])
def test_groww_order_book_with_fno_busy_or_down_is_an_error(replies, status):
    replies.update({"segment=CASH": _listing(CASH_ROW), "segment=FNO": (status, FAILURE)})
    assert groww.get_order_book("token").get("status") == "error"


def test_groww_order_book_keeps_cash_when_fno_is_refused(replies):
    """An account without F&O: Groww answers the segment with a refusal."""
    replies.update({"segment=CASH": _listing(CASH_ROW), "segment=FNO": (400, FAILURE)})
    assert len(groww.get_order_book("token")["data"]) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_groww_position_book_with_fno_busy_or_down_is_an_error(replies, status):
    replies.update({"segment=CASH": _listing(), "segment=FNO": (status, FAILURE)})
    response, _code = groww.get_positions("token", include_ltp=False)
    assert response["status"] == "error"


def test_groww_smart_order_read_still_serves_cash_when_fno_is_down(replies):
    replies.update({"segment=CASH": _listing(), "segment=FNO": (503, FAILURE)})
    response, _code = groww.get_positions("token", strict=True)
    assert response["status"] == "success" and response["failed_segments"] == ["FNO"]


@pytest.mark.parametrize("broken", ["type=pending", "type=completed"])
@pytest.mark.parametrize("reply", [httpx.ReadTimeout, (500, {"status": "error", "message": "boom"})])
def test_hdfcsky_order_book_with_one_half_unread_is_an_error(replies, broken, reply):
    good = (200, {"status": "success", "data": {"orders": [{"oms_order_id": "1"}]}})
    replies.update({"type=pending": good, "type=completed": good, broken: reply})
    assert hdfcsky.get_order_book("token").get("status") == "error"


def test_hdfcsky_half_that_says_no_orders_is_empty(replies):
    good = (200, {"status": "success", "data": {"orders": [{"oms_order_id": "1"}]}})
    replies.update(
        {"type=pending": (200, {"status": "error", "message": "No orders found"}), "type=completed": good}
    )
    assert len(hdfcsky.get_order_book("token")["data"]["orders"]) == 1
