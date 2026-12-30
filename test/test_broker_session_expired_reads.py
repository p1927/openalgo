"""Fork (Trade D763): a dead broker token never reads as an empty account or a done cancel.

The broker is faked below httpx's transport, so the plugin, the service and the
watch are the real ones.
"""

import importlib
import inspect
from types import SimpleNamespace

import httpx
import pytest

import database.settings_db as settings_db
from broker.paytm.api import order_api as paytm_orders
from broker.tradejini.api import order_api as tradejini_orders
from services import (
    basket_order_service,
    cancel_all_order_service,
    cancel_order_service,
    depth_service,
    history_service,
    modify_order_service,
    place_smart_order_service,
    quotes_service,
    reduce_only_service,
)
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


@pytest.fixture(scope="module", autouse=True)
def symbol_table():
    from database import symbol

    symbol.init_db()
    row = symbol.SymToken(
        symbol="SBIN", brsymbol="SBIN", name="SBIN", exchange="NSE", brexchange="NSE",
        token="12345", expiry="", strike=0, lotsize=1, instrumenttype="EQ", tick_size=0.05,
    )
    symbol.db_session.add(row)
    symbol.db_session.commit()
    yield
    symbol.db_session.delete(row)
    symbol.db_session.commit()


def _market_plugin(monkeypatch, name):
    """The services' symbol checks off; the plugin reads the SBIN row above."""
    if name == "indmoney":
        data = importlib.import_module("broker.indmoney.api.data")
        monkeypatch.setattr(data.BrokerData, "_get_scrip_code", lambda *a: "NSE_12345")
    monkeypatch.setattr(quotes_service, "validate_symbol_exchange", lambda *a, **k: (True, None))
    monkeypatch.setattr(
        quotes_service,
        "validate_symbols_bulk",
        lambda symbols, **k: (True, [dict(s, valid=True) for s in symbols], None),
    )


INDMONEY_DEAD = (401, b'{"status":"error","message":"Invalid token"}')
INDSTOCKS_QUOTE = "a:::b:::c"


@pytest.mark.parametrize(
    "name,reply",
    [
        ("dhan", DHAN_DEAD),
        ("indmoney", INDMONEY_DEAD),
        ("hdfcsky", NOREN_DEAD),
        ("hdfcsecurities", NOREN_DEAD),
        ("arrow", NOREN_DEAD),
        ("firstock", (401, b'{"status":"failed","message":"Invalid token"}')),
    ],
)
def test_a_refused_token_is_not_a_quote_of_zero(broker, monkeypatch, name, reply):
    _market_plugin(monkeypatch, name)
    broker["reply"] = reply
    args = (INDSTOCKS_QUOTE, "feed", name)
    ok, response, _ = quotes_service.get_quotes_with_auth(*args, "SBIN", "NSE")
    assert not ok and "Log in" in response["message"], response
    ok, response, _ = quotes_service.get_multiquotes_with_auth(
        *args, [{"symbol": "SBIN", "exchange": "NSE"}]
    )
    assert not ok and "Log in" in response["message"], response


def test_a_blocked_page_is_not_a_quote_of_zero(broker, monkeypatch):
    _market_plugin(monkeypatch, "hdfcsky")
    broker["reply"] = HTML_403
    ok, response, _ = quotes_service.get_quotes_with_auth("t", "f", "hdfcsky", "SBIN", "NSE")
    assert not ok and "could not read" in response["message"], response


def test_a_quote_the_broker_answered_passes_through(monkeypatch):
    """A price, or zeros nothing was refused for, is the broker's answer."""
    for data in ({"ltp": 12.5}, {"ltp": 0, "prev_close": 0}):
        module = SimpleNamespace(
            BrokerData=type("BrokerData", (), {"__init__": lambda self, token: None})
        )
        module.BrokerData.get_quotes = lambda self, s, e, data=data: dict(data)
        monkeypatch.setattr(quotes_service, "import_broker_module", lambda name, m=module: m)
        monkeypatch.setattr(quotes_service, "validate_symbol_exchange", lambda *a, **k: (True, None))
        ok, response, _ = quotes_service.get_quotes_with_auth("t", None, "dhan", "SBIN", "NSE")
        assert ok and response["data"] == data


