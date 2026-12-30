"""Fork (Trade D763): a dead broker token never reads as an empty account or a done cancel.

The broker is faked below httpx's transport, so the plugin, the service and the
watch are the real ones.
"""

import httpx
import pytest

import database.settings_db as settings_db
from broker.paytm.api import order_api as paytm_orders
from broker.tradejini.api import order_api as tradejini_orders
from services import cancel_all_order_service
from services.funds_service import get_funds_with_auth
from services.holdings_service import get_holdings_with_auth
from services.orderbook_service import get_orderbook_with_auth
from services.tradebook_service import get_tradebook_with_auth
from utils import broker_session_refused as guard
from utils.position_read import PositionReadError, read_position_book

DHAN_DEAD = (
    401,
    b'{"errorType":"Invalid_Authentication","errorCode":"DH-901","errorMessage":"invalid or expired"}',
)
NOREN_DEAD = (200, b'{"stat":"Not_Ok","emsg":"Session Expired :  Invalid Session Key"}')
HTML_403 = (403, b"<html><body>Request blocked</body></html>")


@pytest.fixture(autouse=True)
def live_mode(monkeypatch):
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(cancel_all_order_service, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(cancel_all_order_service.bus, "publish", lambda event: None)
    monkeypatch.setenv("BROKER_API_KEY", "key:::id:::secret")
    monkeypatch.setenv("BROKER_API_SECRET", "secret")


@pytest.fixture
def broker(monkeypatch):
    """Answer every broker request with the set (status, body); record what was sent."""
    state = {"reply": DHAN_DEAD, "sent": []}

    def handle(_transport, request):
        state["sent"].append(request.method)
        status, body = state["reply"]
        return httpx.Response(status, content=body, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return state


@pytest.mark.parametrize(
    "name,read,reply",
    [
        ("zerodha", get_funds_with_auth, (403, b'{"error_type":"TokenException"}')),
        ("dhan", get_funds_with_auth, DHAN_DEAD),
        ("dhan", get_holdings_with_auth, DHAN_DEAD),
        ("flattrade", get_holdings_with_auth, NOREN_DEAD),
        ("fyers", get_holdings_with_auth, (401, b'{"s":"error","code":-16}')),
        (
            "fyers",
            get_orderbook_with_auth,
            (200, b'{"s":"error","message":"Could not authenticate the user"}'),
        ),
        ("tradejini", get_tradebook_with_auth, (401, b"")),
    ],
)
def test_a_refused_token_says_log_in_again(broker, name, read, reply):
    broker["reply"] = reply
    ok, response, _ = read("token", name, None)
    assert not ok, response
    assert "Log in" in response["message"] and "expired" in response["message"]


@pytest.mark.parametrize(
    "name,read",
    [
        ("zerodha", get_funds_with_auth),
        ("upstox", get_funds_with_auth),
        ("dhan", get_holdings_with_auth),
        ("fyers", get_holdings_with_auth),
    ],
)
def test_a_blocked_page_is_not_an_empty_account(broker, name, read):
    broker["reply"] = HTML_403
    ok, response, _ = read("token", name, None)
    assert not ok, response
    assert "could not read" in response["message"]


@pytest.mark.parametrize(
    "name,read,reply",
    [
        ("dhan", get_holdings_with_auth, (200, b"[]")),
        ("dhan", get_orderbook_with_auth, (200, b"[]")),
        # Dhan's own "you have none", sent with an error status.
        (
            "dhan",
            get_holdings_with_auth,
            (500, b'{"errorCode":"DH-1111","errorMessage":"No holdings available"}'),
        ),
        ("zerodha", get_tradebook_with_auth, (200, b'{"status":"success","data":[]}')),
    ],
)
def test_a_really_empty_book_stays_empty(broker, name, read, reply):
    broker["reply"] = reply
    ok, response, _ = read("token", name, None)
    assert ok, response


def test_the_position_read_before_an_order_says_log_in_again(broker):
    broker["reply"] = NOREN_DEAD

    def fetch():
        return httpx_client().get("https://api.flattrade.in/positions").json()

    with pytest.raises(PositionReadError, match="could not read.*Log in to Flattrade again"):
        read_position_book("flattrade", fetch, lambda r: isinstance(r, list))


def httpx_client():
    from utils.httpx_client import get_httpx_client

    return get_httpx_client()


@pytest.mark.parametrize("plugin,name", [(paytm_orders, "paytm"), (tradejini_orders, "tradejini")])
def test_cancel_all_is_not_done_when_the_book_was_not_read(broker, plugin, name):
    broker["reply"] = (401, b'{"message":"Invalid token"}')
    ok, response, _ = cancel_all_order_service.cancel_all_orders_with_auth(
        {}, "token", name, {"strategy": "s"}
    )
    assert not ok, response
    assert response["status"] == "error" and "expired" in response["message"]
    assert set(broker["sent"]) == {"GET"}


def test_a_right_key_with_no_broker_session_is_told_to_log_in(monkeypatch):
    import database.auth_db as auth_db

    monkeypatch.setattr(auth_db, "verify_api_key", lambda key: "trader" if key == "right" else None)
    wrong = "Invalid openalgo apikey"
    assert "Log in" in guard.explain_apikey_refusal(wrong, "right")
    assert guard.explain_apikey_refusal(wrong, "other") == wrong

    from flask import Blueprint, Flask, jsonify

    app = Flask(__name__)
    bp = Blueprint("t", __name__)
    bp.route("/funds", methods=["POST"])(lambda: (jsonify(status="error", message=wrong), 403))
    bp.after_request(guard.explain_apikey_response)
    app.register_blueprint(bp)
    reply = app.test_client().post("/funds", json={"apikey": "right"})
    assert reply.status_code == 403 and "Log in" in reply.get_json()["message"]
