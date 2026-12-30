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
import database.action_center_db as action_center
import database.chartink_db as chartink_db
import database.strategy_book_db as book
import restx_api  # noqa: F401 - imported first, as the app does, to settle its import cycle
import services.gtt_orderbook_service as gtt_book
import services.orderbook_service as orderbook
import services.position_strategies_service as service
import services.positionbook_service as positionbook
import services.reduce_only_service as reduce_only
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
    own = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
    monkeypatch.setattr(chartink_db, "db_session", own)
    chartink_db.ChartinkUnconfirmedExit.__table__.create(engine)

    world = SimpleNamespace(sent=[], alerts=[], account={"SBIN": 0}, rows=[], readable=True)
    world.book_readable, world.unsent, world.answer = True, [], (True, "")
    world.strategy = SimpleNamespace(id=7, user_id="u", name=NAME, is_intraday=True)
    world.others = []
    mapping = SimpleNamespace(chartink_symbol="SBIN", exchange="NSE", product_type="MIS")

    def positions(**_kwargs):
        listed = [{**SBIN, "symbol": s, "quantity": n} for s, n in world.account.items()]
        return world.readable, {"status": "success", "data": listed, "message": "down"}, 200

    def place(endpoint, payload, asked=None):
        world.sent.append((endpoint, payload))
        if isinstance(world.answer, BaseException):
            raise world.answer
        return world.answer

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

    def orders_of_day(**_kwargs):
        return world.book_readable, {"data": {"orders": world.rows}, "message": "down"}, 200

    monkeypatch.setattr(service, "get_orderbook", orders_of_day)
    monkeypatch.setattr(orderbook, "get_orderbook", orders_of_day)
    monkeypatch.setattr(action_center, "get_unsent_orders", lambda _u: world.unsent)
    monkeypatch.setattr(service, "get_order_update_status", lambda: {"u": {"connected": True}})
    monkeypatch.setattr(bus, "publish", world.alerts.append)
    world.resting, world.gtts = [], []  # what still rests after an exit
    monkeypatch.setattr(reduce_only, "_orders", lambda *_a: world.resting)
    monkeypatch.setattr(
        gtt_book, "get_gtt_orderbook_with_auth", lambda *_a: (True, {"data": world.gtts}, 200)
    )
    yield world
    own.remove()
    session.remove()
    engine.dispose()


def row(orderid, action, quantity, status="complete", **more):
    return {
        "orderid": orderid,
        **SBIN,
        "action": action,
        "quantity": quantity,
        "order_status": status,
        **more,
    }


def placed(world, orderid, action, quantity, strategy=NAME, filled=True):
    book.record_order_tag(orderid, "u", strategy, mode=book.LIVE, **SBIN)
    if filled:
        world.rows.append(row(orderid, action, quantity))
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
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 15  # five bought by hand
    square_off()
    assert orders(world) == [("SBIN", "SELL", "10")]
    assert "5" in told(world)


def test_a_short_is_bought_back(world):
    placed(world, "1", "SELL", 10)
    world.account["SBIN"] = -10
    square_off()
    assert orders(world) == [("SBIN", "BUY", "10")]
    assert world.alerts == []


@pytest.mark.parametrize("account", [0, 4, -10])
def test_never_more_than_the_account_still_holds(world, account):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = account
    square_off()
    assert orders(world) == ([("SBIN", "SELL", "4")] if account == 4 else [])


def test_a_fill_the_feed_never_reported_is_read_from_the_order_book(world):
    placed(world, "1", "BUY", 10, filled=False)
    world.rows.append(row("1", "BUY", 10))
    world.account["SBIN"] = 10
    square_off()
    assert orders(world) == [("SBIN", "SELL", "10")]


@pytest.mark.parametrize("why", ["order book silent", "positions unreadable", "same name"])
def test_unknown_ownership_sends_nothing_and_says_so(world, why):
    placed(world, "1", "BUY", 10, filled=why != "order book silent")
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
    placed(world, "1", entry, 10)
    world.account["SBIN"] = 15 * side  # five placed by hand
    alert(world, monkeypatch, f"{name} scan")
    assert orders(world) == [("SBIN", out, "10")]


def test_an_exit_alert_reads_a_fill_the_feed_never_reported(world, monkeypatch):
    placed(world, "1", "BUY", 10, filled=False)
    world.rows.append(row("1", "BUY", 10))
    world.account["SBIN"] = 10
    alert(world, monkeypatch, "SELL scan")
    assert orders(world) == [("SBIN", "SELL", "10")]
    assert world.alerts == []


