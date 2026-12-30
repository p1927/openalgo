"""A price alert is judged on a print, never on a quote marked stale (Trade D671)."""

from services import flow_price_monitor_service as monitor_mod


class _Client:
    def __init__(self, quote):
        self.quote = quote

    def get_quotes(self, symbol, exchange):
        return {"status": "success", "data": self.quote}


def test_a_stale_quote_fires_no_price_alert(monkeypatch):
    monitor = monitor_mod.FlowPriceMonitor()
    fired = []
    monkeypatch.setattr(monitor, "_trigger_workflow", lambda alert, price: fired.append(price))
    alert = monitor_mod.PriceAlert(
        workflow_id=1,
        symbol="SBIN",
        exchange="NSE",
        condition="greater_than",
        target_price=100.0,
        api_key="k",
    )

    monkeypatch.setattr(
        monitor_mod, "get_flow_client", lambda key, *_: _Client({"ltp": 120.0, "stale": True})
    )
    monitor._check_alert(alert)
    assert fired == [] and alert.last_price is None

    monkeypatch.setattr(monitor_mod, "get_flow_client", lambda key, *_: _Client({"ltp": 120.0}))
    monitor._check_alert(alert)
    assert fired == [120.0]
