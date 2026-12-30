"""A Flow Close Positions symbol that resolves to nothing sends no close (never a close-all)."""

from unittest.mock import MagicMock

import pytest

from services.flow_executor_service import NodeExecutor, WorkflowContext


@pytest.mark.parametrize("symbol", ["{{webhook.symbol}}", "{{blank}}"])
def test_unresolved_symbol_closes_nothing(symbol):
    context = WorkflowContext()
    context.set_variable("blank", "  ")
    client = MagicMock()
    executor = NodeExecutor(client, context, [])

    result = executor.execute_close_positions({"symbol": symbol, "exchange": "NSE", "product": "MIS"})

    assert result["status"] == "error"
    client.close_all_positions.assert_not_called()
    client.close_position.assert_not_called()
