"""A scalping stop whose websocket prices stop (broker feed dropped, or a dead
token) reads the price over REST and, with neither, tells the trader. A replayed
price marked stale moves no stop (Trade D671). The monitor and stop table are
real; the feed, quotes, calendar and exit are fakes.
"""

import time

import pytest

import database.market_calendar_db as calendar_db
import services.quotes_service as quotes_service
import services.scalping_risk_monitor_service as mod
from test.test_scalping_stops_watched import LIVE, desk, wait_for  # noqa: F401  (fixture)


@pytest.fixture
def blind(desk, monkeypatch):  # noqa: F811
    """A started desk with one live stop at 90, its websocket silent past the limit."""
    told = []
    monkeypatch.setattr(mod, "BLIND_AFTER_SEC", 0.0)
    monkeypatch.setattr(mod.bus, "publish", told.append)
    monkeypatch.setattr(desk.monitor, "_username", lambda: "trader")
    monkeypatch.setattr(calendar_db, "is_market_open", lambda exchange: True)
    desk.quote = {"status": "error", "message": "Please log in again"}
    monkeypatch.setattr(
        quotes_service,
        "get_quotes",
        lambda symbol, exchange, api_key=None: (
            desk.quote.get("status") != "error",
            desk.quote,
            200,
        ),
    )
    desk.told = told
    desk.save(LIVE, "live")
    desk.start()
    return desk


def quoted(ltp, **fields):
    return {"status": "success", "data": {"ltp": ltp, **fields}}


def test_a_silent_feed_is_read_over_rest_and_the_stop_fires(blind):
    blind.quote = quoted(80.0)

    blind.monitor.check_blind_stops()

    wait_for(lambda: blind.exits)
    assert not blind.told


def test_no_price_from_either_source_is_told_once(blind):
    blind.monitor.check_blind_stops()
    blind.monitor.check_blind_stops()

    assert not blind.exits
    assert [(e.symbol, e.needs_trader) for e in blind.told] == [(LIVE, True)]
    assert "cannot fire" in blind.told[0].text


def test_a_stale_rest_price_is_no_price(blind):
    blind.quote = quoted(80.0, stale=True)

    blind.monitor.check_blind_stops()
    time.sleep(0.05)

    assert not blind.exits
    assert len(blind.told) == 1


def test_a_closed_market_is_quiet(blind, monkeypatch):
    monkeypatch.setattr(calendar_db, "is_market_open", lambda exchange: False)

    blind.monitor.check_blind_stops()

    assert not blind.told


def test_a_feed_that_delivers_is_left_alone(blind, monkeypatch):
    monkeypatch.setattr(mod, "BLIND_AFTER_SEC", 60.0)
    blind.tick(LIVE, 95.0)

    blind.monitor.check_blind_stops()

    assert not blind.told and not blind.exits


def test_a_tick_marked_stale_fires_no_stop(desk):  # noqa: F811
    desk.save(LIVE, "live")
    desk.start()
    data = {"symbol": LIVE, "exchange": "NFO", "data": {"ltp": 80.0, "stale": True}}

    desk.monitor._on_tick(data)
    time.sleep(0.05)

    assert not desk.exits
