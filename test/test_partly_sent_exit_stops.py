"""A partly sent exit names what still rests (D696), and no slice's order id is dropped (D676)."""

from types import SimpleNamespace

import pytest
from flask import Flask

import restx_api  # noqa: F401  (services and restx_api import each other: this side first)
import services.basket_order_service as basket
import services.place_smart_order_service as smart
import services.reduce_only_service as reduce_only
import utils.freeze_slices as slices
import utils.session as session_utils
from blueprints import orders

PARTLY = "Exit only partly sent: orders for 1800 of 4000 were accepted (id1)."
# A GTT, not a resting order: one of those counts as an exit on its way and stops the slicing itself.
GTT = {
    "trigger_id": "gtt9", "symbol": "NIFTYX", "exchange": "NFO", "status": "ACTIVE",
    "legs": [{"action": "SELL", "quantity": 4000, "product": "MIS"}],
}


class Broker:
    """Takes one slice, refuses the next."""

    def __init__(self):
        self.sent = []

    def place_order_api(self, order, auth):
        self.sent.append(order)
        if len(self.sent) > 1:
            return SimpleNamespace(status=400), {"status": "error", "message": "margin"}, None
        return SimpleNamespace(status=200), {"status": "success"}, "id1"


def _partly(data, auth):
    report = {"status": "error", "message": PARTLY, "closed_quantity": 1800, "orderids": ["id1"]}
    return SimpleNamespace(status=502), report, None


@pytest.fixture(autouse=True)
def books(monkeypatch):
    reduce_only.reset_recent()
    monkeypatch.setattr(slices, "get_freeze_qty_for_option", lambda s, e: 1800)
    monkeypatch.setattr(slices, "_lot_size", lambda s, e: 75)
    monkeypatch.setattr(reduce_only, "get_analyze_mode", lambda: False)
    monkeypatch.setattr("database.auth_db.get_username_by_apikey", lambda key: "u")
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    monkeypatch.setattr(
        reduce_only, "_positions",
        lambda *a: [{"symbol": "NIFTYX", "exchange": "NFO", "product": "MIS", "quantity": 4000}],
    )
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": [GTT]}, 200),
    )
    yield
    reduce_only.reset_recent()


ORDER = {
    "apikey": "k", "strategy": "s", "symbol": "NIFTYX", "exchange": "NFO", "product": "MIS",
    "action": "SELL", "quantity": "4000", "pricetype": "MARKET",
}


def _named(message):
    assert PARTLY[:30] in message and "GTT gtt9" in message
    # part of the position is still open: it must not be told to just cancel its stop
    assert "cancel it if" not in message and "what is left" in message


def test_a_partly_sent_place_order_names_the_stop():
    _, response, orderid = reduce_only.send_freeze_safe(Broker(), dict(ORDER), "auth", "zerodha", "k")

    assert orderid is None
    _named(response["message"])


def test_a_partly_sent_exit_inside_a_reduce_only_send_names_the_stop(monkeypatch):
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)
    monkeypatch.setattr(basket, "import_broker_module", lambda name: Broker())
    data = {"apikey": "k", "strategy": "s", "orders": [dict(ORDER)]}

    _, result = reduce_only.send_reduce_only(
        data["orders"], "u", "k", "auth", "zerodha",
        lambda analyze: basket.process_basket_order_with_auth(data, "auth", "zerodha", data),
    )

    _named(result[1]["results"][0]["message"])


