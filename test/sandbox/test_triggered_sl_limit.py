"""A triggered SL (stop-limit) order is a resting limit order: the trigger is not checked again."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from sandbox import execution_engine as ee


@pytest.mark.parametrize(
    "action, trigger, limit, ltp, fill",
    [
        ("BUY", 100, 105, 95, 105),   # gapped through the limit, then fell below the trigger
        ("BUY", 100, 105, 108, None),  # still above the limit
        ("SELL", 100, 95, 104, 95),
        ("SELL", 100, 95, 90, None),
    ],
)
def test_open_sl_order_fills_on_its_limit_alone(monkeypatch, action, trigger, limit, ltp, fill):
    monkeypatch.setattr(ee.SandboxTrades, "query", SimpleNamespace(filter_by=lambda **k: SimpleNamespace(first=lambda: None)))
    engine = ee.ExecutionEngine()
    filled = []
    monkeypatch.setattr(engine, "_execute_order", lambda order, price: filled.append(price))
    order = SimpleNamespace(
        orderid="1", symbol="X", order_status="open", price_type="SL", action=action,
        price=Decimal(limit), trigger_price=Decimal(trigger),
    )
    engine._process_order(order, {"ltp": ltp})
    assert filled == ([] if fill is None else [Decimal(fill)])
