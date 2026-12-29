"""Paper refuses a single order above the exchange freeze quantity, as a broker would (Trade D667)."""

import pytest

from services import sandbox_service
from utils import freeze_slices


@pytest.fixture(autouse=True)
def no_resting_orders(monkeypatch):
    monkeypatch.setattr(sandbox_service, "resting_market_orders", lambda *a: [])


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


def _smart(monkeypatch, held, target, fail_after=None):
    sent = []

    class Manager:
        def __init__(self, user_id):
            pass

        def place_order(self, order, prefetched_quote=None):
            if len(sent) == fail_after:
                return False, {"status": "error", "message": "no quote"}, 400
            sent.append((order["action"], order["quantity"]))
            return True, {"status": "success", "orderid": f"o{len(sent)}"}, 200

        def get_open_positions(self):
            return True, {"data": [{"symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "product": "NRML",
                                    "quantity": held}]}, 200

    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda key: "u")
    monkeypatch.setattr(sandbox_service, "OrderManager", Manager)
    monkeypatch.setattr(sandbox_service, "PositionManager", Manager)
    monkeypatch.setattr(sandbox_service, "get_freeze_qty_for_option", lambda symbol, exchange: 1800)
    monkeypatch.setattr(freeze_slices, "get_freeze_qty_for_option", lambda symbol, exchange: 1800)
    monkeypatch.setattr(freeze_slices, "_lot_size", lambda symbol, exchange: 65)
    result = sandbox_service.sandbox_place_smart_order(
        {"symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "action": "BUY", "quantity": 0,
         "position_size": target, "product": "NRML"}, "key", {})
    return result, sent


@pytest.mark.parametrize("held,target,action", [(3900, 0, "SELL"), (-3900, 0, "BUY"), (3900, 65, "SELL")])
def test_a_smart_exit_above_the_freeze_goes_in_whole_lot_slices(monkeypatch, held, target, action):
    (success, response, status), sent = _smart(monkeypatch, held, target)

    assert success and status == 200, response
    assert {a for a, _ in sent} == {action} and sum(q for _, q in sent) == response["quantity"] == abs(held - target)
    assert all(q <= 1800 and q % 65 == 0 for _, q in sent)
    assert response["orderids"] == [f"o{i + 1}" for i in range(len(sent))]


@pytest.mark.parametrize("held,target", [(65, 2600), (1950, -1950)])
def test_an_entry_or_reversal_above_the_freeze_is_still_refused(monkeypatch, held, target):
    (success, response, status), sent = _smart(monkeypatch, held, target)

    assert (success, status, sent) == (False, 400, []) and "freeze" in response["message"]


def test_a_failed_exit_slice_says_how_much_was_closed(monkeypatch):
    (success, response, _), sent = _smart(monkeypatch, 3900, 0, fail_after=1)

    assert not success and response["closed_quantity"] == sent[0][1] == 1755
