"""A live cancel-all that leaves an order resting answers error, not success."""

from types import SimpleNamespace

import pytest

import services.cancel_all_order_service as service


@pytest.mark.parametrize("failed,ok,code", [(["2"], False, 500), ([], True, 200)])
def test_cancel_all_status_follows_what_stayed_resting(monkeypatch, failed, ok, code):
    plugin = SimpleNamespace(cancel_all_orders_api=lambda data, token: (["1"], failed))
    monkeypatch.setattr(service, "import_broker_module", lambda _name: plugin)
    monkeypatch.setattr(service, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(service.bus, "publish", lambda _event: None)

    success, response, status_code = service.cancel_all_orders_with_auth({}, "t", "zerodha", {"apikey": "k"})

    assert (success, status_code) == (ok, code)
    assert response["status"] == ("success" if ok else "error")
    assert response["failed_cancellations"] == failed
