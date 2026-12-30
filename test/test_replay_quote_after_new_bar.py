"""The polling engine judges a quote only after the replay bars completed before it (Trade D797, stock_simulator only).

The forming bar shows only its open; the clock can enter the next bar between the engine's sweep and its quote
fetch, and that quote then filled a stop past its trigger instead of at it.
"""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytz
from test_gthread_sandbox_support import prepare_databases, quote, release_sessions, reset_user

USER = "replay_new_bar"


def test_a_level_the_completed_bar_reached_fills_before_the_next_bars_quote(monkeypatch):
    from database import auth_db
    from database.sandbox_db import SandboxOrders, SandboxTrades
    from sandbox import execution_engine, replay_range
    from sandbox.order_manager import OrderManager

    prepare_databases()
    reset_user(USER)
    ist = pytz.timezone("Asia/Kolkata")
    start = ist.localize(datetime.now(ist).replace(hour=10, minute=0, second=0, microsecond=0, tzinfo=None)).timestamp()
    path = [1005, 1008, 1012, 1012]  # the price at the start of each minute
    clock = {"now": start}

    def bars(symbol, exchange, since_day=None):
        now, out = clock["now"], []
        for i in range(int((now - start) // 60) + 1):
            seen = [path[i]] if start + (i + 1) * 60 > now else [path[i], path[i + 1]]
            out.append({"timestamp": start + i * 60, "open": path[i], "high": max(seen), "low": min(seen)})
        return out

    def multiquotes(symbols, api_key):
        clock["now"] = start + 121  # the next bar began while the engine was on its way here
        return True, {"results": [{**s, "data": quote(1012)} for s in symbols]}, 200

    monkeypatch.setattr(replay_range, "replay_now", lambda: clock["now"])
    monkeypatch.setattr(replay_range, "_bars", bars)
    monkeypatch.setattr(execution_engine, "get_multiquotes", multiquotes)
    monkeypatch.setattr(auth_db, "ApiKeys", SimpleNamespace(query=SimpleNamespace(first=lambda: SimpleNamespace(api_key_encrypted="k"))))
    monkeypatch.setattr(auth_db, "decrypt_token", lambda value: value)

    ok, placed, _ = OrderManager(USER).place_order(
        {"symbol": "RELIANCE", "exchange": "NSE", "action": "BUY", "quantity": 1, "price": 0,
         "trigger_price": 1009.5, "price_type": "SL-M", "product": "CNC", "strategy": "t"},
        prefetched_quote=quote(1005),
    )
    assert ok, placed
    clock["now"] = start + 90  # inside the bar that rises through the trigger: so far only its open

    execution_engine.ExecutionEngine().check_and_execute_pending_orders()

    trade = SandboxTrades.query.filter_by(orderid=placed["orderid"]).one()
    order = SandboxOrders.query.filter_by(orderid=placed["orderid"]).one()
    # at the trigger (plus the replay's one-tick spread), not at the next bar's 1012
    assert Decimal(str(trade.price)) < Decimal("1010"), (trade.price, order.order_status)
    reset_user(USER)
    release_sessions()
