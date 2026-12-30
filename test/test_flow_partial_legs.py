"""A Flow node that sends several orders succeeds only when the broker accepted every one."""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401
import services.basket_order_service as basket
import services.flow_executor_service as flow
import services.order_router_service as router
import services.place_order_service as place
from services.flow_openalgo_client import FlowOpenAlgoClient

CE, PE = "NIFTY30DEC3024500CE", "NIFTY30DEC3024000PE"


def test_refused_basket_buy_stops_the_branch_before_the_next_order(monkeypatch):
    from database.auth_db import init_db as auth_init
    from database.settings_db import init_db, set_analyze_mode

    init_db()
    auth_init()
    set_analyze_mode(False)
    sent = []

    def place_order_api(order, auth):
        sent.append((order["action"], order["symbol"]))
        if order["action"] == "BUY":
            return SimpleNamespace(status=400), {"status": "error", "message": "RMS: margin"}, None
        return SimpleNamespace(status=200), {"status": "success"}, "O2"

    fake = SimpleNamespace(place_order_api=place_order_api)
    for module in (basket, place):
        monkeypatch.setattr(module, "import_broker_module", lambda name: fake)
        monkeypatch.setattr(module, "get_auth_token_broker", lambda key: ("t", "zerodha"))
        monkeypatch.setattr(module.bus, "publish", lambda event: None)
    monkeypatch.setattr(router, "hold_for_approval", lambda *a, **k: None)
    monkeypatch.setattr(place, "validate_order_data", lambda data: (True, data, None))

    leg = {"exchange": "NFO", "quantity": 65, "product": "NRML"}
    nodes = [
        {"id": "a", "type": "basketOrder", "data": {"orders": [
            {**leg, "symbol": CE, "action": "BUY"}, {**leg, "symbol": PE, "action": "SELL"}]}},
        {"id": "z", "type": "placeOrder",
         "data": {**leg, "symbol": PE, "action": "SELL", "priceType": "MARKET"}},
    ]
    context = flow.WorkflowContext()
    executor = flow.NodeExecutor(FlowOpenAlgoClient("k"), context, [])
    flow.execute_node_chain(
        "a", nodes, {"a": [{"source": "a", "target": "z"}]}, {}, executor, context, {}
    )

    assert sent == [("BUY", CE)]
    message = executor.errors[0]["message"]
    assert f"{CE} not placed (RMS: margin)" in message
    assert f"{PE} x65 not sent" in message


def _ok(orderid, **extra):
    return {"status": "success", "orderid": orderid, **extra}


@pytest.mark.parametrize(
    "results, status",
    [
        ([_ok("1"), _ok("2")], "success"),
        ([_ok("1"), {"status": "error", "message": "no", "outcome_unknown": True}], "error"),
        ([{"status": "success", "leg": 1, "split_results": [_ok("1"), _ok("2")]}], "success"),
        ([{"status": "success", "leg": 1,
           "split_results": [_ok("1"), {"status": "error", "message": "RMS"}]}], "error"),
    ],
)
def test_every_order_and_slice_must_be_accepted(results, status):
    answer = FlowOpenAlgoClient("k")._handle_legs_response(
        True, {"status": "success", "results": results}, 200
    )
    assert answer["status"] == status
    assert answer["results"] == results
