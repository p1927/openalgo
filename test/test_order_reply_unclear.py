"""Trade: a lost or unclear reply to an API order is never read as a refusal, so it is not sent again."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from test import test_agent_order_limits
from utils.order_reply import may_be_placed

ROOT = Path(__file__).resolve().parents[1]
toolkit = test_agent_order_limits.toolkit  # the order toolkit fixture

TIMEOUT = {"status": "error", "message": "Request timed out.", "error_type": "timeout_error"}
LOST = {
    "status": "error",
    "message": "HTTP error occurred: disconnected",
    "error_type": "http_error",
}
UNANSWERED = {"status": "error", "message": "HTTP 502: {}", "code": 502, "error_type": "http_error"}
GARBLED = {"status": "error", "message": "Invalid JSON", "error_type": "json_error"}
UNCLEAR = [TIMEOUT, LOST, UNANSWERED, GARBLED, {"status": "error", "outcome_unknown": True}]
CLEAR = [
    {"status": "success", "orderid": "1"},
    {"status": "error", "message": "no margin", "code": 400, "error_type": "http_error"},
    {"status": "error", "message": "refused", "code": 200, "error_type": "api_error"},
    {"status": "error", "message": "no server", "error_type": "connection_error"},
]


@pytest.mark.parametrize("reply", UNCLEAR)
def test_a_reply_that_proves_nothing_may_be_placed(reply):
    assert may_be_placed(reply)


@pytest.mark.parametrize("reply", CLEAR)
def test_an_answer_is_an_answer(reply):
    assert not may_be_placed(reply)


def test_an_unknown_leg_makes_the_batch_unclear():
    assert may_be_placed(
        {"status": "success", "results": [{"split_results": [{"outcome_unknown": True}]}]}
    )


# --- the /python strategy kit ------------------------------------------------------------------


def _kit():
    path = ROOT / ".claude/skills/python-strategy/kit.py"
    spec = importlib.util.spec_from_file_location("strategy_kit_unclear", path)
    kit = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = kit
    spec.loader.exec_module(kit)
    return kit


class Client:
    def __init__(self, reply, status="open"):
        self.reply, self.status, self.sent = reply, status, 0

    def placesmartorder(self, **_):
        self.sent += 1
        return dict(self.reply)

    def orderstatus(self, **_):
        return {"status": "success", "data": {"order_status": self.status, "average_price": 100}}


@pytest.mark.parametrize("reply", UNCLEAR + CLEAR)
def test_the_kit_reads_a_reply_as_openalgo_does(reply):
    assert _kit().unclear(reply) == may_be_placed(reply)


@pytest.mark.parametrize("call", ["entry", "close"])
def test_the_kit_sends_nothing_after_an_unclear_order(call):
    kit, client = _kit(), Client(TIMEOUT)

    def send():
        if call == "entry":
            return kit.smart_order(client, "s", "SBIN", "NSE", "MIS", "BUY", 1, 1, "Entry")
        return kit.flatten(client, "s", "SBIN", "NSE", "MIS", "Exit")

    assert send().status == "unknown"
    assert kit.STOP.is_set()
    send()
    assert client.sent == 1


def test_the_kit_does_not_send_again_while_an_order_is_still_open(monkeypatch):
    kit, client = _kit(), Client({"status": "success", "orderid": "1"})
    monkeypatch.setattr(kit, "FILL_WAIT_SECONDS", 0.01)

    def close():
        return kit.flatten(client, "s", "SBIN", "NSE", "MIS", "Exit")

    assert close().status == "unconfirmed"
    assert close().status == "unconfirmed"
    assert client.sent == 1
    client.status = "rejected"  # it is over, so the exit may be tried again
    close()
    assert client.sent == 2


# --- OpenScript --------------------------------------------------------------------------------


def _openscript(reply):
    from test.test_openscript_pause_and_stop import _Broker, _child_program, _closing_session

    class Lost(_Broker):
        def placeorder(self, **order):
            self.placed.append(order)
            return dict(reply)

    broker = Lost("complete")
    return broker, _closing_session(_child_program(), broker)


@pytest.mark.parametrize("reply", [TIMEOUT, UNANSWERED])
def test_an_openscript_close_with_no_clear_answer_is_not_sent_again(reply):
    broker, session = _openscript(reply)
    assert session.flatten(wait_seconds=1.0) is False
    assert session.flatten(wait_seconds=1.0) is False
    assert len(broker.placed) == 1


@pytest.mark.parametrize("reply", [TIMEOUT, UNANSWERED])
def test_an_openscript_entry_with_no_clear_answer_stops_the_run(reply):
    from types import SimpleNamespace

    broker, session = _openscript(reply)
    session._open, session._orders, session.stopping = set(), {}, False
    intent = SimpleNamespace(
        intent_id=9,
        kind="place",
        side="buy",
        qty=1,
        qty_type="units",
        placement=SimpleNamespace(order_type="market", limit=None, trigger=None, tag=""),
    )
    assert session._route(intent, quantity=1) is False
    assert session.stopping is True


# --- MCP ---------------------------------------------------------------------------------------


def _mcp(monkeypatch):
    monkeypatch.setenv("OPENALGO_MCP_HTTP_BOOT", "1")
    spec = importlib.util.spec_from_file_location("openalgo_mcp_unclear", ROOT / "mcp/mcpserver.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("reply", UNCLEAR)
def test_mcp_says_not_to_retry_an_unclear_order(monkeypatch, reply):
    said = json.loads(_mcp(monkeypatch)._write_result(dict(reply), "placing order"))
    assert said["error"]["retry_safe"] is False


def test_mcp_says_a_queued_order_is_not_placed(monkeypatch):
    queued = {"status": "success", "mode": "semi_auto", "pending_order_id": 7}
    said = json.loads(_mcp(monkeypatch)._write_result(queued, "placing order"))
    assert said["placed"] is False


# --- WhatsApp ----------------------------------------------------------------------------------


@pytest.mark.parametrize("reply", UNCLEAR)
def test_a_lost_close_all_reply_is_not_told_as_an_answer(monkeypatch, reply):
    from services.whatsapp_bot_service import whatsapp_bot_service as bot

    said = []
    client = type("C", (), {"closeposition": lambda self: dict(reply)})()
    monkeypatch.setattr(bot, "_sdk_client", lambda _j: (client, None))
    monkeypatch.setattr(bot, "send_sync", lambda _c, text: said.append(text))
    bot._cmd_closeall(None, None, "chat", "jid", [])
    assert "may have been sent" in said[0]


# --- the bundled examples ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, entry",
    [
        ("examples/python/stoploss_example.py", "place_entry_order"),
        ("examples/python/stoploss_target_example.py", "main"),
        ("examples/python/straddle_with_stops.py", "place_nifty_straddle_with_sl"),
        ("examples/python/emacrossover_strategy_python.py", None),
        ("examples/python/supertrend.py", None),
        ("examples/python/ema_crossover.py", None),
        ("strategies/examples/simple_ema_strategy.py", None),
    ],
)
def test_every_example_stops_on_an_unclear_reply(path, entry):
    import ast

    source = (ROOT / path).read_text()
    name = "stop_if_queued"
    node = next(
        n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == name
    )

    class Bot:
        def halt(self, why):
            return True

    space: dict = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), path, "exec"), space)
    args = (Bot(), dict(TIMEOUT)) if node.args.args[0].arg == "self" else (dict(TIMEOUT),)
    if len(args) == 2:
        assert space[name](*args) is True
    else:
        with pytest.raises(SystemExit):
            space[name](*args)


# --- the agent chat order tool -----------------------------------------------------------------


def _agent_order(toolkit, monkeypatch, answer):
    import types

    fake = types.ModuleType("services.place_order_service")
    fake.place_order = lambda **_: answer
    monkeypatch.setitem(sys.modules, "services.place_order_service", fake)
    released = []
    monkeypatch.setattr(toolkit.guard, "release", released.append, raising=False)
    result = toolkit.kit.place_order(
        symbol="SBIN", exchange="NSE", action="BUY", quantity=1, product="MIS"
    )
    return result, released


def test_the_agent_is_not_told_an_unanswered_order_was_refused(toolkit, monkeypatch):
    answer = (False, {"status": "error", "message": "no answer"}, 502)
    result, released = _agent_order(toolkit, monkeypatch, answer)
    assert result["status"] == "unknown" and result["retry"] is False
    assert released == []  # the duplicate window still refuses an immediate resend


def test_the_agent_is_told_a_queued_order_is_not_placed(toolkit, monkeypatch):
    answer = (True, {"status": "success", "mode": "semi_auto", "pending_order_id": 7}, 200)
    result, _released = _agent_order(toolkit, monkeypatch, answer)
    assert result["status"] == "queued" and result["ok"] is False


def test_a_refused_agent_order_still_reads_as_refused(toolkit, monkeypatch):
    answer = (False, {"status": "error", "message": "no margin"}, 400)
    result, released = _agent_order(toolkit, monkeypatch, answer)
    assert result["status"] == "error" and len(released) == 1
