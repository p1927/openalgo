"""Chartink's exits (square-off, SELL and COVER) close only what the strategy itself opened.

The square-off used to send a target of no position for every mapped symbol, which closed whatever the
account held there, in Live at the broker. The strategy book is real; the broker's order
book and position book, the order placement and the alert bus are fakes.
"""

import queue
import threading
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import NullPool

import blueprints.chartink as chartink
import database.strategy_book_db as book
import restx_api  # noqa: F401 - imported first, as the app does, to settle its import cycle
import services.position_strategies_service as service
import services.positionbook_service as positionbook
from limiter import limiter
from utils.event_bus import bus

NAME = "chartink_scan"


class OwnQueue(queue.Queue):
    """Hands out only to the test's thread: a processor another test left running must not."""

    def __init__(self):
        super().__init__()
        self.owner = threading.current_thread()

    def get_nowait(self):
        if threading.current_thread() is not self.owner:
            raise queue.Empty
        return super().get_nowait()


SBIN = {"symbol": "SBIN", "exchange": "NSE", "product": "MIS"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'book.db').as_posix()}",
        poolclass=NullPool,
        connect_args={"check_same_thread": False},
    )
    session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
    monkeypatch.setattr(book, "engine", engine)
    monkeypatch.setattr(book, "db_session", session)
    monkeypatch.setattr(book, "_initialized", False)
    book.init_strategy_book_db()

    world = SimpleNamespace(sent=[], alerts=[], account={"SBIN": 0}, rows=[], readable=True)
    world.strategy = SimpleNamespace(id=7, user_id="u", name=NAME, is_intraday=True)
    world.others = []
    mapping = SimpleNamespace(chartink_symbol="SBIN", exchange="NSE", product_type="MIS")

    def positions(**_kwargs):
        listed = [{**SBIN, "symbol": s, "quantity": n} for s, n in world.account.items()]
        return world.readable, {"status": "success", "data": listed, "message": "down"}, 200

    def place(endpoint, payload, asked=None):
        world.sent.append((endpoint, payload))
        return True, ""

    monkeypatch.setattr(chartink, "get_strategy", lambda _id: world.strategy)
    monkeypatch.setattr(chartink, "get_user_strategies", lambda _u: [world.strategy, *world.others])
    monkeypatch.setattr(chartink, "get_symbol_mappings", lambda _id: [mapping])
    monkeypatch.setattr(chartink, "get_api_key_for_tradingview", lambda _u: "key")
    monkeypatch.setattr(chartink, "get_auth_token_broker", lambda _k: ("t", "any"), raising=False)
    monkeypatch.setattr(chartink, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(chartink, "mode_change_refusal", lambda _asked: None)
    monkeypatch.setattr(chartink, "_place", place)
    monkeypatch.setattr(chartink, "smart_order_queue", OwnQueue())
    monkeypatch.setattr(chartink, "regular_order_queue", OwnQueue())
    monkeypatch.setattr(chartink, "ensure_order_processor", lambda: None)
    monkeypatch.setattr(chartink.time_module, "sleep", lambda _s: None)
    monkeypatch.setattr(positionbook, "get_positionbook", positions)
    monkeypatch.setattr(service, "get_positionbook", positions)
    monkeypatch.setattr(service, "get_auth_token", lambda _u: "t")
    monkeypatch.setattr(
        service, "get_orderbook", lambda **_k: (True, {"data": {"orders": world.rows}}, 200)
    )
    monkeypatch.setattr(service, "get_order_update_status", lambda: {"u": {"connected": True}})
    monkeypatch.setattr(bus, "publish", world.alerts.append)
    yield world
    session.remove()
    engine.dispose()


def placed(orderid, action, quantity, strategy=NAME, filled=True):
    book.record_order_tag(orderid, "u", strategy, mode=book.LIVE, **SBIN)
    if filled:
        book.apply_fill(orderid, quantity, 100.0, action, mode=book.LIVE, completes_order=True)


def square_off():
    chartink.squareoff_positions(7)
    chartink.smart_order_queue.put(None)
    chartink.process_orders()


def orders(world):
    assert all(endpoint == "placeorder" for endpoint, _ in world.sent), world.sent
    return [(p["symbol"], p["action"], p["quantity"]) for _, p in world.sent]


def told(world):
    return " ".join(alert.text for alert in world.alerts)


def test_a_position_the_strategy_never_opened_is_left_and_said(world):
    world.account["SBIN"] = 50
    square_off()
    assert orders(world) == []
    assert "SBIN" in told(world) and "left open" in told(world)


def test_only_what_the_strategy_opened_is_closed(world):
    placed("1", "BUY", 10)
    world.account["SBIN"] = 15  # five bought by hand
    square_off()
    assert orders(world) == [("SBIN", "SELL", "10")]
    assert "5" in told(world)


def test_a_short_is_bought_back(world):
    placed("1", "SELL", 10)
    world.account["SBIN"] = -10
    square_off()
    assert orders(world) == [("SBIN", "BUY", "10")]
    assert world.alerts == []


@pytest.mark.parametrize("account", [0, 4, -10])
def test_never_more_than_the_account_still_holds(world, account):
    placed("1", "BUY", 10)
    world.account["SBIN"] = account
    square_off()
    assert orders(world) == ([("SBIN", "SELL", "4")] if account == 4 else [])


def test_a_fill_the_feed_never_reported_is_read_from_the_order_book(world):
    placed("1", "BUY", 10, filled=False)
    world.rows.append(
        {"orderid": "1", **SBIN, "action": "BUY", "quantity": 10, "order_status": "complete"}
    )
    world.account["SBIN"] = 10
    square_off()
    assert orders(world) == [("SBIN", "SELL", "10")]


@pytest.mark.parametrize("why", ["order book silent", "positions unreadable", "same name"])
def test_unknown_ownership_sends_nothing_and_says_so(world, why):
    placed("1", "BUY", 10, filled=why != "order book silent")
    world.account["SBIN"] = 10
    if why == "positions unreadable":
        world.readable = False
    if why == "same name":
        world.others = [SimpleNamespace(id=8, name=NAME)]
    square_off()
    assert orders(world) == []
    assert "SBIN" in told(world) and "left open" in told(world)


def alert(world, monkeypatch, name):
    """A Chartink alert through the webhook, then whatever it queued."""
    world.strategy.is_active, world.strategy.is_intraday = True, False
    monkeypatch.setattr(chartink, "get_strategy_by_webhook_id", lambda _id: world.strategy)
    app = Flask(__name__)
    app.config["RATELIMIT_ENABLED"] = False
    limiter.init_app(app)
    app.register_blueprint(chartink.chartink_bp)
    body = {"scan_name": name, "stocks": "SBIN"}
    assert app.test_client().post("/chartink/webhook/w", json=body).status_code == 200
    chartink.smart_order_queue.put(None)
    chartink.process_orders()


@pytest.mark.parametrize("name", ["SELL scan", "COVER scan"])
def test_an_exit_alert_leaves_what_the_strategy_never_opened(world, monkeypatch, name):
    world.account["SBIN"] = 50 if name.startswith("SELL") else -50
    alert(world, monkeypatch, name)
    assert orders(world) == []
    assert name.split()[0] in told(world) and "left open" in told(world)


@pytest.mark.parametrize("name, entry, out", [("SELL", "BUY", "SELL"), ("COVER", "SELL", "BUY")])
def test_an_exit_alert_still_closes_the_strategys_own(world, monkeypatch, name, entry, out):
    side = 1 if entry == "BUY" else -1
    placed("1", entry, 10)
    world.account["SBIN"] = 15 * side  # five placed by hand
    alert(world, monkeypatch, f"{name} scan")
    assert orders(world) == [("SBIN", out, "10")]


def test_an_exit_alert_reads_a_fill_the_feed_never_reported(world, monkeypatch):
    placed("1", "BUY", 10, filled=False)
    world.rows.append(
        {"orderid": "1", **SBIN, "action": "BUY", "quantity": 10, "order_status": "complete"}
    )
    world.account["SBIN"] = 10
    alert(world, monkeypatch, "SELL scan")
    assert orders(world) == [("SBIN", "SELL", "10")]
    assert world.alerts == []


def test_a_closing_order_that_raises_does_not_stop_the_next_symbol(world, monkeypatch):
    mappings = [
        SimpleNamespace(chartink_symbol=s, exchange="NSE", product_type="MIS")
        for s in ("SBIN", "INFY")
    ]
    monkeypatch.setattr(chartink, "get_symbol_mappings", lambda _id: mappings)
    for orderid, symbol in (("1", "SBIN"), ("2", "INFY")):
        book.record_order_tag(orderid, "u", NAME, mode=book.LIVE, **{**SBIN, "symbol": symbol})
        book.apply_fill(orderid, 10, 100.0, "BUY", mode=book.LIVE, completes_order=True)
        world.account[symbol] = 10

    def place(endpoint, payload, asked=None):
        if payload["symbol"] == "SBIN":
            raise TimeoutError("no reply")
        world.sent.append((endpoint, payload))
        return True, ""

    monkeypatch.setattr(chartink, "_place", place)
    square_off()
    assert orders(world) == [("INFY", "SELL", "10")]
    assert "SBIN 10: the closing order failed (no reply)" in told(world)
