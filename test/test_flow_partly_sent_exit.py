"""A smart-order exit that was partly sent counts as sent, whatever status code it carries."""

import pytest

import services.flow_openalgo_client as client_module
import services.place_smart_order_service as smart


@pytest.mark.parametrize("code", [400, 502])
def test_partly_sent_exit_marks_the_run_as_having_sent(monkeypatch, code):
    report = {"status": "error", "message": "Exit only partly placed: 1800 of 3600.",
              "closed_quantity": 1800, "orderids": ["O1"]}
    monkeypatch.setattr(smart, "place_smart_order", lambda *a, **k: (False, report, code))
    monkeypatch.setattr(client_module, "read_analyze_mode", lambda: True)
    monkeypatch.setattr(client_module, "mode_change_refusal", lambda mode: None)
    client = client_module.FlowOpenAlgoClient("k")

    result = client.place_smart_order(
        symbol="S", exchange="NFO", action="SELL", quantity=3600, position_size=0,
    )

    assert result["status"] == "error"
    assert client.sent_orders
