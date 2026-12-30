"""A quantity or price nobody stated must not be read as 0 by what consumes it."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

from test_strategy_book_leg_ends import bus, the_leg, trade  # noqa: F401  (fixture)

from database import strategy_book_db as book
from services import position_strategies_service as strategies

PART = {
    "orderid": "p1",
    "symbol": "NIFTY30DEC26FUT",
    "exchange": "NFO",
    "product": "NRML",
    "action": "BUY",
    "quantity": None,  # Paytm: filled by an unknown amount
    "average_price": 100.0,
    "trade_value": None,
    "timestamp": "10:00:00",
}


def test_a_close_without_a_price_books_no_loss(bus):  # noqa: F811
    trade(bus, "1", "BUY", 10, 500.0)
    trade(bus, "2", "SELL", 10, 0)

    leg = the_leg()
    assert (leg["quantity"], leg["realized_pnl"]) == (0.0, 0.0)


def test_a_position_opened_without_a_price_books_no_profit(bus):  # noqa: F811
    trade(bus, "1", "BUY", 10, 0)
    trade(bus, "2", "SELL", 10, 500.0)

    leg = the_leg()
    assert (leg["quantity"], leg["realized_pnl"]) == (0.0, 0.0)


def test_a_cancel_that_states_no_fill_is_not_read_as_nothing_filled():
    row = {"order_status": "cancelled", "action": "BUY", "quantity": 10}
    assert strategies._fill_of(row) is None
    assert strategies._fill_of({**row, "filled_quantity": 0}).signed == 0
    assert strategies._fill_of({**row, "order_status": "rejected"}).signed == 0
    assert strategies._fill_of({**row, "order_status": "open"}).signed == 0


def test_the_pnl_tracker_refuses_a_day_with_a_fill_of_unknown_size(monkeypatch):
    from flask import Flask, session

    from blueprints import pnltracker
    from services import positionbook_service

    monkeypatch.setattr(pnltracker, "get_tradebook", lambda **k: (True, {"data": [dict(PART)]}, 200))
    monkeypatch.setattr(pnltracker, "get_api_key_for_tradingview", lambda user: "x")
    monkeypatch.setattr(pnltracker, "get_auth_token", lambda user: "tok")
    monkeypatch.setattr(
        positionbook_service, "get_positionbook", lambda **k: (True, {"data": []}, 200)
    )
    app = Flask(__name__)
    app.secret_key = "t"
    with app.test_request_context(method="POST"):
        session.update(broker="paytm", user="u")
        response, status = inspect.unwrap(pnltracker.get_pnl_data)()
    body = response.get_json()
    assert status == 502 and body["status"] == "error" and "filled quantity" in body["message"]


def test_telegram_does_not_value_an_unknown_fill_at_nothing(monkeypatch):
    from services import telegram_bot_service as bot

    said = []

    async def reply_text(text, **_):
        said.append(text)

    service = bot.TelegramBotService.__new__(bot.TelegramBotService)
    client = SimpleNamespace(tradebook=lambda: {"status": "success", "data": [dict(PART)]})
    monkeypatch.setattr(service, "_cs", lambda user: "₹", raising=False)
    monkeypatch.setattr(service, "_get_sdk_client", lambda uid: client, raising=False)
    monkeypatch.setattr(bot, "get_telegram_user", lambda uid: {"id": uid})
    monkeypatch.setattr(bot, "log_command", lambda *a: None)
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=1),
        message=SimpleNamespace(reply_text=reply_text),
    )

    asyncio.run(service.cmd_tradebook(update, None))

    (message,) = said
    assert "None" not in message and "₹0.00" not in message.split("*Summary*")[0]
    assert "unknown qty" in message and "Value: unknown" in message
    assert "Buy Value: unknown" in message and "Sell Value: ₹0.00" in message


def test_an_open_leg_of_unknown_cost_is_not_marked_to_market(bus):  # noqa: F811
    from services.strategy_pnl_service import pnl_from_book

    trade(bus, "1", "BUY", 10, 0)
    figures = pnl_from_book(
        book.get_strategy_legs("live"),
        [{"symbol": "SBIN", "exchange": "NSE", "product": "MIS", "ltp": 500.0}],
        "EMA Cross",
    )

    assert (figures["unrealized"], figures["unpriced_legs"]) == (0.0, 1)
