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
