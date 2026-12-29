"""With require_analyzer_mode on, the agent's orders carry require_analyze (D582)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.agent.tools.orders import OrdersToolkit


def _sent(require: bool) -> dict:
    toolkit = object.__new__(OrdersToolkit)
    toolkit.strategy, toolkit.api_key = "s", "k"
    guard = SimpleNamespace(limits=lambda: SimpleNamespace(require_analyzer_mode=require))
    with (
        patch.object(OrdersToolkit, "_guard", return_value=guard),
        patch.object(OrdersToolkit, "_open_position_quantity", return_value=5),
        patch("services.place_smart_order_service.place_smart_order") as send,
    ):
        toolkit._square_off("SBIN", "NSE", "MIS")
    return send.call_args.kwargs["order_data"]


def test_square_off_carries_require_analyze_only_when_the_setting_is_on():
    assert _sent(True)["require_analyze"] is True
    assert "require_analyze" not in _sent(False)

from database.order_mode import OrderMode


def _run(tool: str, *args) -> list:
    """Run one destructive tool with paper required, then toggle to live before the service routes."""
    toolkit = object.__new__(OrdersToolkit)
    toolkit.strategy, toolkit.api_key = "s", "k"
    guard = SimpleNamespace(
        limits=lambda: SimpleNamespace(require_analyzer_mode=True),
        check_destructive=lambda *a, **k: SimpleNamespace(allowed=True),
        check_modify=lambda *a, **k: SimpleNamespace(allowed=True),
    )
    plans = []
    with (
        patch.object(OrdersToolkit, "_guard", return_value=guard),
        patch.object(OrdersToolkit, "_analyzer_mode", return_value=True),
        patch.object(
            OrdersToolkit, "_run_mutation", lambda self, tool, args, plan, **kw: plans.append(plan())
        ),
    ):
        getattr(toolkit, tool)(*args)
    return plans[0].dispatch()


@pytest.mark.parametrize(
    "module, tool, args",
    [
        ("modify_order", "modify_order", ("1", "SBIN", "NSE", "BUY", 1, "MIS", "MARKET")),
        ("cancel_order", "cancel_order", ("1",)),
        ("cancel_all_order", "cancel_all_orders", ()),
        ("close_position", "close_all_positions", ()),
    ],
)
def test_destructive_tools_never_reach_the_broker_after_a_toggle_to_live(module, tool, args):
    service = f"services.{module}_service"
    with (
        patch(f"{service}.get_analyze_mode", return_value=False),
        patch("database.settings_db.get_analyze_mode", return_value=False),
        patch("database.auth_db.verify_api_key", return_value="u"),
        patch("services.order_router_service.get_order_mode", return_value=OrderMode.AUTO),
        patch("services.order_router_service.verify_api_key", return_value="u"),
        patch(f"{service}.get_auth_token_broker", return_value=("t", "zerodha")),
        patch(f"{service}.import_broker_module") as broker,
    ):
        success, _, status = _run(tool, *args)

    assert (success, status) == (False, 409)
    broker.assert_not_called()