def resting(world, quantity=10, **more):
    """The strategy bought 10 and its own SELL of ``quantity`` still waits at the broker."""
    placed(world, "1", "BUY", 10)
    placed(world, "2", "SELL", quantity, filled=False)
    world.rows.append(row("2", "SELL", quantity, status="open", **more))
    world.account["SBIN"] = 10


@pytest.mark.parametrize("how", ["square-off", "alert"])
@pytest.mark.parametrize("status", ["open", "trigger pending", "validation pending"])
def test_a_resting_exit_is_not_sent_again(world, monkeypatch, how, status):
    resting(world)
    world.rows[-1]["order_status"] = status
    square_off() if how == "square-off" else alert(world, monkeypatch, "SELL scan")
    assert orders(world) == []
    assert "waiting" in told(world) and "not opened" not in told(world)


@pytest.mark.parametrize("more", [{}, {"filled_quantity": 0}])
def test_only_what_no_waiting_exit_covers_is_sent(world, more):
    resting(world, quantity=4, **more)
    square_off()
    assert orders(world) == [("SBIN", "SELL", "6")]


def test_a_part_filled_resting_exit_counts_what_still_waits(world):
    resting(world, filled_quantity=3)
    book.apply_fill("2", 3, 100.0, "SELL", mode=book.LIVE, completes_order=False)
    world.account["SBIN"] = 7
    square_off()
    assert orders(world) == []


@pytest.mark.parametrize("status", ["cancelled", "rejected"])
def test_an_exit_that_ended_unfilled_is_sent_again(world, status):
    resting(world, filled_quantity=0)
    world.rows[-1]["order_status"] = status
    square_off()
    assert orders(world) == [("SBIN", "SELL", "10")]


@pytest.mark.parametrize("why", ["order not listed", "order book unreadable"])
def test_an_order_in_unknown_state_is_not_taken_for_unsent(world, why):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    if why == "order not listed":
        world.rows.clear()
    else:
        world.book_readable = False
    square_off()
    assert orders(world) == []
    assert "SBIN" in told(world) and "left open" in told(world)


@pytest.mark.parametrize(
    "state", [("pending", None), ("approved", None), ("approved", "submitting")]
)
def test_an_exit_waiting_in_the_action_center_is_not_queued_again(world, state):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.unsent = [{**SBIN, "strategy": NAME, "action": "SELL", "quantity": "10"}]
    square_off()
    assert orders(world) == []
    assert "Action Center" in told(world)


@pytest.mark.parametrize(
    "answer",
    [
        (
            False,
            "The connection to the broker dropped after the order was sent, so it may "
            "have been placed. Check the order book before placing it again.",
        ),
        (False, "Exit only partly sent: orders for 5 of 10 were accepted (9)."),
        TimeoutError("no answer"),
    ],
)
def test_an_exit_that_may_have_reached_the_broker_is_not_sent_again(world, answer):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.answer = answer
    square_off()
    world.answer = (True, "")
    square_off()
    assert len(world.sent) == 1
    assert "may already be at the broker" in told(world)


def test_a_refused_exit_is_sent_by_the_next_square_off(world):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.answer = (False, "Failed to place order")
    square_off()
    world.answer = (True, "")
    square_off()
    assert len(world.sent) == 2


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
        world.rows.append({**row(orderid, "BUY", 10), "symbol": symbol})

    def place(endpoint, payload, asked=None):
        if payload["symbol"] == "SBIN":
            raise TimeoutError("no reply")
        world.sent.append((endpoint, payload))
        return True, ""

    monkeypatch.setattr(chartink, "_place", place)
    square_off()
    assert orders(world) == [("INFY", "SELL", "10")]
    assert "SBIN 10: the closing order may already be at the broker (no reply)" in told(world)


# Trade D954: the cases D949 did not cover.


def restarted(monkeypatch):
    """What a new process knows: the database, and nothing held in memory."""
    chartink_db.db_session.remove()
    getattr(chartink, "_unconfirmed_exits", {}).clear()
    monkeypatch.setattr(chartink, "smart_order_queue", OwnQueue())
    monkeypatch.setattr(chartink, "_squareoffs_restored", False)
    empty = SimpleNamespace(all=lambda: [])
    monkeypatch.setattr(chartink.ChartinkStrategy, "query", empty)


