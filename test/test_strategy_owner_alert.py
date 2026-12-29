"""A blocked strategy stop reaches the trader's alert channels (Trade D700, D712)."""
# ruff: noqa: F811  (pytest fixtures imported from the engine suite)

from datetime import date
from unittest.mock import patch

import pytest

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api  # noqa: F401
from database import strategy_module_db as store
from services.strategy_module import engine, state
from services.strategy_module.tick_feed import get_risk_tick_feed
from test.test_strategy_module_engine import (  # noqa: F401, F811
    _config,
    _make,
    _start,
    api_key,
    clean_slate,
)
from utils.event_bus import bus

SYMBOL = "NIFTY28MAY2624000CE"


@pytest.fixture
def pings():
    """Every Needs-you ping published."""
    sent = []
    with patch.object(bus, "publish", side_effect=sent.append):
        yield lambda: [e for e in sent if getattr(e, "topic", "") == "agent.needs_you"]


@pytest.fixture(autouse=True)
def fresh_day():
    store._owner_told.clear()
    with patch.object(store, "ist_day", return_value=date(2026, 5, 4)) as day:
        yield day


def _held_run(api_key):
    sid = _make(_config(overall_sl_mtm=100))
    run_id = _start(sid).run_id
    engine.apply_fill(run_id, 1, 100.0, is_entry=True)
    engine._unactionable_runs.discard(run_id)
    return sid, run_id


def test_a_held_hedge_pings_once_a_day_and_again_the_next(api_key, pings, fresh_day):
    sid, run_id = _held_run(api_key)
    leg = {"leg_id": 1, "symbol": SYMBOL}
    for _ in range(3):
        engine.report_held_sale(sid, "engine_test_user", run_id, leg, "a short is not bought back")
    assert len(pings()) == 1
    assert "not sold" in pings()[0].text
    assert pings()[0].username == "engine_test_user"

    fresh_day.return_value = date(2026, 5, 5)
    engine.report_held_sale(sid, "engine_test_user", run_id, leg, "a short is not bought back")
    assert len(pings()) == 2


def test_a_stop_with_no_session_pings_again_on_a_new_day(api_key, pings, fresh_day):
    sid, run_id = _held_run(api_key)
    for _ in range(3):
        engine._note_unactionable(sid, "engine_test_user", run_id, [(1, "exit_sl")], None)
    assert len(pings()) == 1

    fresh_day.return_value = date(2026, 5, 5)
    engine._note_unactionable(sid, "engine_test_user", run_id, [(1, "exit_sl")], None)
    assert len(pings()) == 2


def test_news_that_is_not_a_blocked_stop_does_not_ping(api_key, pings):
    sid, run_id = _held_run(api_key)
    store.record_event(sid, "engine_test_user", "leg_sl_hit", "hit", run_id=run_id, severity="warn")
    store.record_event(
        sid, "engine_test_user", "overall_sl_hit", "limit", run_id=run_id, severity="critical"
    )
    assert pings() == []


@pytest.mark.parametrize(("silent", "open_now", "expected"), [(True, True, 1), (True, False, 0), (False, True, 0)])
def test_a_stop_with_no_price_in_an_open_market_is_said(api_key, pings, silent, open_now, expected):
    _sid, run_id = _held_run(api_key)
    assert state.get_run_state(run_id)["legs"]["1"]["sl_pts"]
    with (
        patch.object(get_risk_tick_feed(), "is_silent", return_value=silent),
        patch("database.market_calendar_db.is_market_open", return_value=open_now),
    ):
        engine.report_blind_stops()
        engine.report_blind_stops()
    assert len(pings()) == expected


def test_a_symbol_the_feed_has_no_recent_price_for_is_silent():
    now = [1000.0]
    from services.strategy_module.tick_feed import RiskTickFeed

    feed = RiskTickFeed(clock=lambda: now[0], stale_fatal_sec=60)
    with patch.object(feed, "_ensure_started"), patch.object(feed, "_ws_subscribe"):
        feed.add_run_subscriptions(1, [(SYMBOL, "NFO")])
    assert not feed.is_silent(SYMBOL, "NFO")
    now[0] += 61
    assert feed.is_silent(SYMBOL, "NFO")
    assert feed.is_silent("NEVER_SUBSCRIBED", "NFO")
