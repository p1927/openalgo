"""A stop on a part filled entry is enforced, or said to be blocked (Trade, holds-live-recon-session)."""
# ruff: noqa: F811  (pytest fixtures imported from the engine suite)

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api  # noqa: F401
from database import strategy_module_db as store
from services.strategy_module import engine, state
from services.strategy_module.order_dispatch import DispatchResult
from services.strategy_module.tick_feed import get_risk_tick_feed
from test.test_strategy_module_engine import (  # noqa: F401, F811
    _make,
    _start,
    api_key,
    clean_slate,
)
from utils.event_bus import bus

SYMBOL = "NIFTY28MAY2624000CE"
OK = DispatchResult(ok=True, broker_order_id="X", response={})


@pytest.fixture
def pings():
    sent = []
    with patch.object(bus, "publish", side_effect=sent.append):
        yield lambda: [e for e in sent if getattr(e, "topic", "") == "agent.needs_you"]


@pytest.fixture(autouse=True)
def fresh():
    store._owner_told.clear()
    engine._blind_said.clear()
    with patch.object(store, "ist_day", return_value=date(2026, 5, 4)):
        yield
    engine._blind_said.clear()  # keyed by run id, which the next suite reuses


def _part_filled_run():
    """A short of 75 with 25 filled and 50 still working at the broker."""
    run_id = _start(_make()).run_id
    order_id = store.list_orders(run_id)[0]["id"]
    store.update_order(order_id, status="open", filled_qty=25, avg_fill_price=100.0)
    engine.apply_fill(
        run_id,
        1,
        100.0,
        is_entry=True,
        filled_qty=25,
        cumulative_filled_qty=25,
        order_terminal=False,
    )
    leg = state.get_run_state(run_id)["legs"]["1"]
    assert (leg["qty"], leg["entry_status"]) == (25, "open")
    return run_id


def _status(order_status, filled):
    return SimpleNamespace(
        ok=True,
        order={
            "orderid": "SB-1",
            "order_status": order_status,
            "filled_quantity": filled,
            "average_price": 100.0,
            "rejection_reason": "",
        },
        error=None,
    )


def test_a_stop_on_a_part_filled_entry_cancels_the_rest_and_exits_what_filled(api_key, pings):
    _part_filled_run()
    placed = []

    def place(**kwargs):
        placed.append((kwargs["order"]["action"], kwargs["order"]["quantity"]))
        return OK

    with (
        patch.object(engine.order_dispatch, "cancel_order", return_value=OK) as cancel,
        patch.object(
            engine.order_dispatch, "fetch_order_status", return_value=_status("cancelled", 25)
        ),
        patch.object(engine.order_dispatch, "dispatch_order", side_effect=place),
    ):
        engine.process_tick(SYMBOL, "NFO", 121.0)
        engine.process_tick(SYMBOL, "NFO", 122.0)

    assert cancel.call_count == 1
    assert placed == [("BUY", "25")]


def test_a_part_filled_stop_that_cannot_cancel_is_told_once_and_sends_nothing(api_key, pings):
    run_id = _part_filled_run()
    refused = DispatchResult(ok=False, broker_order_id="SB-1", error="Invalid openalgo apikey")
    dead = SimpleNamespace(ok=False, order=None, error="Invalid openalgo apikey")

    with (
        patch.object(engine.order_dispatch, "cancel_order", return_value=refused),
        patch.object(engine.order_dispatch, "fetch_order_status", return_value=dead),
        patch.object(engine.order_dispatch, "dispatch_order") as dispatch,
    ):
        for price in (121.0, 122.0, 123.0):
            engine.process_tick(SYMBOL, "NFO", price)
            engine._retry_at_once(run_id, list(state.get_run_state(run_id)["breaches"]))

    assert dispatch.call_count == 0
    assert len(pings()) == 1
    assert "still open" in pings()[0].text


def test_a_part_filled_leg_with_no_price_is_said(api_key, pings):
    _part_filled_run()
    with (
        patch.object(get_risk_tick_feed(), "is_silent", return_value=True),
        patch("database.market_calendar_db.is_market_open", return_value=True),
    ):
        engine.report_blind_stops()
    assert len(pings()) == 1
