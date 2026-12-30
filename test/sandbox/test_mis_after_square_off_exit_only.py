"""After the MIS square-off time only an exit is taken: no more than is held, so it cannot flip."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from broker.stock_simulator.api import expiry_reference
from sandbox import order_manager as om
from sandbox import squareoff_manager


@pytest.mark.parametrize("quantity,blocked", [(75, False), (150, True)])
def test_an_order_bigger_than_the_position_is_not_an_exit(monkeypatch, quantity, blocked):
    for name in ("end_previous_pass", "expired_contract_refusal", "held_contract_refusal"):
        monkeypatch.setattr(om, name, lambda *a: None)
    monkeypatch.setattr(om.price_bands, "refusal", lambda *a: None)
    monkeypatch.setattr(om, "get_symbol_info", lambda *a: SimpleNamespace(lotsize=75))
    monkeypatch.setattr(expiry_reference, "expiry_reference_now", lambda *a: datetime(2026, 3, 2, 15, 20))
    monkeypatch.setattr(
        squareoff_manager, "SquareOffManager",
        lambda: SimpleNamespace(cutoff=lambda exchange, day: datetime(2026, 3, 2, 15, 15).time()),
    )
    held = SimpleNamespace(quantity=75)
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(first=lambda: held))
    monkeypatch.setattr(
        om, "SandboxPositions",
        SimpleNamespace(query=SimpleNamespace(filter_by=lambda **k: query), quantity=0),
    )
    manager = om.OrderManager.__new__(om.OrderManager)
    manager.user_id = "u"

    _, response, _ = manager.place_order(
        {"symbol": "X", "exchange": "NFO", "action": "SELL", "quantity": quantity,
         "price_type": "MARKET", "product": "MIS"}
    )

    assert ("square-off time" in response.get("message", "")) is blocked
