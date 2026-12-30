"""A Live strategy run reads its orders at the broker while the analyzer toggle is on.

The read carries the run's token and broker and no API key. It was routed to the sandbox, which
refused it with "API key required for sandbox mode", so the run's fills were not reconciled.
"""

import database.settings_db as settings_db

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api  # noqa: F401
from services import orderbook_service
from services.strategy_module import order_dispatch


def test_a_live_runs_status_read_reaches_its_broker_with_the_analyzer_on(monkeypatch):
    read = []

    def orderbook(auth_token, broker, original_data=None):
        read.append((auth_token, broker, original_data))
        orders = [{"orderid": "B1", "order_status": "open"}]
        return True, {"status": "success", "data": {"orders": orders}}, 200

    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: True)
    monkeypatch.setattr("services.orderstatus_service.get_analyze_mode", lambda: True)
    monkeypatch.setattr(orderbook_service, "get_orderbook_with_auth", orderbook)
    monkeypatch.setattr(order_dispatch, "resolve_bound_auth", lambda *_a: ("tok", "zerodha", None))

    result = order_dispatch.fetch_order_status(mode="live", api_key="key", broker_order_id="B1")

    assert result.ok, result.error
    assert result.order["order_status"] == "open"
    assert read == [("tok", "zerodha", None)]
