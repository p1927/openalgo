"""Trade D981, scripts: a script's refused, failed or unknown exit, and a strategy that dies holding a
position, reach the "Needs you" alert. Fakes only; nothing is sent to a broker."""

import subprocess
import sys

import pytest
from flask import Flask

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api
import restx_api.place_order as place_order_api
from services import unprotected_alert as alert

SYMBOL = "NIFTY28MAY2624000CE"


def _row(quantity, symbol=SYMBOL, exchange="NFO", product="NRML"):
    return {"symbol": symbol, "exchange": exchange, "product": product, "quantity": quantity}


def _order(action="SELL", **more):
    return {
        "apikey": "k",
        "strategy": "Straddle",
        "symbol": SYMBOL,
        "exchange": "NFO",
        "product": "NRML",
        "action": action,
        "quantity": 75,
        "pricetype": "MARKET",
        **more,
    }


@pytest.fixture
def world(monkeypatch):
    """A position book the test sets (None cannot be read), and every alert published."""
    state = {"book": [_row(75)], "sent": []}

    def book(api_key):
        if state["book"] is None:
            raise ValueError("unread")
        return state["book"]

    monkeypatch.setattr(alert, "_book", book)
    monkeypatch.setattr(alert, "verify_api_key", lambda key: "trader")
    monkeypatch.setattr(alert, "_later", lambda job, *args: job(*args))
    monkeypatch.setattr(alert, "_told", set())
    monkeypatch.setattr(alert.bus, "publish", state["sent"].append)
    return state


REFUSED = {"status": "error", "message": "margin shortfall"}


def _judge(endpoint, body, reply=REFUSED, status=400):
    alert.judge_reply(endpoint, body, reply, status)


def test_a_refused_exit_through_the_order_api_is_told_once_a_day(monkeypatch, world):
    monkeypatch.setattr(place_order_api, "place_order", lambda **kw: (False, dict(REFUSED), 400))
    app = Flask(__name__)
    app.register_blueprint(restx_api.api_v1_bp)
    client = app.test_client()
    for _ in range(2):
        reply = client.post("/api/v1/placeorder", json=_order())
        assert reply.status_code == 400 and reply.get_json() == REFUSED  # the reply is untouched
    (event,) = world["sent"]
    assert event.topic == "agent.needs_you" and event.username == "trader"
    assert event.bot == "Straddle" and event.kind == "failed"
    assert SYMBOL in event.text and "margin shortfall" in event.text


def test_another_symbol_is_not_hidden(world):
    other = SYMBOL.replace("CE", "PE")
    world["book"] = [_row(75), _row(75, other)]
    _judge("placeorder", _order())
    _judge("placeorder", _order(symbol=other))
    assert len(world["sent"]) == 2


@pytest.mark.parametrize(
    "body, held",
    [
        (_order("BUY"), 75),  # adds to a long
        (_order("SELL"), 0),  # opens a short
        (_order("SELL"), -75),
        (_order("BUY"), 0),
    ],
)
def test_a_refused_entry_rings_nobody(world, body, held):
    world["book"] = [_row(held)]
    _judge("placeorder", body)
    assert world["sent"] == []


@pytest.mark.parametrize(
    "endpoint, body",
    [
        ("placeorder", _order("BUY", pricetype="SL-M")),  # the stop of a short
        ("modifyorder", _order("BUY", pricetype="SL")),
        ("placegttorder", _order("BUY")),
        ("placesmartorder", _order("BUY", position_size=0, quantity=0)),
        ("closeposition", {"apikey": "k", "strategy": "Straddle"}),
    ],
)
def test_every_way_of_exiting_is_covered(world, endpoint, body):
    world["book"] = [_row(-75)]
    _judge(endpoint, body)
    assert len(world["sent"]) == 1


def test_a_delivery_sale_is_an_exit_though_no_position_shows_it(world):
    world["book"] = []
    _judge("placeorder", _order(exchange="NSE", symbol="SBIN", product="CNC"))
    assert len(world["sent"]) == 1


