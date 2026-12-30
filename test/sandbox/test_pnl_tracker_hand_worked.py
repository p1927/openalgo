"""The P&L tracker's day curve against fills worked out by hand: a part close and a flip."""

from datetime import datetime
from inspect import unwrap

import pytest
import pytz
from flask import Flask

from blueprints import pnltracker as pt

IST = pytz.timezone("Asia/Kolkata")


def _at(minute):
    return IST.localize(datetime(2026, 6, 1, 10, minute))


def _fill(action, quantity, price, minute):
    return {
        "symbol": "ZEEL",
        "exchange": "NSE",
        "action": action,
        "quantity": quantity,
        "average_price": price,
        "timestamp": f"2026-06-01 10:{minute:02d}:00",
    }


def _curve(monkeypatch, trades):
    """Minute closes 100, 110, 120, 130 from 10:00; the day's P&L at each."""
    bars = [{"timestamp": int(_at(m).timestamp()), "close": 100 + 10 * m} for m in range(4)]
    monkeypatch.setattr(pt, "get_auth_token", lambda user: "token")
    monkeypatch.setattr(pt, "get_api_key_for_tradingview", lambda user: "key")
    monkeypatch.setattr(pt, "get_tradebook", lambda **k: (True, {"data": trades}, 200))
    monkeypatch.setattr(pt, "get_history", lambda **k: (True, {"data": bars}, 200))
    monkeypatch.setattr(
        "services.positionbook_service.get_positionbook", lambda **k: (True, {"data": []}, 200)
    )
    app = Flask(__name__)
    app.secret_key = "test"
    with app.test_request_context(method="POST"):
        from flask import session

        session.update(user="u", broker="zerodha")
        response, status = unwrap(pt.get_pnl_data)()
    assert status == 200, response.get_json()
    return [point["value"] for point in response.get_json()["data"]["pnl_series"]]


@pytest.mark.parametrize(
    ("trades", "curve"),
    [
        # 130 bought at 100, 65 sold at 110: 65 x 10 banked, 65 still held and marked
        ([_fill("BUY", 130, 100, 0), _fill("SELL", 65, 110, 1)], [0, 1300, 1950, 2600]),
        # 65 bought at 100, 130 sold at 110: 650 banked, 65 short from 110
        ([_fill("BUY", 65, 100, 0), _fill("SELL", 130, 110, 1)], [0, 650, 0, -650]),
        # 130 sold short at 100, 65 bought back at 110: -650 banked, 65 still short
        ([_fill("SELL", 130, 100, 0), _fill("BUY", 65, 110, 1)], [0, -1300, -1950, -2600]),
    ],
)
def test_the_day_curve_is_what_was_banked_plus_what_is_held(monkeypatch, trades, curve):
    assert _curve(monkeypatch, trades)[-4:] == curve  # zeros from 09:15 come first