def test_tradejini_says_so_when_its_feed_will_not_connect(monkeypatch):
    from broker.tradejini.api import data as tradejini

    handler = tradejini.BrokerData.__new__(tradejini.BrokerData)
    handler.ws = SimpleNamespace(connected=False, close=lambda: None)
    handler.connect_websocket = lambda: False
    with pytest.raises(ConnectionError, match="log in"):
        handler.get_quotes("SBIN", "NSE")


@pytest.mark.parametrize("name,reply", [("dhan", DHAN_DEAD), ("hdfcsky", NOREN_DEAD)])
def test_a_refused_token_is_not_an_empty_chart_or_depth(broker, monkeypatch, name, reply):
    _market_plugin(monkeypatch, name)
    monkeypatch.setattr(depth_service, "validate_symbol_exchange", lambda *a, **k: (True, None))
    monkeypatch.setattr(history_service, "validate_symbol_exchange", lambda *a, **k: (True, None))
    broker["reply"] = reply
    ok, response, _ = depth_service.get_depth_with_auth("a:::b:::c", "f", name, "SBIN", "NSE")
    assert not ok and "Log in" in response["message"], response
    ok, response, _ = history_service.get_history_with_auth(
        "a:::b:::c", "f", name, "SBIN", "NSE", "D", "2026-12-01", "2026-12-20"
    )
    assert not ok and "Log in" in response["message"], response


def _order(**kwargs):
    return {
        "apikey": "x", "strategy": "s", "symbol": "SBIN", "exchange": "NSE", "action": "SELL",
        "quantity": "2", "pricetype": "MARKET", "product": "MIS", "price": "0",
        "trigger_price": "0", "disclosed_quantity": "0", **kwargs,
    }  # fmt: skip


def test_a_reduce_only_proof_on_a_dead_token_says_log_in_again_and_sends_nothing(broker):
    broker["reply"] = NOREN_DEAD
    reason = reduce_only_service.refusal([_order()], "u", "x", "tok", "flattrade", False)
    assert "could not be read" in reason and "Log in to Flattrade again" in reason
    assert broker["sent"] == ["POST"]  # the order book read, which Noren sends as a POST


@pytest.mark.parametrize("name,reply", [("flattrade", NOREN_DEAD), ("shoonya", NOREN_DEAD)])
def test_a_basket_on_a_dead_token_is_refused_not_sent(broker, monkeypatch, name, reply):
    """Noren answers a dead token with HTTP 200 and no order id, which read as sent."""
    monkeypatch.setattr(basket_order_service, "get_analyze_mode", lambda: False)
    broker["reply"] = reply
    _ok, response, _ = basket_order_service.process_basket_order_with_auth(
        {"apikey": "x", "strategy": "s", "orders": [_order()]}, "tok", name, {"apikey": "x"}
    )
    (row,) = response["results"]
    assert row["status"] == "error" and "Log in" in row["message"], row
    assert "outcome_unknown" not in row


DHAN_SAYS = "Your Dhan session has expired. Log in to Dhan again in OpenAlgo."


def test_the_pnl_tracker_does_not_draw_a_flat_day_when_positions_are_unread(monkeypatch):
    from flask import Flask

    from blueprints import pnltracker
    from services import positionbook_service

    monkeypatch.setattr(pnltracker, "get_tradebook", lambda **k: (True, {"data": []}, 200))
    monkeypatch.setattr(pnltracker, "get_api_key_for_tradingview", lambda user: "x")
    monkeypatch.setattr(pnltracker, "get_auth_token", lambda user: "tok")
    monkeypatch.setattr(
        positionbook_service,
        "get_positionbook",
        lambda **k: (False, {"status": "error", "message": DHAN_SAYS}, 500),
    )
    app = Flask(__name__)
    app.secret_key = "t"
    with app.test_request_context(method="POST"):
        from flask import session

        session.update(broker="dhan", user="u")
        response, status = inspect.unwrap(pnltracker.get_pnl_data)()
    assert status == 500 and response.get_json()["message"] == DHAN_SAYS


