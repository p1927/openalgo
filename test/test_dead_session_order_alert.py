"""Fork (Trade D763): an order dropped because the broker session ended pings the trader.

Fakes only: no broker, no database.
"""

import pytest
from flask import Flask, jsonify

import database.auth_db
from utils import broker_session_refused as refused
from utils import event_bus

ORDER = {"apikey": "right", "strategy": "s", "action": "SELL", "quantity": "75", "symbol": "NIFTY"}


@pytest.fixture
def pings(monkeypatch):
    seen = []
    refused._ALERTED.clear()
    monkeypatch.setattr(event_bus.bus, "publish", seen.append)
    monkeypatch.setattr(
        database.auth_db, "verify_api_key", lambda key: "trader" if key == "right" else None
    )
    return seen


def _post(path, body):
    app = Flask(__name__)

    @app.post("/api/v1/<name>")
    def refuse(name):
        return jsonify({"status": "error", "message": "Invalid openalgo apikey"}), 403

    app.after_request(refused.explain_apikey_response)
    return app.test_client().post(path, json=body)


def test_a_dropped_order_pings_once(pings):
    for _ in range(3):
        response = _post("/api/v1/placeorder", ORDER)

    assert response.get_json()["message"] == refused.SESSION_ENDED_FOR_APIKEY
    assert [(p.username, p.kind) for p in pings] == [("trader", "sign_in")]
    assert "SELL 75 NIFTY was not sent" in pings[0].text


def test_a_read_or_a_wrong_key_pings_nobody(pings):
    _post("/api/v1/funds", ORDER)
    _post("/api/v1/placeorder", {**ORDER, "apikey": "wrong"})

    assert pings == []


def test_a_queued_chartink_order_that_is_dropped_pings(pings, monkeypatch):
    import services.place_order_service
    from blueprints import chartink

    monkeypatch.setattr(
        services.place_order_service,
        "place_order",
        lambda **kw: (False, {"status": "error", "message": "Invalid openalgo apikey"}, 403),
    )
    payload = {**ORDER, "exchange": "NSE", "product": "MIS", "pricetype": "MARKET"}

    ok, _detail = chartink._place_in_process("placeorder", payload)

    assert not ok
    assert [p.username for p in pings] == ["trader"]
