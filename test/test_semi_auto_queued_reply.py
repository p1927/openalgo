"""Trade D842: an order queued for approval is never read as placed, and never queued again."""

import importlib.util
import runpy
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
QUEUED = {"status": "success", "mode": "semi_auto", "pending_order_id": 7}


class Queued:
    """The SDK client of a Semi-Auto account: every order is held for approval."""

    held = "0"

    def __init__(self, **_):
        self.sent = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            if name == "openposition":
                return {"status": "success", "quantity": self.held}
            if "order" in name and name != "orderstatus":
                self.sent.append(name)
                return dict(QUEUED)
            return {"status": "error", "message": "no book"}

        return call


# --- the /python strategy kit ------------------------------------------------------------------


def _kit():
    path = ROOT / ".claude/skills/python-strategy/kit.py"
    spec = importlib.util.spec_from_file_location("strategy_kit_under_test", path)
    kit = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = kit
    spec.loader.exec_module(kit)
    return kit


@pytest.mark.parametrize("call", ["entry", "close"])
def test_the_kit_stops_on_a_queued_order_and_sends_nothing_more(call):
    kit, client = _kit(), Queued()

    def send():
        if call == "entry":
            return kit.smart_order(client, "s", "SBIN", "NSE", "MIS", "BUY", 1, 1, "Entry")
        return kit.flatten(client, "s", "SBIN", "NSE", "MIS", "Exit")

    assert send().status == "queued"  # not "matched": nothing is done at the broker
    assert kit.STOP.is_set()
    assert send().status == "queued"  # the close on stop, or a later bar
    assert client.sent == ["placesmartorder"]


# --- the bundled example strategies ------------------------------------------------------------

LOOPS = [
    "strategies/examples/simple_ema_strategy.py",
    "examples/python/ema_crossover.py",
    "examples/python/supertrend.py",
]


class KeptRunning(BaseException):
    pass


def _load(monkeypatch, path):
    client = Queued()
    sdk = types.ModuleType("openalgo")
    sdk.api = lambda **_: client
    monkeypatch.setitem(sys.modules, "openalgo", sdk)
    monkeypatch.setenv("OPENALGO_API_KEY", "fake")
    naps = []

    def nap(_seconds):
        naps.append(1)
        if len(naps) > 20:
            raise KeptRunning("the script kept running")

    # The script's own ``import time`` gets a copy with this sleep; other threads keep the real one.
    clock = types.ModuleType("time")
    clock.__dict__.update(time.__dict__, sleep=nap)
    monkeypatch.setitem(sys.modules, "time", clock)
    return runpy.run_path(str(ROOT / path), run_name="example"), client


@pytest.mark.parametrize("path", LOOPS)
def test_a_looping_example_stops_at_its_first_queued_order(monkeypatch, path):
    import pandas as pd

    script, client = _load(monkeypatch, path)
    loop = script.get("ema_strategy") or script["supertrend_strategy"]
    index = range(30)
    close = pd.Series(100.0, index=index)
    frame = pd.DataFrame({"open": close, "high": close, "low": close, "close": close})
    client.history = lambda **_: frame
    # A buy signal on the closed bar: false, then true.
    trend = pd.Series([False] * 28 + [True, True], index=index)
    signals = pd.DataFrame(
        {
            "EMA_Fast": close,
            "EMA_Slow": close,
            "Crossover": trend,
            "Crossunder": ~trend,
            "Supertrend": trend,
            "Final_Lowerband": close,
            "Final_Upperband": close,
        }
    )
    for name in ("calculate_ema_signals", "Supertrend"):
        if name in loop.__globals__:
            loop.__globals__[name] = lambda *a: signals

    with pytest.raises(SystemExit, match="approval"):
        loop()
    assert client.sent == ["placesmartorder"]


