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


def _close(monkeypatch, held, fail_after=None):
    """A paper position close (Close All, row close, square-off) through the real close_position."""
    from types import SimpleNamespace

    from sandbox import order_manager, position_manager, replay_pass

    sent = []

    class Manager:
        def __init__(self, user_id):
            pass

        def place_order(self, order, prefetched_quote=None):
            if len(sent) == fail_after:
                return False, {"status": "error", "message": "no quote"}, 400
            sent.append((order["action"], order["quantity"]))
            return True, {"status": "success", "orderid": f"o{len(sent)}"}, 200

    class Query:
        def __getattr__(self, _name):
            return lambda *a, **k: self

        def first(self):
            return SimpleNamespace(quantity=held)

    monkeypatch.setattr(replay_pass, "end_previous_pass", lambda: None)
    monkeypatch.setattr(position_manager, "SandboxPositions", SimpleNamespace(query=Query()))
    monkeypatch.setattr(position_manager, "resting_market_orders", lambda *a: [])
    monkeypatch.setattr(order_manager, "OrderManager", Manager)
    monkeypatch.setattr(freeze_slices, "get_freeze_qty_for_option", lambda symbol, exchange: 1800)
    monkeypatch.setattr(freeze_slices, "_lot_size", lambda symbol, exchange: 65)
    manager = position_manager.PositionManager.__new__(position_manager.PositionManager)
    manager.user_id = "u"
    return manager.close_position("NIFTY30DEC2624000CE", "NFO", "NRML"), sent


@pytest.mark.parametrize("held,action", [(3900, "SELL"), (-3900, "BUY"), (65, "SELL")])
def test_a_position_close_above_the_freeze_goes_in_whole_lot_slices(monkeypatch, held, action):
    (success, response, status), sent = _close(monkeypatch, held)

    assert success and status == 200, response
    assert {a for a, _ in sent} == {action} and sum(q for _, q in sent) == abs(held)
    assert all(q <= 1800 for _, q in sent)
    assert response["orderid"] == f"o{len(sent)}"
    assert response.get("orderids", ["o1"]) == [f"o{i + 1}" for i in range(len(sent))]


def test_a_position_close_stopped_part_way_says_how_much_went(monkeypatch):
    (success, response, _), sent = _close(monkeypatch, 3900, fail_after=1)

    assert not success and response["closed_quantity"] == 1755
    assert "Exit only partly placed: 1755 of 3900" in response["message"]


def test_a_contract_with_no_lot_data_is_still_closed(monkeypatch):
    from sandbox import position_manager

    def unreadable(*_args):
        raise RuntimeError("no symbol table")

    monkeypatch.setattr(position_manager, "exit_slices", unreadable)
    (success, _, _), sent = _close(monkeypatch, 3900)

    assert success and sent == [("SELL", 3900)]


@pytest.mark.parametrize("stuck", [(), ("B",)])
def test_a_paper_close_all_that_leaves_a_position_open_is_not_a_success(monkeypatch, stuck):
    class Manager:
        def __init__(self, user_id):
            pass

        def get_open_positions(self):
            return True, {"data": [{"symbol": s, "exchange": "NFO", "product": "NRML", "quantity": 65} for s in "AB"]}, 200

        def close_position(self, symbol, exchange, product):
            if symbol in stuck:
                return False, {"status": "error", "message": "no quote"}, 400
            return True, {"status": "success"}, 200

        def short_covered_by(self, *_position):
            return False

    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda key: "u")
    monkeypatch.setattr(sandbox_service, "PositionManager", Manager)

    success, response, status = sandbox_service.sandbox_close_position({}, "key", {})

    assert (success, response["status"], status) == ((False, "error", 500) if stuck else (True, "success", 200))
    assert response["failed_closures"] == len(stuck)
    assert not stuck or "B: no quote" in response["message"]
