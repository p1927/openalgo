"""A Flow node that sends several orders succeeds only when the broker accepted every one."""

import threading
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401
import services.basket_order_service as basket
import services.flow_executor_service as flow
import services.flow_openalgo_client as client_module
import services.flow_workflow_validator as validator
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


def _fake_broker(monkeypatch, refused):
    """A live book whose broker refuses the symbols in ``refused`` and takes the rest."""
    from database.auth_db import init_db as auth_init
    from database.settings_db import init_db, set_analyze_mode

    init_db()
    auth_init()
    set_analyze_mode(False)
    sent = []

    def place_order_api(order, auth):
        sent.append((order["action"], order["symbol"]))
        if order["symbol"] in refused:
            return SimpleNamespace(status=400), {"status": "error", "message": "RMS"}, None
        return SimpleNamespace(status=200), {"status": "success"}, "O1"

    fake = SimpleNamespace(place_order_api=place_order_api)
    for module in (basket, place):
        monkeypatch.setattr(module, "import_broker_module", lambda name: fake)
        monkeypatch.setattr(module, "get_auth_token_broker", lambda key: ("t", "zerodha"))
        monkeypatch.setattr(module.bus, "publish", lambda event: None)
    monkeypatch.setattr(router, "hold_for_approval", lambda *a, **k: None)
    monkeypatch.setattr(place, "validate_order_data", lambda data: (True, data, None))
    return sent


@pytest.mark.parametrize("refused, spent", [((PE,), True), ((CE, PE), False)])
def test_a_failed_run_spends_its_alert_only_if_it_sent_an_order(monkeypatch, refused, spent):
    """Trade D781: a resend of an opted-in alert must not repeat an accepted leg."""
    _fake_broker(monkeypatch, refused)
    leg = {"exchange": "NFO", "quantity": 65, "product": "NRML", "action": "BUY"}
    workflow = SimpleNamespace(
        name="wf",
        edges=[{"source": "s", "target": "a"}],
        nodes=[
            {"id": "s", "type": "webhookTrigger", "data": {}},
            {"id": "a", "type": "basketOrder",
             "data": {"orders": [{**leg, "symbol": CE}, {**leg, "symbol": PE}]}},
        ],
    )
    monkeypatch.setattr(flow, "get_workflow", lambda _id: workflow)
    monkeypatch.setattr(flow, "create_execution", lambda *a, **k: SimpleNamespace(id=1))
    monkeypatch.setattr(flow, "update_execution_status", lambda *a, **k: None)
    monkeypatch.setattr(validator, "validate_workflow", lambda *a, **k: [])
    lock, done = threading.Lock(), []

    result = flow.execute_workflow(9001, api_key="k")
    lock.acquire()
    flow._run_waiting_workflow(lock, threading.Semaphore(0), 9001, None, "k", done.append)

    assert result["status"] == "error"
    assert flow.alert_is_spent(result) is spent  # the webhook's own answer
    assert done == [spent]  # and a run that waited on the pool


@pytest.mark.parametrize(
    "answer, spent",
    [
        ({"status": "success", "orderid": "1"}, True),
        ({"status": "error", "code": 400}, False),
        ({"status": "error", "code": 409}, False),
        ({"status": "error", "code": 502}, True),
        ({"status": "error", "results": [{"status": "error", "outcome_unknown": True}]}, True),
        ({"status": "error", "results": [{"split_results": [_ok("1")]}]}, True),
        ({"status": "error", "results": [{"status": "error"}]}, False),
    ],
)
def test_what_counts_as_an_order_sent(answer, spent):
    assert client_module._may_be_sent(answer) is spent