def test_the_telegram_bot_passes_on_log_in_again():
    from services import telegram_bot_service as bot

    said = bot._failed("positions", {"status": "error", "message": DHAN_SAYS})
    assert said == f"Failed to fetch positions: {DHAN_SAYS}"
    assert bot._failed("funds", None) == "Failed to fetch funds"


def test_a_price_alert_that_cannot_read_its_price_says_so_once(monkeypatch):
    from services import flow_price_monitor_service as monitor

    client = SimpleNamespace(get_quotes=lambda **k: {"status": "error", "error": DHAN_SAYS})
    monkeypatch.setattr(monitor, "get_flow_client", lambda key: client)
    said = []
    monkeypatch.setattr(monitor.logger, "warning", said.append)
    alert = monitor.PriceAlert(
        workflow_id=1, symbol="SBIN", exchange="NSE", condition="greater_than",
        target_price=1.0, api_key="x",
    )  # fmt: skip
    watcher = object.__new__(monitor.FlowPriceMonitor)
    for _ in range(3):
        watcher._check_alert(alert)
    assert len(said) == 1 and "will not fire" in said[0] and "Log in" in said[0]


@pytest.fixture
def quiet_events(monkeypatch):
    for module in (modify_order_service, cancel_order_service, place_smart_order_service):
        monkeypatch.setattr(module.bus, "publish", lambda event: None)
        monkeypatch.setattr(module, "get_analyze_mode", lambda: False)


ZERODHA_DEAD = (403, b'{"status":"error","message":"Incorrect api_key or access_token.","error_type":"TokenException"}')
_WRITES = [("zerodha", ZERODHA_DEAD), ("dhan", DHAN_DEAD), ("flattrade", NOREN_DEAD)]


@pytest.mark.parametrize("name,reply", _WRITES)
def test_a_modify_on_a_dead_token_says_log_in_again(broker, quiet_events, name, reply):
    broker["reply"] = reply
    order = _order(orderid="1", pricetype="LIMIT", price="10")
    ok, response, _ = modify_order_service.modify_order_with_auth(order, "a:::tok", name, dict(order))
    assert not ok and "Log in" in response["message"], response


@pytest.mark.parametrize("name,reply", _WRITES)
def test_a_cancel_on_a_dead_token_says_log_in_again(broker, quiet_events, name, reply):
    broker["reply"] = reply
    ok, response, _ = cancel_order_service.cancel_order_with_auth("1", "a:::tok", name, {"orderid": "1"})
    assert not ok and "Log in" in response["message"], response


@pytest.mark.parametrize("name,reply", _WRITES)
def test_a_smart_order_on_a_dead_token_says_log_in_again_and_sends_nothing(
    broker, quiet_events, name, reply
):
    broker["reply"] = reply
    order = _order(position_size="0")
    ok, response, _ = place_smart_order_service.place_smart_order_with_auth(
        order, "a:::tok", name, dict(order)
    )
    assert not ok and "Log in" in response["message"], response


def test_tradejini_names_a_feed_that_refused_the_token(monkeypatch):
    """Its socket closes with "Unauthorized Access"; no HTTP reply ever says it."""
    from broker.tradejini.api import data as tradejini

    class Socket:
        connected = False

        def connect(self, _token):
            self.unauthorized = True  # as _on_connection records the close

        def close(self):
            pass

    monkeypatch.setattr(tradejini, "TradejiniWebSocket", Socket)
    module = SimpleNamespace(BrokerData=tradejini.BrokerData)
    monkeypatch.setattr(quotes_service, "import_broker_module", lambda name: module)
    monkeypatch.setattr(quotes_service, "validate_symbol_exchange", lambda *a, **k: (True, None))
    monkeypatch.setattr(tradejini, "get_token", lambda *a: "12345")
    ok, response, _ = quotes_service.get_quotes_with_auth("t", None, "tradejini", "SBIN", "NSE")
    assert not ok and "session has expired" in response["message"], response


def test_tradejini_records_an_unauthorized_close():
    from broker.tradejini.api import data as tradejini

    socket = tradejini.TradejiniWebSocket()
    socket._on_connection(None, {"s": "closed", "reason": "Unauthorized Access"})
    assert socket.unauthorized