def test_the_ema_bot_keeps_no_position_and_sends_nothing_after_a_queued_order(monkeypatch):
    script, client = _load(monkeypatch, "examples/python/emacrossover_strategy_python.py")
    bot = script["ConfigurableEMABot"]()
    bot.place_entry_order("BUY")
    assert bot.position is None and bot.stop_event.is_set()
    bot.place_entry_order("BUY")  # the next signal check
    assert client.sent == ["placeorder"]

    bot.stop_event.clear()
    bot.held_for_approval = False
    client.held = "100"
    bot.position, bot.entry_price, client.sent = "BUY", 100.0, []
    bot.place_exit_order("Stoploss")
    bot.place_exit_order("Stoploss")  # the next tick
    assert bot.position == "BUY"  # not closed until the trader approves
    assert client.sent == ["placeorder"]


@pytest.mark.parametrize(
    "path, entry",
    [
        ("examples/python/stoploss_example.py", "place_entry_order"),
        ("examples/python/stoploss_target_example.py", "main"),
        ("examples/python/straddle_with_stops.py", "place_nifty_straddle_with_sl"),
    ],
)
def test_a_one_shot_example_stops_at_a_queued_entry(monkeypatch, capsys, path, entry):
    script, client = _load(monkeypatch, path)
    with pytest.raises(SystemExit, match="approval"):
        script[entry]()
    assert len(client.sent) == 1
    assert "placed successfully" not in capsys.readouterr().out.lower()


@pytest.mark.parametrize(
    "path, function, args",
    [
        ("examples/python/stoploss_example.py", "send_exit_order", ()),
        ("examples/python/stoploss_target_example.py", "exit_position", ("stop",)),
        ("examples/python/straddle_with_stops.py", "place_stoploss_order", ("X", 10.0, 75)),
    ],
)
def test_a_queued_exit_is_not_reported_as_sent_done(monkeypatch, path, function, args):
    script, client = _load(monkeypatch, path)
    client.held = "100"  # something to close
    script[function].__globals__["client"] = client
    with pytest.raises(SystemExit, match="approval"):
        script[function](*args)
    assert len(client.sent) == 1


# --- Flow --------------------------------------------------------------------------------------


@pytest.fixture
def semi_auto(monkeypatch):
    """A Semi-Auto account with the real Action Center queue; nothing reaches a broker."""
    import services.flow_executor_service as flow
    import services.flow_workflow_validator as validator
    import services.order_router_service as router
    from database import action_center_db
    from database.auth_db import init_db as auth_init
    from database.order_mode import OrderMode
    from database.settings_db import init_db, set_analyze_mode

    init_db()
    auth_init()
    action_center_db.init_db()
    set_analyze_mode(False)
    action_center_db.PendingOrder.query.delete()
    action_center_db.db_session.commit()
    monkeypatch.setattr(router, "order_mode_for_api_key", lambda _k: OrderMode.SEMI_AUTO)
    monkeypatch.setattr(router, "verify_api_key", lambda _k: "u1")
    monkeypatch.setattr(router, "_ping_approval", lambda *a, **k: None)
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a, **k: None)
    monkeypatch.setattr(flow, "create_execution", lambda *a, **k: SimpleNamespace(id=1))
    errors: list = []
    real = flow.execute_node_chain

    def spy(*args, **kwargs):
        real(*args, **kwargs)
        errors[:] = args[4].errors

    monkeypatch.setattr(flow, "execute_node_chain", spy)
    monkeypatch.setattr(flow, "update_execution_status", lambda *a, **k: None)
    monkeypatch.setattr(validator, "validate_workflow", lambda *a, **k: [])

    def run(*nodes, edges=None):
        ids = ["s", *[n["id"] for n in nodes]]
        edges = edges or list(zip(ids, ids[1:], strict=False))
        workflow = SimpleNamespace(
            name="wf",
            nodes=[{"id": "s", "type": "start", "data": {}}, *nodes],
            edges=[
                {"source": a, "target": b, "sourceHandle": h[0] if h else None}
                for a, b, *h in edges
            ],
        )
        monkeypatch.setattr(flow, "get_workflow", lambda _id: workflow)
        return flow._execute_workflow_locked(1, api_key="k")

    def waiting():
        return action_center_db.PendingOrder.query.filter_by(status="pending").count()

    return SimpleNamespace(run=run, waiting=waiting, db=action_center_db, errors=errors)


