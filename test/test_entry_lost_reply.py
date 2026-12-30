"""An entry or a protective GTT whose broker reply was lost may be live: it must not read as never sent."""

from types import SimpleNamespace  # noqa: I001 - restx_api goes first (services import cycle)
from unittest.mock import patch

import httpx
import pytest
from flask import Flask

import restx_api  # noqa: F401, I001 - imported first, as the app does (services import cycle)
import blueprints.scalping as scalping
import database.scalping_db as scalping_db
import services.place_gtt_order_service as gtt_service
import services.place_order_service as place_order_service
import utils.session as session_utils
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE, _BrokerTransport


@pytest.mark.parametrize("status, tracked", [(502, True), (500, True), (400, False), (429, False)])
def test_a_scalping_entry_that_may_be_placed_is_in_the_scalping_book(monkeypatch, status, tracked):
    symbols = []
    monkeypatch.setattr(session_utils, "is_session_valid", lambda: True)
    monkeypatch.setattr(
        scalping, "_resolve_session_auth", lambda: ("t", "zerodha", "k", None, None)
    )
    monkeypatch.setattr(scalping, "_current_mode", lambda: "live")
    monkeypatch.setattr(scalping_db, "track_symbol", lambda *a, **k: symbols.append((a, k)))
    monkeypatch.setattr(
        place_order_service,
        "place_order",
        lambda **_: (False, {"status": "error", "message": "no"}, status),
    )
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test")
    app.register_blueprint(scalping.scalping_bp)

    response = app.test_client().post(
        "/scalping/api/order",
        json={
            "symbol": "INFY",
            "exchange": "NSE",
            "action": "BUY",
            "product": "MIS",
            "quantity": 1,
        },
    )

    assert response.status_code == status
    assert symbols == ([(("INFY", "NSE", "MIS"), {"mode": "live"})] if tracked else [])


def _gtt_that_raises(client):
    def place_gtt_order(data, auth):
        response = client.post("https://broker.example/gtt/triggers")
        return response, response.json(), "7"

    return SimpleNamespace(place_gtt_order=place_gtt_order)


def _gtt_that_catches(client):
    def place_gtt_order(data, auth):
        try:
            response = client.post("https://broker.example/gtt/triggers")
        except httpx.HTTPError as e:
            return SimpleNamespace(status=500), {"status": "error", "message": str(e)}, None
        return response, response.json(), "7"

    return SimpleNamespace(place_gtt_order=place_gtt_order)


@pytest.mark.parametrize("make_broker", [_gtt_that_raises, _gtt_that_catches])
@pytest.mark.parametrize("error, lost", [(httpx.ReadError, True), (httpx.ConnectError, False)])
def test_a_gtt_whose_reply_was_lost_says_it_may_have_been_placed(
    monkeypatch, make_broker, error, lost
):
    sent = []

    def fail(self, request):
        sent.append(request.method)
        raise error("dropped", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail)
    with (
        httpx.Client(transport=_BrokerTransport()) as client,
        patch.object(gtt_service, "get_analyze_mode", return_value=False),
        patch.object(gtt_service, "import_broker_gtt_module", return_value=make_broker(client)),
        patch.object(gtt_service.bus, "publish"),
    ):
        ok, body, status = gtt_service.place_gtt_order_with_auth(
            {"symbol": "INFY", "exchange": "NSE", "trigger_type": "SINGLE", "apikey": "k"},
            "token",
            "fakebroker",
            {"apikey": "k"},
        )

    assert ok is False
    assert sent == ["POST"], "a trigger is never sent twice"
    assert (body["message"] == UNANSWERED_ORDER_MESSAGE) is lost
    assert (status == 502) is lost
