"""A scalping entry clicked on an Analyze screen carries that to the order service, which refuses it in LIVE."""

import pytest
from flask import Flask

import blueprints.scalping as scalping
import restx_api  # noqa: F401 - imported first, as the app does (services import cycle)
import services.place_order_service as place_order_service
import utils.session as session_utils


@pytest.fixture
def sent(monkeypatch):
    orders = []

    def place_order(order_data, **_kwargs):
        orders.append(order_data)
        return False, {"status": "error", "message": "refused"}, 409

    monkeypatch.setattr(session_utils, "is_session_valid", lambda: True)
    monkeypatch.setattr(scalping, "_resolve_session_auth", lambda: ("t", "zerodha", "k", None, None))
    monkeypatch.setattr(place_order_service, "place_order", place_order)
    return orders


@pytest.mark.parametrize("paper", [True, False])
def test_order_route_passes_require_analyze_only_when_asked(sent, paper):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test")
    app.register_blueprint(scalping.scalping_bp)
    body = {"symbol": "INFY", "exchange": "NSE", "action": "BUY", "product": "MIS", "quantity": 1}
    if paper:
        body["require_analyze"] = True

    response = app.test_client().post("/scalping/api/order", json=body)

    assert response.status_code == 409
    assert sent[0].get("require_analyze", False) is paper
