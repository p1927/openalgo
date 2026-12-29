"""Paper refuses a single order above the exchange freeze quantity, as a broker would (Trade D666)."""

import pytest

from services import sandbox_service


@pytest.mark.parametrize("quantity,freeze,refused", [(2600, 1800, True), (1800, 1800, False), (2600, 0, False)])
def test_an_order_above_the_freeze_quantity_is_refused(monkeypatch, quantity, freeze, refused):
    sent = []

    class Manager:
        def __init__(self, user_id):
            pass

        def place_order(self, order, prefetched_quote=None):
            sent.append(order)
            return True, {"status": "success"}, 200

    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda key: "u")
    monkeypatch.setattr(sandbox_service, "OrderManager", Manager)
    monkeypatch.setattr(sandbox_service, "get_freeze_qty_for_option", lambda symbol, exchange: freeze)

    success, response, status = sandbox_service.sandbox_place_order(
        {"symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "action": "BUY", "quantity": quantity}, "key", {}
    )

    assert (success, status) == ((False, 400) if refused else (True, 200))
    assert len(sent) == (0 if refused else 1)
    assert refused == ("freeze" in response.get("message", ""))
