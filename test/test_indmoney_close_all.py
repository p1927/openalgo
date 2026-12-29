"""IndMoney "close all" must never report success while a position may still be open."""

import httpx
import pytest

import broker.indmoney.api.order_api as oa
from utils.position_read import position_read_failed_message

AUTH = "token"
ERROR = {"status": "error", "message": "HTTP 503: down"}


def _row(token, qty):
    return {"security_id": token, "net_qty": qty, "exchange_segment": "NSE"}


@pytest.fixture
def broker(monkeypatch):
    """`books[segment]` answers the positions query; `orders` records what was sent."""

    class Broker:
        books: dict = {}
        orders: list = []
        answers: dict = {}

    state = Broker()
    state.books, state.orders, state.answers = {}, [], {}

    def api(endpoint, auth, method="GET", payload="", params=None):
        return state.books.get((params["segment"], params["product"]), [])

    def place(order, auth):
        state.orders.append(order["symbol"])
        answer = state.answers.get(order["symbol"], {"status": "success", "orderid": "1"})
        if isinstance(answer, Exception):
            raise answer
        return None, answer, "1" if answer["status"] == "success" else None

    monkeypatch.setattr(oa, "get_api_response", api)
    monkeypatch.setattr(oa, "place_order_api", place)
    monkeypatch.setattr(oa, "get_symbol", lambda token, exchange: token)
    return state


def test_positions_that_cannot_be_read_are_not_reported_closed(broker):
    broker.books = dict.fromkeys(
        [
            ("derivative", "margin"), ("derivative", "intraday"), ("equity", "cnc"),
            ("equity", "intraday"), ("commodity", "margin"), ("commodity", "intraday"),
        ],
        ERROR,
    )

    answer, status = oa.close_all_positions("key", AUTH)

    assert status == 502
    assert answer["message"] == position_read_failed_message("indmoney")
    assert broker.orders == []


@pytest.mark.parametrize("junk", [{}, {"maintenance": True}, {"status": "success"}])
def test_a_reply_that_is_not_a_book_is_not_reported_closed(broker, monkeypatch, junk):
    monkeypatch.setattr(oa, "get_api_response", lambda *a, **k: junk)

    answer, status = oa.close_all_positions("key", AUTH)

    assert status == 502
    assert answer["message"] == position_read_failed_message("indmoney")
    assert oa.get_positions(AUTH)["status"] == "error"  # the Positions page


def test_one_unread_segment_closes_the_rest_and_says_so(broker):
    broker.books = {("equity", "intraday"): [_row("SBIN", 10)], ("derivative", "margin"): ERROR}

    answer, status = oa.close_all_positions("key", AUTH)

    assert broker.orders == ["SBIN"]
    assert status == 500 and "derivative positions could not be read" in answer["message"]


def test_a_rejected_or_unanswered_square_off_is_reported_and_the_others_still_go(broker):
    broker.books = {("equity", "intraday"): [_row("AAA", 1), _row("BBB", -2), _row("CCC", 3)]}
    broker.answers = {
        "AAA": {"status": "failure", "error": {"msg": "margin shortfall"}},
        "BBB": httpx.ReadTimeout("no answer"),
    }

    answer, status = oa.close_all_positions("key", AUTH)

    assert broker.orders == ["AAA", "BBB", "CCC"]
    assert status == 500
    assert "AAA: margin shortfall" in answer["message"]
    assert "BBB: no answer" in answer["message"] and "may have been placed" in answer["message"]
    assert "CCC" not in answer["message"]


def test_every_order_accepted_is_success_and_an_empty_book_is_nothing_to_do(broker):
    assert oa.close_all_positions("key", AUTH) == ({"message": "No Open Positions Found"}, 200)

    broker.books = {("equity", "intraday"): [_row("SBIN", 10)]}

    assert oa.close_all_positions("key", AUTH)[1] == 200


def test_cancel_all_keeps_going_past_an_unusable_cancel_reply(monkeypatch):
    book = [{"id": "EQ-1", "status": "PENDING"}, {"id": "EQ-2", "status": "PENDING"}]
    monkeypatch.setattr(oa, "get_order_book", lambda auth: book)

    def cancel(orderid, auth):
        if orderid == "EQ-1":
            raise ValueError("<html>502</html>")  # json.loads on a gateway page
        return {"status": "success"}, 200

    monkeypatch.setattr(oa, "cancel_order", cancel)

    assert oa.cancel_all_orders_api({}, AUTH) == (["EQ-2"], ["EQ-1"])


@pytest.mark.parametrize("reply", [ERROR, None])
def test_cancel_all_with_an_unread_order_book_is_not_a_success(monkeypatch, reply):
    monkeypatch.setattr(oa, "get_order_book", lambda auth: reply)

    with pytest.raises(RuntimeError, match="order book not read"):
        oa.cancel_all_orders_api({}, AUTH)
