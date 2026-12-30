"""Trade D989: the script exits D988 could not see. Accepted then rejected or left unfilled, a
failed cancel, a request that never reached the server, and a failed OpenScript Stop close.
Fakes only; nothing is sent to a broker."""

import importlib.util
import logging
from pathlib import Path

import pytest
from flask import Flask

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api
import restx_api.cancel_order as cancel_order_api
import restx_api.place_order as place_order_api
from services import openscript_commands as commands
from services import openscript_runner_service as runner
from services import unprotected_alert as alert

SYMBOL = "NIFTY28MAY2624000CE"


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


def _position(quantity, symbol=SYMBOL):
    return {"symbol": symbol, "exchange": "NFO", "product": "NRML", "quantity": quantity}


def _book_row(status, orderid="1", **more):
    return {
        "orderid": orderid,
        "order_status": status,
        "symbol": SYMBOL,
        "action": "SELL",
        "quantity": 75,
        **more,
    }


@pytest.fixture
def world(monkeypatch):
    state = {"book": [_position(75)], "orders": [], "sent": [], "now": 1000.0}

    def read(name):
        def inner(api_key):
            if state[name] is None:
                raise ValueError("unread")
            return state[name]

        return inner

    monkeypatch.setattr(alert, "_book", read("book"))
    monkeypatch.setattr(alert, "_orders", read("orders"))
    monkeypatch.setattr(alert, "_now", lambda: state["now"])
    monkeypatch.setattr(alert, "verify_api_key", lambda key: "trader")
    monkeypatch.setattr(alert, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(alert, "_later", lambda job, *args: job(*args))
    monkeypatch.setattr(alert, "_start_sweeper", lambda: None)
    monkeypatch.setattr(alert, "_told", set())
    monkeypatch.setattr(alert, "_watched", {})
    monkeypatch.setattr(alert, "_log_offsets", {})
    monkeypatch.setattr(alert.bus, "publish", state["sent"].append)
    return state


def _accept(body=None, path="placeorder", reply=None):
    alert.watch_reply(path, body or _order(), reply or {"status": "success", "orderid": "1"})


def _after(world, seconds=61):
    world["now"] += seconds
    alert.sweep()


def _texts(world):
    return [event.text for event in world["sent"]]


# --- accepted, then rejected or left unfilled ---


def test_an_accepted_exit_the_broker_then_rejects_is_told(monkeypatch, world):
    monkeypatch.setattr(
        place_order_api,
        "place_order",
        lambda **kw: (True, {"status": "success", "orderid": "1"}, 200),
    )
    app = Flask(__name__)
    app.register_blueprint(restx_api.api_v1_bp)
    assert app.test_client().post("/api/v1/placeorder", json=_order()).status_code == 200
    world["orders"] = [_book_row("rejected", rejection_reason="price band")]
    _after(world)
    _after(world)
    (text,) = _texts(world)
    assert SYMBOL in text and "rejected" in text and "price band" in text


def test_a_rejected_entry_rings_nobody(world):
    world["book"] = []
    _accept(_order("BUY"))
    world["orders"] = [_book_row("rejected", action="BUY")]
    _after(world)
    assert not world["sent"]


def test_a_market_exit_left_unfilled_is_told_only_after_its_age(world):
    _accept()
    world["orders"] = [_book_row("open")]
    _after(world, 10)
    assert not world["sent"]
    _after(world, 55)
    (text,) = _texts(world)
    assert "not filled" in text


@pytest.mark.parametrize(
    "pricetype, status", [("LIMIT", "open"), ("SL-M", "trigger pending"), ("MARKET", "complete")]
)
def test_a_resting_or_filled_order_rings_nobody(world, pricetype, status):
    _accept(_order(pricetype=pricetype))
    world["orders"] = [_book_row(status)]
    for _ in range(5):
        _after(world)
    assert not world["sent"]


@pytest.mark.parametrize("pricetype", ["SL", "SL-M"])
def test_a_triggered_stop_left_unfilled_is_told(world, pricetype):
    _accept(_order(pricetype=pricetype))
    world["orders"] = [_book_row("trigger pending")]
    _after(world)
    world["orders"] = [_book_row("open")]  # triggered
    _after(world)
    assert not world["sent"]  # just seen triggered
    _after(world)
    assert len(world["sent"]) == 1


def test_a_resting_exit_limit_later_rejected_is_told(world):
    _accept(_order(pricetype="LIMIT"))
    world["orders"] = [_book_row("open")]
    _after(world)
    world["orders"] = [_book_row("rejected")]
    _after(world)
    assert len(world["sent"]) == 1


def test_an_order_that_cannot_be_read_is_told_after_a_few_tries(world):
    _accept()
    world["orders"] = None
    for _ in range(6):
        _after(world)
    (text,) = _texts(world)
    assert "could not be confirmed" in text


def test_close_all_that_leaves_a_position_open_is_told(world):
    _accept({"apikey": "k", "strategy": "Straddle"}, "closeposition", {"status": "success"})
    _after(world)
    (text,) = _texts(world)
    assert SYMBOL in text


def test_close_all_that_closed_everything_is_quiet(world):
    _accept({"apikey": "k", "strategy": "Straddle"}, "closeposition", {"status": "success"})
    world["book"] = [_position(0), _position(75, "OTHER")]  # OTHER was opened afterwards
    _after(world)
    assert not world["sent"]


# --- failed cancel ---


def _cancel(path="cancelorder", reply=None, status=400, **body):
    reply = reply or {"status": "error", "message": "broker said no"}
    alert.judge_cancel(path, {"apikey": "k", "strategy": "Straddle", **body}, reply, status)


def test_a_failed_cancel_of_a_resting_order_is_told(monkeypatch, world):
    monkeypatch.setattr(
        cancel_order_api,
        "cancel_order",
        lambda **kw: (False, {"status": "error", "message": "broker said no"}, 400),
    )
    world["orders"] = [_book_row("trigger pending")]
    app = Flask(__name__)
    app.register_blueprint(restx_api.api_v1_bp)
    body = {"apikey": "k", "strategy": "Straddle", "orderid": "1"}
    assert app.test_client().post("/api/v1/cancelorder", json=body).status_code == 400
    (text,) = _texts(world)
    assert SYMBOL in text and "broker said no" in text and "can still fill" in text


@pytest.mark.parametrize("rows", [[_book_row("complete")], [_book_row("cancelled")], []])
def test_a_failed_cancel_of_an_order_that_is_over_is_quiet(world, rows):
    world["orders"] = rows
    _cancel(orderid="1")
    assert not world["sent"]


def test_a_partly_failed_cancel_all_names_what_still_rests(world):
    world["orders"] = [_book_row("cancelled", "1"), _book_row("open", "2")]
    _cancel(
        "cancelallorder",
        {"status": "error", "failed_cancellations": ["2"], "canceled_orders": ["1"]},
        500,
    )
    (text,) = _texts(world)
    assert "order 2" in text and "order 1" not in text


def test_a_failed_cancel_all_with_an_unreadable_book_is_told(world):
    world["orders"] = None
    _cancel("cancelallorder")
    assert "may still be resting" in _texts(world)[0]


def test_a_successful_cancel_all_is_quiet(world):
    world["orders"] = [_book_row("open")]
    _cancel("cancelallorder", {"status": "success", "failed_cancellations": []}, 200)
    assert not world["sent"]


def test_a_failed_gtt_cancel_is_told(world):
    _cancel("cancelgttorder", trigger_id="77")
    assert "77" in _texts(world)[0]


def test_a_failed_flow_cancel_node_is_told(world):
    from services.flow_executor_service import NodeExecutor

    class Client:
        api_key = "k"

        def cancel_order(self, order_id):
            return {"status": "error", "message": "broker said no"}

    executor = NodeExecutor.__new__(NodeExecutor)
    executor.client = Client()
    executor.context = type("C", (), {"interpolate": staticmethod(lambda s: s)})()
    executor.log = lambda *a, **k: None
    world["orders"] = [_book_row("open")]
    executor.execute_cancel_order({"orderId": "1"})
    assert len(world["sent"]) == 1


# --- a request that never reached the server ---


def test_a_marked_log_line_is_told_and_read_once(world, tmp_path):
    log = tmp_path / "s.log"
    log.write_text("starting\n")
    alert.scan_log("trader", "Straddle", log)
    assert not world["sent"]
    with log.open("a") as handle:
        handle.write(f"2026 {alert.UNSENT} {SYMBOL}: the Exit order got no answer\n")
        handle.write(f"half a line {alert.UNSENT} OTHER: ")  # not finished yet
    alert.scan_log("trader", "Straddle", log)
    alert._told.clear()
    alert.scan_log("trader", "Straddle", log)
    (text,) = _texts(world)
    assert SYMBOL in text and "OTHER" not in text


def _kit():
    path = Path(__file__).parent.parent / ".claude/skills/python-strategy/kit.py"
    spec = importlib.util.spec_from_file_location("kit_unsent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "reply, marked",
    [
        ({"status": "error", "error_type": "connection_error", "message": "refused"}, True),
        ({"status": "error", "error_type": "timeout_error", "message": "slow"}, True),
        ({"status": "error", "message": "margin", "code": 400}, False),  # the server saw it
    ],
)
def test_the_kit_marks_an_exit_the_server_never_answered(caplog, reply, marked):
    kit = _kit()

    class Client:
        def placesmartorder(self, **order):
            return reply

    with caplog.at_level(logging.ERROR, logger="strategy"):
        kit.flatten(Client(), "s", SYMBOL, "NFO", "NRML", "Exit")
    assert (alert.UNSENT in caplog.text) is marked


# --- OpenScript Stop close ---


class _Child:
    pid = 4242

    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code

    def send_signal(self, number):
        self.code = 0

    terminate = kill = lambda self: self.send_signal(None)


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "COMMAND_FILE", tmp_path / "commands.json")
    monkeypatch.setattr(runner, "RUNNING_RUNS", {})
    monkeypatch.setattr(runner, "STOPPING_RUNS", set())
    monkeypatch.setattr(runner, "CLOSE_SECONDS", 0.2)
    monkeypatch.setattr(runner, "CLOSE_LOOK", 0.05)
    monkeypatch.setattr(runner, "mark_stopped", lambda one: None)
    log = tmp_path / "run.log"
    log.write_text("The closing order was not sent. The platform now sends to live.\n")
    child = _Child()
    runner.RUNNING_RUNS["turn"] = {
        "process": child,
        "pid": child.pid,
        "script": "turn.oscript",
        "user_id": "trader",
        "log_file": str(log),
    }
    return child


