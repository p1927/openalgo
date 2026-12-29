"""A fractional order size is refused, never cut to a whole number.

``position_size: 0.5`` used to reach ``int()`` as 0 and flatten the holding; Flow sent 1.5 lots as 1.
"""

from unittest.mock import MagicMock

import pytest
from marshmallow import ValidationError

from restx_api.schemas import SmartOrderSchema
from services.flow_executor_service import NodeExecutor, WorkflowContext

SMART = {
    "apikey": "dummy",
    "strategy": "tv",
    "exchange": "NSE",
    "symbol": "SBIN",
    "action": "SELL",
    "quantity": 1,
}
NODE = {"symbol": "SBIN", "exchange": "NSE", "action": "BUY", "quantity": "1", "product": "MIS"}


@pytest.mark.parametrize("size", [0.5, -0.5, 10.9, "0.9"])
def test_smart_order_refuses_a_fractional_target(size):
    with pytest.raises(ValidationError) as error:
        SmartOrderSchema().load({**SMART, "position_size": size})
    assert "position_size" in error.value.messages


@pytest.mark.parametrize("size", ["0", -75.0, 150])
def test_smart_order_keeps_a_whole_target(size):
    loaded = SmartOrderSchema().load({**SMART, "position_size": size})
    assert loaded["position_size"] == int(float(size))


def test_crypto_target_may_be_fractional():
    loaded = SmartOrderSchema().load(
        {**SMART, "exchange": "CRYPTO", "symbol": "BTCUSD", "position_size": 0.5}
    )
    assert loaded["position_size"] == 0.5


def _run(method, node, payload):
    client = MagicMock()
    context = WorkflowContext()
    context.set_variable("webhook", payload)
    result = getattr(NodeExecutor(client, context, []), method)(node)
    return client, result


@pytest.mark.parametrize(
    "method,field",
    [
        ("execute_place_order", "quantity"),
        ("execute_smart_order", "positionSize"),
        ("execute_split_order", "quantity"),
    ],
)
def test_flow_order_refuses_a_fraction_from_the_alert(method, field):
    client, result = _run(method, {**NODE, field: "{{webhook.size}}"}, {"size": "0.9" if field == "positionSize" else "1.5"})
    assert result["status"] == "error"
    assert client.method_calls == []


@pytest.mark.parametrize(
    "orders",
    ["SBIN,NSE,BUY,1.5", [{"symbol": "SBIN", "exchange": "NSE", "action": "BUY", "quantity": 1.5}]],
)
def test_flow_basket_refuses_a_fraction(orders):
    client, result = _run("execute_basket_order", {"orders": orders}, {})
    assert result["status"] == "error"
    assert client.method_calls == []


def test_flow_modify_refuses_a_fraction():
    client = MagicMock()
    client.get_order_status.return_value = {
        "status": "success",
        "data": {
            "symbol": "SBIN",
            "exchange": "NSE",
            "action": "BUY",
            "product": "MIS",
            "pricetype": "LIMIT",
            "price": 500,
            "quantity": 10,
        },
    }
    executor = NodeExecutor(client, WorkflowContext(), [])
    result = executor.execute_modify_order({"orderId": "1", "newQuantity": "7.5"})
    assert result["status"] == "error"
    client.modify_order.assert_not_called()


def test_flow_modify_reprices_a_fractional_crypto_order_at_its_own_size():
    client = MagicMock()
    client.get_order_status.return_value = {
        "status": "success",
        "data": {
            "symbol": "BTCUSD",
            "exchange": "CRYPTO",
            "action": "SELL",
            "product": "NRML",
            "pricetype": "LIMIT",
            "price": 60000,
            "quantity": 1.5,
        },
    }
    client.modify_order.return_value = {"status": "success"}
    executor = NodeExecutor(client, WorkflowContext(), [])
    executor.execute_modify_order({"orderId": "1", "newPrice": "61000"})
    assert client.modify_order.call_args.kwargs["quantity"] == 1.5


def test_flow_whole_size_written_as_a_float_is_sent():
    client, _ = _run("execute_place_order", {**NODE, "quantity": "75.0"}, {})
    assert client.place_order.call_args.kwargs["quantity"] == 75