@pytest.mark.parametrize(
    "reply, status",
    [
        ({"status": "error", "message": "lost", "outcome_unknown": True}, 502),
        ({"status": "error", "message": "server error"}, 500),
        (None, 429),
        ({"status": "error", "message": "blocked (semi_auto mode)"}, 403),
    ],
)
def test_failed_and_unknown_outcomes_are_told(world, reply, status):
    _judge("placeorder", _order(), reply, status)
    assert len(world["sent"]) == 1


@pytest.mark.parametrize(
    "reply",
    [
        {"status": "success", "orderid": "1"},
        # Queuing has its own "waits for your approval" alert (order_router_service).
        {"status": "success", "mode": "semi_auto", "pending_order_id": 3},
    ],
)
def test_a_sent_or_queued_order_is_not_told_here(world, reply):
    _judge("placeorder", _order(), reply, 200)
    assert world["sent"] == []


def test_an_unreadable_position_book_says_it_may_be_an_exit(world):
    world["book"] = None
    _judge("placeorder", _order())
    assert "may be an exit" in world["sent"][0].text


def test_an_invalid_key_rings_nobody(monkeypatch, world):
    monkeypatch.setattr(alert, "verify_api_key", lambda key: None)
    _judge("placeorder", _order())
    assert world["sent"] == []


def test_a_failed_leg_of_a_basket_is_told(world):
    body = {
        "apikey": "k",
        "strategy": "Straddle",
        "orders": [_order(), _order(symbol="SBIN", exchange="NSE", product="MIS", action="BUY")],
    }
    reply = {
        "status": "success",
        "results": [
            {"symbol": SYMBOL, "status": "error", "message": "freeze limit"},
            {"symbol": "SBIN", "status": "success", "orderid": "2"},
        ],
    }
    _judge("basketorder", body, reply, 200)
    (event,) = world["sent"]
    assert SYMBOL in event.text and "freeze limit" in event.text and "SBIN" not in event.text


def test_a_failed_option_leg_without_a_symbol_is_matched_by_underlying_and_side(world):
    body = {
        "apikey": "k",
        "strategy": "Straddle",
        "underlying": "NIFTY",
        "exchange": "NSE_INDEX",
        "legs": [{"offset": "ATM", "option_type": "CE", "action": "SELL", "product": "NRML"}],
    }
    _judge("optionsmultiorder", body)
    assert len(world["sent"]) == 1
    world["sent"].clear()
    body["legs"][0]["option_type"] = "PE"  # no put is held
    _judge("optionsmultiorder", body)
    assert world["sent"] == []


def _dead_strategy(monkeypatch, code):
    from blueprints import python_strategy as host

    process = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({code})"])
    process.wait()
    monkeypatch.setattr(host, "RUNNING_STRATEGIES", {"s1": {"process": process, "pid": process.pid}})
    monkeypatch.setattr(host, "STRATEGY_CONFIGS", {"s1": {"name": "Straddle", "user_id": "trader"}})
    monkeypatch.setattr(host, "save_configs", lambda: True)
    monkeypatch.setattr(alert, "_api_key_of", lambda user: "k")
    host.cleanup_dead_processes()


@pytest.mark.parametrize(
    "code, held, told", [(1, 75, 1), (1, 0, 0), (0, 75, 0), (1, None, 1)]
)
def test_a_strategy_that_dies_holding_a_position_is_told(monkeypatch, world, code, held, told):
    world["book"] = None if held is None else [_row(held)]
    _dead_strategy(monkeypatch, code)
    assert len(world["sent"]) == told
    if told:
        assert "Straddle" in world["sent"][0].text


def test_a_dead_openscript_run_holding_a_position_is_told(monkeypatch, world):
    from services import openscript_runner_service as runs

    class Gone:
        def poll(self):
            return 3

    monkeypatch.setattr(alert, "_api_key_of", lambda user: "k")
    monkeypatch.setattr(
        runs, "RUNNING_RUNS", {"r1": {"process": Gone(), "script": "t.oscript", "user_id": "trader"}}
    )
    with runs.PROCESS_LOCK:
        runs._forget_finished_locked()
    (event,) = world["sent"]
    assert "t.oscript" in event.text