@pytest.mark.parametrize("how", ["no answer", "died mid-send"])
def test_an_exit_with_no_answer_is_not_sent_again_after_a_restart(world, monkeypatch, how):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    if how == "died mid-send":
        world.answer = SystemExit()  # nothing after the send runs
        with pytest.raises(SystemExit):
            square_off()
    else:
        world.answer = TimeoutError("no answer")
        square_off()
    restarted(monkeypatch)
    world.alerts.clear()
    chartink.restore_squareoff_jobs(any_runtime=True)
    assert "SBIN" in told(world) and "may be at the broker" in told(world)
    world.answer = (True, "")
    world.alerts.clear()
    square_off()
    assert len(world.sent) == 1
    assert "may already be at the broker" in told(world)


def test_an_answered_exit_leaves_no_record_to_report(world, monkeypatch):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    square_off()
    restarted(monkeypatch)
    chartink.restore_squareoff_jobs(any_runtime=True)
    assert world.alerts == []


def test_yesterdays_unanswered_exit_does_not_block_today(world, monkeypatch):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.answer = TimeoutError("no answer")
    monkeypatch.setattr(chartink, "get_exchange_date", lambda: "2026-12-29")
    square_off()
    world.answer = (True, "")
    monkeypatch.setattr(chartink, "get_exchange_date", lambda: "2026-12-30")
    square_off()
    assert len(world.sent) == 2


@pytest.mark.parametrize("broken", ["remember_exit", "exit_is_unconfirmed"])
def test_nothing_is_sent_when_it_cannot_be_recorded_or_checked(world, monkeypatch, broken):
    def fail(*_args):
        raise RuntimeError("database is locked")

    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    monkeypatch.setattr(chartink_db, broken, fail)
    square_off()
    assert orders(world) == []
    assert "SBIN" in told(world) and "database is locked" in told(world)


LEG = {**SBIN, "action": "SELL", "quantity": "10"}


@pytest.mark.parametrize(
    "queued, says",
    [
        ({"orders": [LEG]}, "still waiting"),
        ({**LEG, "quantity": "0", "position_size": "0"}, "smart order"),
        ({**LEG, "splitsize": "5"}, "still waiting"),
        ({**LEG, "unconfirmed": True}, "may already be at the broker"),
    ],
    ids=["basket", "smart", "split", "no answer"],
)
def test_every_kind_of_action_center_order_counts(world, queued, says):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.unsent = [{"strategy": NAME, **queued}]
    square_off()
    assert orders(world) == []
    assert says in told(world)


def test_the_square_off_names_the_resting_stop_it_did_not_cancel(world):
    resting(world, pricetype="SL-M")
    world.rows[-1]["order_status"] = "trigger pending"
    square_off()
    assert orders(world) == []
    assert "2 SL-M" in told(world) and "did not cancel" in told(world)


def test_a_square_off_names_the_hand_stop_it_leaves_resting_and_cancels_nothing(world):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.resting = [row("99", "SELL", 10, "trigger pending", pricetype="SL-M")]

    square_off()

    assert [payload["quantity"] for _, payload in world.sent] == ["10"]  # one close, no cancel
    [alert] = world.alerts
    assert "closed what it opened. Still resting on SBIN: order 99 (SELL 10 SL-M)" in alert.text
    assert alert.subject == "Chartink square-off left orders resting"


def test_a_part_close_names_a_stop_larger_than_what_is_left(world):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 15  # five of it are not the strategy's
    world.gtts = [
        {
            "trigger_id": "g1",
            "symbol": "SBIN",
            "exchange": "NSE",
            "status": "ACTIVE",
            "legs": [{"action": "SELL", "quantity": 15, "product": "MIS"}],
        }
    ]

    square_off()

    [alert] = world.alerts
    assert "GTT g1" in alert.text and "more than the 5 left open" in alert.text


def test_an_exit_that_only_waits_for_approval_names_no_stop(world):
    placed(world, "1", "BUY", 10)
    world.account["SBIN"] = 10
    world.resting = [row("99", "SELL", 10, "trigger pending", pricetype="SL-M")]
    world.answer = (True, "New placeorder order queued for approval")

    square_off()

    assert world.alerts == []  # the position is still open: its stop must not be called a leftover
