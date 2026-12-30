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