def _order(node_id, **data):
    base = {"symbol": "SBIN", "exchange": "NSE", "action": "BUY", "quantity": 1, "product": "MIS"}
    return {"id": node_id, "type": "placeOrder", "data": {**base, **data}}


def test_a_queued_flow_order_is_not_placed_and_nothing_wired_after_it_runs(semi_auto):
    stop = _order("b", action="SELL", priceType="SL-M", triggerPrice=90)
    result = semi_auto.run(_order("a"), stop)
    assert result["status"] == "error"
    assert "approval" in result["message"]
    assert semi_auto.waiting() == 1  # the entry; no stop sized from an order not placed
    assert result["orders_sent"] is True  # a resent alert must not queue it again


def test_approve_all_does_not_send_a_later_runs_repeat_with_the_first(semi_auto):
    """The next run queues again (D849 blocks nothing by content), but one click sends one."""
    semi_auto.run(_order("a"))
    semi_auto.run(_order("a"))
    first, later = semi_auto.db.PendingOrder.query.order_by(semi_auto.db.PendingOrder.id).all()
    assert semi_auto.db.find_earlier_twin(later) == first.id


# --- Trade D851: the later entry legs of a queued chain are queued too ----------------------


def _queued(semi_auto):
    import json

    rows = semi_auto.db.PendingOrder.query.order_by(semi_auto.db.PendingOrder.id).all()
    return [json.loads(row.order_data) for row in rows]


def _leg(node_id, symbol, action, **data):
    return _order(node_id, symbol=symbol, exchange="NFO", action=action, product="NRML", **data)


SHORT, HEDGE = "NIFTY28JAN2725000CE", "NIFTY28JAN2725500CE"


def test_a_hedge_behind_a_queued_short_is_queued_too(semi_auto):
    """Alone, the queued short would be approved uncovered; with both, D714 buys first."""
    alert = {"id": "t", "type": "telegramAlert", "data": {"username": "u", "message": "filled"}}
    wait = {"id": "d", "type": "delay", "data": {"delayValue": 600, "delayUnit": "seconds"}}
    result = semi_auto.run(_leg("a", SHORT, "SELL"), wait, alert, _leg("b", HEDGE, "BUY"))
    assert [(o["symbol"], o["action"]) for o in _queued(semi_auto)] == [
        (HEDGE, "BUY"),
        (SHORT, "SELL"),
    ]
    assert result["status"] == "error"
    assert "not placed" in result["message"].lower()
    assert [e["node"] for e in semi_auto.errors] == ["a"]  # the alert never ran


def test_stops_and_exits_of_a_queued_entry_are_not_queued(semi_auto):
    semi_auto.run(
        _leg("a", HEDGE, "BUY"),
        _leg("b", HEDGE, "SELL", priceType="SL-M", triggerPrice=5),
        _leg("c", HEDGE, "SELL", priceType="LIMIT", price=90),
        _leg("e", SHORT, "SELL"),
    )
    assert [(o["symbol"], o["action"]) for o in _queued(semi_auto)] == [
        (HEDGE, "BUY"),
        (SHORT, "SELL"),
    ]


def test_a_hedge_behind_a_condition_leaves_no_short_to_approve(semi_auto):
    check = {"id": "g", "type": "timeWindow", "data": {}}
    result = semi_auto.run(_leg("a", SHORT, "SELL"), check, _leg("b", HEDGE, "BUY"))
    assert semi_auto.waiting() == 0
    assert "b" in result["message"] and "NOT queued" in result["message"]
    assert result["orders_sent"] is False


def test_no_later_leg_is_sent_once_the_account_leaves_semi_auto(semi_auto, monkeypatch):
    import services.order_router_service as router
    from database.order_mode import OrderMode

    modes = iter([OrderMode.SEMI_AUTO])  # the first order reads it, then it is Auto
    monkeypatch.setattr(router, "order_mode_for_api_key", lambda _k: next(modes, OrderMode.AUTO))
    result = semi_auto.run(_leg("a", HEDGE, "BUY"), _leg("b", SHORT, "SELL"))
    assert semi_auto.waiting() == 1
    assert "NOT queued" in result["message"]


