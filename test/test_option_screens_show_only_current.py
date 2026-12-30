"""Option screens do not present a partial P&L, an exit that never happened or an old futures price."""

from __future__ import annotations

from datetime import UTC, datetime

from flask import Flask, session

from blueprints import pnltracker
from services import custom_straddle_service, oi_tracker_service
from test.test_custom_straddle_service import _ClockAt, market  # noqa: F401 - fixture


def test_an_old_futures_quote_is_no_futures_price(monkeypatch):
    monkeypatch.setattr(
        oi_tracker_service,
        "get_quotes",
        lambda **_: (True, {"data": {"ltp": 24000, "stale": True}}, 200),
    )
    assert oi_tracker_service._futures_ltp("NIFTY30DEC26FUT", "NFO", "k") is None


def test_a_position_with_no_price_history_leaves_no_total(monkeypatch):
    monkeypatch.setattr(pnltracker, "get_auth_token", lambda _user: "t")
    monkeypatch.setattr(pnltracker, "get_api_key_for_tradingview", lambda _user: "k")
    monkeypatch.setattr(pnltracker, "get_tradebook", lambda **_: (True, {"data": []}, 200))
    position = {
        "symbol": "NIFTY30DEC26FUT",
        "exchange": "NFO",
        "quantity": 65,
        "average_price": 100,
        "pnl": -5000,
    }
    monkeypatch.setattr(
        "services.positionbook_service.get_positionbook",
        lambda **_: (True, {"data": [position]}, 200),
    )
    monkeypatch.setattr(pnltracker, "get_history", lambda **_: (False, {"message": "429"}, 429))

    app = Flask(__name__)
    app.secret_key = "test"
    with app.test_request_context(method="POST"):
        session["broker"], session["user"] = "zerodha", "u"
        body, status = pnltracker.get_pnl_data.__wrapped__.__wrapped__()
    assert status == 502 and "NIFTY30DEC26FUT" in body.get_json()["message"]


class _MidSession(_ClockAt):
    @classmethod
    def now(cls, tz=None):
        moment = datetime(2026, 12, 17, 3, 48, tzinfo=UTC)  # 09:18 IST on the candles' own day
        return moment.astimezone(tz) if tz is not None else moment.replace(tzinfo=None)


def test_no_exit_is_booked_while_the_day_is_still_trading(market):  # noqa: F811
    market.setattr(custom_straddle_service, "datetime", _MidSession)
    market.setattr(custom_straddle_service, "is_market_open", lambda _exchange: True)
    market.setattr(custom_straddle_service, "_get_quote_exchange", lambda symbol, exch: exch)
    market.setattr(custom_straddle_service, "get_option_exchange", lambda _quote: "NFO")
    market.setattr(
        custom_straddle_service,
        "resolve_underlying_quote",
        lambda symbol, exch, expiry: (symbol, exch),
    )
    ok, answer, _ = custom_straddle_service.get_custom_straddle_simulation(
        "NIFTY", "NFO", "29DEC26", "1m", "k", days=1, lot_size=1
    )
    assert ok, answer
    assert [t["type"] for t in answer["data"]["trades"]] == ["ENTRY"]
