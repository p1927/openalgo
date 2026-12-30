"""Fork (Trade): a broker read that failed is an error, never an empty account.

The broker is faked below httpx's transport, so the plugin, the service and the
watch are the real ones.
"""

import httpx
import pytest

import database.settings_db as settings_db
from services import cancel_all_order_service
from services.funds_service import get_funds_with_auth
from services.holdings_service import get_holdings_with_auth
from services.orderbook_service import get_orderbook_with_auth
from services.tradebook_service import get_tradebook_with_auth

LIMITED = (429, b'{"message":"Too many requests"}')
BAD_REQUEST = (400, b'{"status":"error","message":"boom"}')


@pytest.fixture(autouse=True)
def live_mode(monkeypatch):
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(cancel_all_order_service, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(cancel_all_order_service.bus, "publish", lambda event: None)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    monkeypatch.setenv("BROKER_API_KEY", "key:::id:::secret")
    monkeypatch.setenv("BROKER_API_SECRET", "secret")


@pytest.fixture
def broker(monkeypatch):
    """Answer broker requests with the queued replies, the last one for all that follow."""
    state = {"replies": [], "n": 0}

    def handle(_transport, request):
        reply = state["replies"][min(state["n"], len(state["replies"]) - 1)]
        state["n"] += 1
        if isinstance(reply, type):
            raise reply("faked", request=request)
        return httpx.Response(reply[0], content=reply[1], request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return state


FAILED = [
    ("dhan", get_holdings_with_auth, httpx.ReadTimeout),
    ("fyers", get_holdings_with_auth, httpx.ConnectError),
    ("tradejini", get_tradebook_with_auth, httpx.ReadTimeout),
    ("angel", get_orderbook_with_auth, LIMITED),
    ("dhan", get_funds_with_auth, LIMITED),
    ("dhan", get_funds_with_auth, BAD_REQUEST),
    ("zerodha", get_tradebook_with_auth, (200, b'{"status":"error","message":"boom"}')),
    ("upstox", get_tradebook_with_auth, (200, b'{"status":"error","errors":[{}]}')),
    ("angel", get_holdings_with_auth, (200, b'{"status":false,"message":"boom","data":null}')),
    ("fyers", get_orderbook_with_auth, (200, b'{"s":"error","message":"boom"}')),
    ("shoonya", get_holdings_with_auth, LIMITED),
]


@pytest.mark.parametrize("name,read,reply", FAILED)
def test_a_failed_read_is_not_an_empty_account(broker, name, read, reply):
    broker["replies"] = [reply]
    ok, response, _ = read("a:::b:::c", name, None)
    assert not ok, response
    assert response["status"] == "error"


@pytest.mark.parametrize(
    "name,read,reply",
    [
        ("shoonya", get_orderbook_with_auth, (200, b'{"stat":"Not_Ok","emsg":"no data"}')),
        ("dhan", get_orderbook_with_auth, (200, b"[]")),
        ("zerodha", get_tradebook_with_auth, (200, b'{"status":"success","data":[]}')),
    ],
)
def test_a_really_empty_book_stays_empty(broker, name, read, reply):
    broker["replies"] = [reply]
    ok, response, _ = read("a:::b:::c", name, None)
    assert ok, response


def test_a_read_that_succeeds_on_retry_is_believed(broker):
    broker["replies"] = [httpx.RemoteProtocolError, (200, b"[]")]
    ok, response, _ = get_orderbook_with_auth("t", "dhan", None)
    assert ok, response


@pytest.mark.parametrize("reply", [httpx.ReadTimeout, LIMITED])
def test_cancel_all_is_not_done_when_the_book_was_not_read(broker, reply):
    broker["replies"] = [reply]
    ok, response, _ = cancel_all_order_service.cancel_all_orders_with_auth(
        {}, "token", "zerodha", {"strategy": "s"}
    )
    assert not ok, response
    assert response["status"] == "error"


@pytest.mark.parametrize("code", ["EC916", "EC920"])
def test_aliceblue_empty_codes_are_empty_books(code):
    from utils.broker_session_refused import unread_book_message

    body = f'{{"stat":"Not_Ok","emsg":"{code}"}}'.encode()
    assert unread_book_message("aliceblue", "order book", [body]) is None