def test_a_later_basket_queues_its_entry_legs_only(semi_auto):
    row = {"exchange": "NFO", "quantity": 1, "product": "NRML", "pricetype": "MARKET"}
    legs = [
        {**row, "symbol": HEDGE, "action": "BUY"},
        {**row, "symbol": SHORT, "action": "BUY", "pricetype": "SL-M", "triggerprice": 90},
    ]
    basket = {"id": "b", "type": "basketOrder", "data": {"orders": legs, "product": "NRML"}}
    semi_auto.run(_leg("a", SHORT, "SELL"), basket)
    later = _queued(semi_auto)[0]
    assert [(o["symbol"], o["action"]) for o in later["orders"]] == [(HEDGE, "BUY")]


# --- no short is approvable without its hedge ------------------------------------------------

# Always true: a clock-based gate would take the other side outside market hours.
GATE = {
    "id": "g",
    "type": "varCondition",
    "data": {"leftValue": "1", "operator": "==", "rightValue": "1"},
}


@pytest.mark.parametrize(
    "side, queued",
    [
        ("no", []),  # the hedge never runs, so the short is not queued
        ("yes", [(HEDGE, "BUY"), (SHORT, "SELL")]),  # it runs: queued first, then the short
    ],
)
def test_a_hedge_in_a_sibling_branch_behind_a_condition_holds_the_short(semi_auto, side, queued):
    nodes = (_leg("a", SHORT, "SELL"), GATE, _leg("b", HEDGE, "BUY"))
    semi_auto.run(*nodes, edges=[("s", "a"), ("s", "g"), ("g", "b", side)])
    assert [(o["symbol"], o["action"]) for o in _queued(semi_auto)] == queued


def test_a_buy_on_the_other_side_of_the_condition_is_not_the_shorts_hedge(semi_auto):
    nodes = (GATE, _leg("a", SHORT, "SELL"), _leg("b", HEDGE, "BUY"))
    semi_auto.run(*nodes, edges=[("s", "g"), ("g", "a", "yes"), ("g", "b", "no")])
    assert [o["symbol"] for o in _queued(semi_auto)] == [SHORT]


def test_a_hedge_that_cannot_be_queued_holds_the_short(semi_auto):
    hedge = _leg("b", "{{nothing.symbol}}", "BUY")
    result = semi_auto.run(_leg("a", SHORT, "SELL"), hedge)
    assert semi_auto.waiting() == 0
    assert "NOT queued" in result["message"]


def test_buying_the_short_back_later_is_not_a_hedge(semi_auto):
    semi_auto.run(_leg("a", SHORT, "SELL"), GATE, _leg("b", SHORT, "BUY"))
    assert [o["action"] for o in _queued(semi_auto)] == ["SELL"]


def test_selling_a_held_long_is_queued_whatever_follows(semi_auto, monkeypatch):
    import database.auth_db as auth_db
    import services.reduce_only_service as reduce_only

    held = [{"symbol": HEDGE, "exchange": "NFO", "product": "NRML", "quantity": 1}]
    monkeypatch.setattr(auth_db, "get_auth_token_broker", lambda *a, **k: ("t", "fake"))
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: held)
    semi_auto.run(_leg("a", HEDGE, "SELL"), GATE, _leg("b", SHORT, "BUY"))
    assert [o["action"] for o in _queued(semi_auto)] == ["SELL"]


def test_an_exit_by_the_literal_symbol_of_a_queued_option_is_not_queued(semi_auto, monkeypatch):
    import services.flow_executor_service as flow
    import services.flow_openalgo_client as client

    found = {"status": "success", "symbol": HEDGE, "exchange": "NFO"}
    monkeypatch.setattr(flow.NodeExecutor, "_resolve_lot_size", lambda *a: 75)
    monkeypatch.setattr(client.FlowOpenAlgoClient, "optionsymbol", lambda *a, **k: found)
    option = {
        "id": "a",
        "type": "optionsOrder",
        "data": {"underlying": "NIFTY", "expiryDate": "28JAN27", "offset": "ATM", "action": "BUY"},
    }
    semi_auto.run(option, _leg("b", HEDGE, "SELL", priceType="LIMIT", price=90))
    assert semi_auto.waiting() == 1


