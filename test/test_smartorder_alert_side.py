"""A sandbox smart order says which order it sent.

The Positions page closes a position with a smart order whose action/quantity are placeholders
("BUY", 0, position_size 0); the order alert repeated them for a SELL of the whole position.
"""

import pytest

from services import place_smart_order_service as svc
from services import sandbox_service
from services.sandbox_service import _place_smart_order_locked

REQUEST = {
    "strategy": "UI Exit Position", "symbol": "SBIN", "exchange": "NSE", "action": "BUY",
    "product": "CNC", "product_type": "CNC", "pricetype": "MARKET", "quantity": "0",
    "position_size": "0",
}


@pytest.fixture(autouse=True)
def no_resting_orders(monkeypatch):
    monkeypatch.setattr(sandbox_service, "resting_market_orders", lambda *a: [])


class _Positions:
    def get_open_positions(self):
        row = {"symbol": "SBIN", "exchange": "NSE", "product": "CNC", "quantity": 130}
        return True, {"data": [row]}, 200


class _Orders:
    def place_order(self, data):
        return True, {"status": "success", "orderid": "43", "mode": "analyze"}, 200


def _sent():
    return _place_smart_order_locked(_Positions(), _Orders(), dict(REQUEST), "SBIN", "NSE", "CNC", 0, 0)


def test_reply_names_the_order_that_was_sent():
    _, response, _ = _sent()
    assert (response["action"], response["quantity"]) == ("SELL", 130)


def test_order_alert_event_carries_the_sent_side(monkeypatch):
    events = []
    monkeypatch.setattr(svc.bus, "publish", events.append)
    monkeypatch.setattr(svc, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(svc, "validate_smart_order", lambda data: (True, None))
    monkeypatch.setattr(
        "services.sandbox_service.sandbox_place_smart_order", lambda *a: _sent()
    )

    svc.place_smart_order_with_auth(dict(REQUEST), None, None, {**REQUEST, "apikey": "k"})

    assert [(e.action, e.quantity) for e in events] == [("SELL", 130)]