def test_a_partly_sent_smart_exit_names_the_stop(monkeypatch):
    monkeypatch.setattr(smart, "import_broker_module",
                        lambda name: SimpleNamespace(place_smartorder_api=_partly))
    monkeypatch.setattr(smart, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(smart.bus, "publish", lambda event: None)
    order = {**ORDER, "quantity": "0", "position_size": "0"}

    ok, response, status = smart.place_smart_order_with_auth(order, "t", "zerodha", dict(order))

    assert (ok, status, response["closed_quantity"]) == (False, 502, 1800)
    _named(response["message"])


def test_a_partly_sent_ui_exit_names_the_stop(monkeypatch):
    monkeypatch.setattr(orders.bus if hasattr(orders, "bus") else smart.bus, "publish", lambda e: None)
    monkeypatch.setattr(session_utils, "is_session_valid", lambda: True)
    monkeypatch.setattr(orders, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(orders, "get_auth_token", lambda user: "auth")
    monkeypatch.setattr(orders, "get_api_key_for_tradingview", lambda user: "k")
    monkeypatch.setattr(orders, "dynamic_import", lambda *a: {"place_smartorder_api": _partly})
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(orders.orders_bp)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user"] = "u"
        sess["broker"] = "dhan"

    response = client.post("/close_position", json={"symbol": "NIFTYX", "exchange": "NFO", "product": "MIS"})

    _named(response.get_json()["message"])


def test_an_approved_sliced_order_records_every_slice_id(monkeypatch):
    import services.pending_order_execution_service as execution

    order_data = {"strategy": "s", "orders": [dict(ORDER)]}
    updates = _configure(monkeypatch, execution, order_data)
    monkeypatch.setitem(
        __import__("sys").modules,
        "services.basket_order_service",
        SimpleNamespace(place_basket_order=lambda **kw: (True, {"status": "success", "results": [
            {"status": "success", "orderid": "id1", "orderids": ["id1", "id2"]},
            {"status": "error", "outcome_unknown": True, "orderids": ["id3"]},
        ]}, 200)),
    )

    execution.execute_approved_order(42)

    assert updates == [(42, "id1,id2,id3", "rejected")]


def _configure(monkeypatch, execution, order_data):
    from test.test_pending_order_execution_service import _configure_execution

    return _configure_execution(monkeypatch, "basketorder", order_data, "zerodha")


def test_a_sliced_paper_basket_leg_keeps_every_order_id(monkeypatch):
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(basket, "has_own_paper_venue", lambda broker: False, raising=False)
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)
    monkeypatch.setattr(
        "services.sandbox_service.sandbox_place_order",
        lambda *a, **k: (True, {"status": "success", "orderid": "p1", "orderids": ["p1", "p2"]}, 200),
    )
    data = {"apikey": "k", "strategy": "s", "orders": [dict(ORDER)]}

    _, response, _ = basket.process_basket_order_with_auth(data, "auth", "zerodha", data)

    assert response["results"][0]["orderids"] == ["p1", "p2"]


def _reduce_only_basket(monkeypatch, broker):
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)
    monkeypatch.setattr(basket, "import_broker_module", lambda name: broker)
    data = {"apikey": "k", "strategy": "s", "orders": [{**ORDER, "quantity": "4000"}]}
    monkeypatch.setattr(slices, "get_freeze_qty_for_option", lambda s, e: 0)  # one order
    _, result = reduce_only.send_reduce_only(
        data["orders"], "u", "k", "auth", "zerodha",
        lambda analyze: basket.process_basket_order_with_auth(data, "auth", "zerodha", data),
    )
    return result[1]


def test_a_refused_exit_leg_is_not_told_to_cancel_its_stop(monkeypatch):
    refused = SimpleNamespace(place_order_api=lambda o, a: (
        SimpleNamespace(status=400), {"status": "error", "message": "margin"}, None))

    assert "warning" not in _reduce_only_basket(monkeypatch, refused)


def test_an_unanswered_exit_leg_is_not_told_to_cancel_its_stop(monkeypatch):
    def lost(order, auth):
        raise TimeoutError("lost")

    response = _reduce_only_basket(monkeypatch, SimpleNamespace(place_order_api=lost))

    assert "GTT gtt9" in response["warning"] and "cancel it if" not in response["warning"]


def test_a_partly_placed_resting_order_names_nothing():
    """Its slices are resting orders, not a position already closed."""
    _, response, _ = reduce_only.send_freeze_safe(
        Broker(), {**ORDER, "quantity": "4000", "pricetype": "SL-M"}, "auth", "zerodha", "k")

    assert response["closed_quantity"] == 1800 and "gtt9" not in response["message"]
