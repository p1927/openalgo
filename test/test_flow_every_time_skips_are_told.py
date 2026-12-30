"""Fork (Trade): an every-time Flow trigger that does not act says so. Neither path sends anything."""

from types import SimpleNamespace

import pytest

from services import flow_order_update_monitor_service as orders
from services import flow_price_monitor_service as prices


@pytest.fixture()
def told(monkeypatch):
    events = []
    monkeypatch.setattr(orders.bus, "publish", events.append)
    monkeypatch.setattr("database.auth_db.verify_api_key", lambda _key: "trader")
    return events


def test_the_fill_that_stops_an_order_trigger_is_named(monkeypatch, told):
    monitor = orders.get_flow_order_update_monitor()
    monkeypatch.setattr(monitor, "_retire_one_shot", lambda watch: None)
    monkeypatch.setattr(monitor, "_fire", lambda watch, event: pytest.fail("ran past the cap"))
    watch = orders.OrderUpdateWatch(
        workflow_id=9001, api_key="k", symbol="SBIN", trigger="every_time", user_id="trader"
    )
    watch.run_starts = [orders.time.monotonic()] * orders._MAX_RUNS
    monkeypatch.setattr(monitor, "_watches", {9001: watch})
    monitor._on_order_update(
        SimpleNamespace(
            orderid="O-77",
            symbol="SBIN",
            exchange="NSE",
            order_status="complete",
            request_data={"user_id": "trader"},
        )
    )
    (event,) = told
    assert "O-77" in event.text and "SBIN" in event.text and "no stop" in event.text


def _first_ticks(monkeypatch, condition, quotes, restored=True, trigger="every_time"):
    monitor = prices.get_flow_price_monitor()
    quotes = iter(quotes)
    client = SimpleNamespace(
        get_quotes=lambda **_: {"status": "success", "data": {"ltp": next(quotes)}}
    )
    monkeypatch.setattr(prices, "get_flow_client", lambda _key: client)
    monkeypatch.setattr(monitor, "_trigger_workflow", lambda *a: pytest.fail("an order run"))
    alert = prices.PriceAlert(
        workflow_id=9002,
        symbol="SBIN",
        exchange="NSE",
        condition=condition,
        target_price=100.0,
        price_lower=90.0,
        price_upper=110.0,
        trigger=trigger,
        api_key="k",
        restored=restored,
    )
    for _ in range(2):
        monitor._check_alert(alert)


@pytest.mark.parametrize(
    "condition,price",
    [
        ("crossing_up", 107),
        ("crossing_down", 93),
        ("exiting_channel", 80),
        ("entering_channel", 95),
    ],
)
def test_a_level_already_passed_at_restart_is_said_once(monkeypatch, told, condition, price):
    _first_ticks(monkeypatch, condition, [price, price])
    (event,) = told
    assert "SBIN" in event.text and event.username == "trader"


@pytest.mark.parametrize(
    "condition,price,restored",
    [("crossing_up", 99, True), ("crossing_down", 101, True), ("crossing_up", 107, False)],
)
def test_nothing_is_said_when_nothing_was_missed(monkeypatch, told, condition, price, restored):
    _first_ticks(monkeypatch, condition, [price, price], restored=restored)
    assert told == []