def test_a_hedge_dropped_for_want_of_a_contract_holds_the_short(semi_auto, monkeypatch):
    """An option whose symbol cannot be told: a later buy may be its exit, or its hedge."""
    import services.flow_executor_service as flow
    import services.flow_openalgo_client as client

    lost = {"status": "error", "message": "no quote"}
    monkeypatch.setattr(flow.NodeExecutor, "_resolve_lot_size", lambda *a: 75)
    monkeypatch.setattr(client.FlowOpenAlgoClient, "optionsymbol", lambda *a, **k: lost)
    option = {
        "id": "a",
        "type": "optionsOrder",
        "data": {"underlying": "NIFTY", "expiryDate": "28JAN27", "offset": "ATM", "action": "SELL"},
    }
    semi_auto.run(option, _leg("b", HEDGE, "BUY"))
    assert semi_auto.waiting() == 0


def test_two_sells_cannot_both_be_the_exit_of_one_long(semi_auto, monkeypatch):
    import database.auth_db as auth_db
    import services.reduce_only_service as reduce_only

    held = [{"symbol": HEDGE, "exchange": "NFO", "product": "NRML", "quantity": 1}]
    monkeypatch.setattr(auth_db, "get_auth_token_broker", lambda *a, **k: ("t", "fake"))
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: held)
    semi_auto.run(_leg("a", HEDGE, "SELL"), _leg("b", HEDGE, "SELL"), GATE, _leg("c", SHORT, "BUY"))
    assert semi_auto.waiting() == 1


# --- Trade D856: a hedge rejected before the run queued its short -------------------------------


def _reject_buys(semi_auto, monkeypatch, positions):
    """The trader rejects each queued BUY at once, while the run is still going."""
    import services.order_router_service as router
    import services.pending_order_hedge as hedge
    import services.reduce_only_service as reduce_only

    def reject(user_id, order_id, data, api_type):
        if data.get("action") == "BUY":
            assert semi_auto.db.reject_pending_order(order_id, "no", user_id, user_id)

    def read(*_):
        if positions is None:
            raise RuntimeError("unread")
        return positions

    monkeypatch.setattr(router, "_ping_approval", reject)
    monkeypatch.setattr(hedge, "_venue", lambda data, user: ("k", "t", "fake", False))
    monkeypatch.setattr(reduce_only, "_positions", read)


@pytest.mark.parametrize("positions", [[], None], ids=["flat", "unread"])
def test_a_short_is_not_queued_once_its_hedge_was_rejected(semi_auto, monkeypatch, positions):
    _reject_buys(semi_auto, monkeypatch, positions)
    result = semi_auto.run(_leg("a", HEDGE, "BUY"), _leg("b", SHORT, "SELL"))
    assert semi_auto.waiting() == 0
    assert "NOT queued" in result["message"] and "rejected" in result["message"]


def test_a_sell_the_positions_cover_is_queued_after_a_rejected_buy(semi_auto, monkeypatch):
    held = [{"symbol": HEDGE, "exchange": "NFO", "product": "NRML", "quantity": 1}]
    _reject_buys(semi_auto, monkeypatch, held)
    semi_auto.run(_leg("a", HEDGE, "BUY"), _leg("b", SHORT, "SELL"))
    assert [o["action"] for o in _queued(semi_auto)] == ["BUY", "SELL"]
    assert semi_auto.waiting() == 1


def test_a_buy_rejected_before_the_run_does_not_hold_its_short(semi_auto, monkeypatch):
    _reject_buys(semi_auto, monkeypatch, [])
    semi_auto.run(_leg("a", HEDGE, "BUY"))
    semi_auto.run(_leg("b", SHORT, "SELL"))
    assert [o["action"] for o in _queued(semi_auto)] == ["BUY", "SELL"]
    assert semi_auto.waiting() == 1