def test_a_stop_close_that_fails_is_told_with_why(world, run):
    ok, _ = runner.stop_run("turn", close=True)
    assert not ok
    (text,) = _texts(world)
    assert "did not close" in text and "now sends to live" in text


def test_a_pause_rings_nobody(world, run):
    runner.stop_run("turn")
    assert not world["sent"]


def test_an_openscript_exit_with_no_answer_is_marked(capsys):
    from openscript_host.openscript_runner import _say_unsent

    _say_unsent({"status": "error", "error_type": "connection_error", "message": "x"}, SYMBOL)
    assert alert.UNSENT in capsys.readouterr().out
    _say_unsent({"status": "error", "message": "margin", "code": 400}, SYMBOL)
    assert not capsys.readouterr().out


def test_the_reaper_reads_todays_strategy_logs(monkeypatch, world, tmp_path):
    from blueprints import python_strategy as host

    stamp = host.get_ist_time().strftime("%Y%m%d")
    (tmp_path / f"s1_{stamp}_090000_IST.log").write_text(f"{alert.UNSENT} {SYMBOL}: no answer\n")
    monkeypatch.setattr(host, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(
        host, "snapshot_strategy_configs", lambda: [("s1", {"user_id": "trader", "name": "Ema"})]
    )
    host._scan_strategy_logs()
    (event,) = world["sent"]
    assert event.bot == "Ema"
