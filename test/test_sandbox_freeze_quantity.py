"""Paper refuses a single order above the exchange freeze quantity, as a broker would (Trade D667)."""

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


def test_smart_gtt_and_modified_orders_are_held_to_the_freeze_too(monkeypatch):
    class Manager:
        def __init__(self, user_id):
            pass

        def place_order(self, order, prefetched_quote=None):
            raise AssertionError("an order above the freeze quantity reached the book")

        place_gtt = modify_gtt = modify_order = place_order

        def get_open_positions(self):
            return True, {"data": []}, 200

    from sandbox import gtt_manager

    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda key: "u")
    monkeypatch.setattr(sandbox_service, "OrderManager", Manager)
    monkeypatch.setattr(sandbox_service, "PositionManager", Manager)
    monkeypatch.setattr(gtt_manager, "GTTManager", Manager)
    monkeypatch.setattr(sandbox_service, "get_freeze_qty_for_option", lambda symbol, exchange: 1800)
    order = {"symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "action": "BUY", "quantity": 2600,
             "position_size": 2600, "product": "NRML"}

    for success, response, status in (
        sandbox_service.sandbox_place_smart_order(order, "key", {}),
        sandbox_service.sandbox_place_gtt_order(order, "key", 100),
        sandbox_service.sandbox_modify_gtt_order("t1", order, "key"),
        sandbox_service.sandbox_modify_order({**order, "orderid": "1"}, "key", {}),
    ):
        assert (success, status) == (False, 400), response
        assert "freeze" in response["message"]
