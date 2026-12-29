"""With require_analyzer_mode on, the agent's orders carry require_analyze (D582)."""

from types import SimpleNamespace
from unittest.mock import patch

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
