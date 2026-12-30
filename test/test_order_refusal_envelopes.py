"""Fork (Trade D676/D763): a refusal answered with HTTP 200 is never an order that was placed.

The bodies are each plugin's own envelope. Fake broker only: nothing is sent anywhere.
"""

import pytest

from services import place_order_service, place_smart_order_service, reduce_only_service
from utils.order_outcome import refusal_reason, refused_reply

REFUSALS = {
    "noren": ({"stat": "Not_Ok", "emsg": "RED:Margin Shortfall"}, "RED:Margin Shortfall"),
    "noren-session": (
        {"stat": "Not_Ok", "emsg": "Session Expired :  Invalid Session Key"},
        "Session Expired :  Invalid Session Key",
    ),
    "fyers": ({"s": "error", "code": -99, "message": "margin shortfall"}, "margin shortfall"),
    "xts": ({"type": "error", "description": "Invalid Token", "result": {}}, "Invalid Token"),
    "firstock": (
        {"status": "failed", "code": "401", "error": {"message": "INVALID_JKEY"}},
        "INVALID_JKEY",
    ),
    "motilal": ({"status": "ERROR", "message": "Invalid Token"}, "Invalid Token"),
}


class _Answered:
    status = status_code = 200


class _Broker:
    def __init__(self, body):
        self.body = body

    def place_order_api(self, data, auth):
        return _Answered(), self.body, None

    place_smartorder_api = place_order_api


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(reduce_only_service, "_freeze_sizes", lambda order: [order["quantity"]])
    monkeypatch.setattr(place_smart_order_service, "_name_after_partial", lambda *a: None)
    for module in (place_order_service, place_smart_order_service):
        monkeypatch.setattr(module, "get_analyze_mode", lambda: False)
        monkeypatch.setattr(module.bus, "publish", lambda event: None)

    def use(body):
        for module in (place_order_service, place_smart_order_service):
            monkeypatch.setattr(module, "import_broker_module", lambda name, b=body: _Broker(b))

    return use


ORDER = {
    "symbol": "NIFTY30DEC2524500CE",
    "exchange": "NFO",
    "action": "SELL",
    "quantity": "75",
    "position_size": "0",
    "pricetype": "MARKET",
    "product": "NRML",
    "strategy": "s",
    "apikey": "test-key",
}


@pytest.mark.parametrize("name", REFUSALS)
def test_a_refusal_with_http_200_is_not_a_placed_order(live, name):
    body, words = REFUSALS[name]
    live(body)

    for place in (
        place_order_service.place_order_with_auth,
        place_smart_order_service.place_smart_order_with_auth,
    ):
        ok, response, status = place(dict(ORDER), "token", "flattrade", dict(ORDER))

        assert (ok, response["status"]) == (False, "error"), (place.__name__, response)
        assert status >= 400
        assert words in response["message"] or "session has expired" in response["message"]


def test_an_accepted_order_and_an_answer_with_an_order_id_stay_accepted():
    assert not refused_reply({"stat": "Ok", "norenordno": "1"}, "1")
    assert not refused_reply({"s": "error", "id": "1"}, "1")  # an id means the broker took it
    assert not refused_reply({"status": "success", "message": "No action needed."}, None)
    assert not refused_reply({"status": True, "data": {}}, None)
    assert refusal_reason({"stat": "Not_Ok", "emsg": "x"}) == "x"
