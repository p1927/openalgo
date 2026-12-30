"""A live UI Exit that fails or is only partly sent writes an API log entry, not just the screen."""

import pytest
from flask import Flask

import utils.session as session_utils
from blueprints import orders
from database.auth_db import ApiKeyUnreadable
from utils.event_bus import bus


def _refused(data, auth):
    return None, {"status": "error", "message": "Exit only partly sent: 1755 of 3900"}, None


def _lost(data, auth):
    raise TimeoutError("read timed out")


def _placed(data, auth):
    return None, {"status": "success"}, "26123000001"


def _client(monkeypatch, broker_exit, read_key):
    monkeypatch.setattr(session_utils, "is_session_valid", lambda: True)
    monkeypatch.setattr(orders, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(orders, "get_auth_token", lambda user: "auth")
    monkeypatch.setattr(orders, "get_api_key_for_tradingview", read_key)
    monkeypatch.setattr(orders, "dynamic_import", lambda *a: {"place_smartorder_api": broker_exit})
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(orders.orders_bp)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "u"
        sess["broker"] = "dhan"
    return client


_LEG = {"symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "product": "NRML"}


def test_a_sent_exit_is_reported_sent_when_the_api_key_cannot_be_read(monkeypatch):
    def unreadable(user):
        raise ApiKeyUnreadable("could not be read")

    monkeypatch.setattr("services.reduce_only_service.leftover_stops", lambda *a: "")
    response = _client(monkeypatch, _placed, unreadable).post("/close_position", json=_LEG)

    assert response.status_code == 200
    assert response.get_json()["orderid"] == "26123000001"


@pytest.mark.parametrize(
    "broker_exit,status,words", [(_refused, 400, "1755 of 3900"), (_lost, 500, "read timed out")]
)
def test_a_failed_live_exit_is_logged(monkeypatch, broker_exit, status, words):
    events: list = []
    monkeypatch.setattr(bus, "publish", events.append)
    client = _client(monkeypatch, broker_exit, lambda user: "key")

    response = client.post("/close_position", json=_LEG)

    assert response.status_code == status
    assert [(e.topic, e.api_type, e.symbol, e.api_key) for e in events] == [
        ("order.failed", "closeposition", "NIFTY30DEC2624000CE", "key")
    ]
    assert words in events[0].error_message
