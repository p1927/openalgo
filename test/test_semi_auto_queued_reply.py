"""Trade D842: an order queued for approval is never read as placed, and never queued again."""

import importlib.util
import runpy
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
QUEUED = {"status": "success", "mode": "semi_auto", "pending_order_id": 7}


class Queued:
    """The SDK client of a Semi-Auto account: every order is held for approval."""

    def __init__(self, **_):
        self.sent = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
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

    monkeypatch.setattr("time.sleep", nap)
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
    monkeypatch.setattr(flow, "update_execution_status", lambda *a, **k: None)
    monkeypatch.setattr(validator, "validate_workflow", lambda *a, **k: [])

    def run(*nodes):
        ids = ["s", *[n["id"] for n in nodes]]
        workflow = SimpleNamespace(
            name="wf",
            nodes=[{"id": "s", "type": "start", "data": {}}, *nodes],
            edges=[{"source": a, "target": b} for a, b in zip(ids, ids[1:], strict=False)],
        )
        monkeypatch.setattr(flow, "get_workflow", lambda _id: workflow)
        return flow._execute_workflow_locked(1, api_key="k")

    def waiting():
        return action_center_db.PendingOrder.query.filter_by(status="pending").count()

    return SimpleNamespace(run=run, waiting=waiting, db=action_center_db)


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


def test_the_next_run_does_not_queue_a_flow_order_already_waiting(semi_auto):
    first = semi_auto.run(_order("a"))
    second = semi_auto.run(_order("a"))
    assert "approval" in first["message"] and "approval" in second["message"]
    assert semi_auto.waiting() == 1
    assert semi_auto.run(_order("a", quantity=2))["status"] == "error"
    assert semi_auto.waiting() == 2  # a different order is its own request


def test_a_decided_order_no_longer_holds_back_the_next_one(semi_auto):
    semi_auto.run(_order("a"))
    row = semi_auto.db.PendingOrder.query.filter_by(status="pending").one()
    assert semi_auto.db.reject_pending_order(row.id, "no", "u1", "u1")
    semi_auto.run(_order("a"))
    assert semi_auto.waiting() == 1
