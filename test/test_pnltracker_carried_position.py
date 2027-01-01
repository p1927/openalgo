"""The day curve keeps a carried lot that today's fills only part closed or added to."""

import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blueprints.pnltracker import carried_lot, traded_pnl


def _curve(trades, position, closes):
    close = pd.Series(closes, index=pd.date_range("2026-01-05 09:15", periods=len(closes), freq="min", tz="Asia/Kolkata"))
    for trade in trades:
        trade["parsed_time"] = close.index[1]
    carried = carried_lot(trades, position)
    pnl = traded_pnl(trades, close)
    if carried:
        pnl += (close - carried[1]) * carried[0]
    return pnl


def test_part_closed_carried_long_keeps_carried_lot():
    # long 130 carried at 100, 65 sold at 110 today, price 120: 650 booked + 65 x 20
    sell = {"action": "SELL", "quantity": 65, "average_price": 110}
    position = {"quantity": 65, "average_price": 100, "ltp": 120, "pnl": 1950}
    assert carried_lot([sell], position) == (130, 100)
    assert _curve([sell], position, [100, 110, 120]).iloc[-1] == 1950


def test_added_to_carried_long_keeps_carried_lot():
    # long 100 carried at 100, 50 bought at 110 today, price 120: 2000 + 500
    buy = {"action": "BUY", "quantity": 50, "average_price": 110}
    position = {"quantity": 150, "average_price": 103.33, "ltp": 120, "pnl": 2500}
    assert carried_lot([buy], position) == (100, 100)
    assert _curve([buy], position, [100, 110, 120]).iloc[-1] == 2500


def test_started_flat_has_no_carried_lot():
    buy = {"action": "BUY", "quantity": 10, "average_price": 110}
    position = {"quantity": 10, "average_price": 110, "ltp": 120, "pnl": 100}
    assert carried_lot([buy], position) is None


def test_carried_long_wholly_closed_holds_realized_pnl():
    sell = {"action": "SELL", "quantity": 10, "average_price": 110}
    position = {"quantity": 0, "average_price": 0, "ltp": 120, "pnl": 100}
    assert _curve([sell], position, [100, 110, 120]).iloc[-1] == 100
