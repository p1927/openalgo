"""Fork (Trade): an every-time price alert sends an order for a new event only."""

import pytest

from services.flow_price_monitor_service import FlowPriceMonitor, PriceAlert


def runs(condition, prices, trigger="every_time", **levels):
    """The ticks, by index, on which a freshly registered alert's condition is met."""
    alert = PriceAlert(
        workflow_id=1,
        symbol="SBIN",
        exchange="NSE",
        condition=condition,
        target_price=levels.pop("target", 100.0),
        trigger=trigger,
        api_key="k",
        **levels,
    )
    met = []
    for i, price in enumerate(prices):
        if FlowPriceMonitor._evaluate_condition(FlowPriceMonitor(), alert, price):
            met.append(i)
        alert.last_price = price
    return met


@pytest.mark.parametrize(
    "condition,beyond,back", [("crossing_up", 107, 99), ("crossing_down", 93, 101)]
)
def test_first_tick_after_a_restart_is_not_a_crossing(condition, beyond, back):
    assert runs(condition, [beyond, beyond, back, beyond]) == [3]


def test_a_one_shot_alert_still_fires_on_its_first_tick_beyond_the_level():
    assert runs("crossing_up", [107], trigger="once") == [0]


CHANNEL = {"price_lower": 90.0, "price_upper": 110.0}


@pytest.mark.parametrize(
    "condition,prices,levels,met",
    [
        ("crossing", [99, 100, 100, 100, 101, 100], {}, [1, 5]),
        ("entering_channel", [80, 95, 96, 120, 100], CHANNEL, [1, 4]),
        ("exiting_channel", [100, 120, 121, 100, 80], CHANNEL, [1, 4]),
        ("entering_channel", [95, 96], CHANNEL, []),
        ("exiting_channel", [120, 121], CHANNEL, []),
        ("inside_channel", [95, 96], CHANNEL, [0, 1]),
        ("outside_channel", [120, 121], CHANNEL, [0, 1]),
    ],
)
def test_every_time_alerts_fire_on_the_change(condition, prices, levels, met):
    assert runs(condition, prices, **levels) == met


def test_a_one_shot_entering_alert_fires_when_already_inside():
    assert runs("entering_channel", [95], trigger="once", **CHANNEL) == [0]


@pytest.mark.parametrize(
    "condition,prices,levels",
    [
        ("exiting_channel", [100, 120, 121, 122], CHANNEL),
        ("crossing_down", [101, 93, 92, 91], {}),
    ],
)
def test_a_change_met_while_the_workflow_was_busy_is_sent_on_the_next_poll(
    monkeypatch, condition, prices, levels
):
    """The first run answers 'already running', so nothing was sent: the exit is not lost."""
    from types import SimpleNamespace

    from services import flow_price_monitor_service as service

    quotes, runs_started = iter(prices), []

    class _Now:
        def submit(self, fn):
            fn()

    def execute_workflow(workflow_id, webhook_data=None, api_key=None):
        runs_started.append(webhook_data["trigger_price"])
        return {"already_running": True} if len(runs_started) == 1 else {"status": "success"}

    client = SimpleNamespace(
        get_quotes=lambda **kw: {"status": "success", "data": {"ltp": next(quotes)}}
    )
    monkeypatch.setattr(service, "get_flow_client", lambda api_key: client)
    monkeypatch.setattr(service, "_WORKFLOW_POOL", _Now())
    monkeypatch.setattr("services.flow_executor_service.execute_workflow", execute_workflow)
    monitor = FlowPriceMonitor()
    monkeypatch.setattr(monitor, "_workflow_is_active", lambda workflow_id: True)
    alert = PriceAlert(
        workflow_id=991,
        symbol="SBIN",
        exchange="NSE",
        condition=condition,
        target_price=100.0,
        trigger="every_time",
        api_key="k",
        **levels,
    )
    monitor._alerts[991] = alert
    try:
        for _ in prices:
            monitor._check_alert(alert)
    finally:
        monitor._alerts.pop(991, None)
    assert runs_started == prices[1:3]
