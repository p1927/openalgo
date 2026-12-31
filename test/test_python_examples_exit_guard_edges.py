"""Fork (Trade): a bundled example's exit is neither skipped on an unsettled book nor sent twice."""

import json
import shutil
import sys
import time
import types
from pathlib import Path

import pytest

from test.python_example_clock import run_with_clock

EXAMPLES = Path(__file__).resolve().parent.parent / "examples/python"
STOPS = ["stoploss_example.py", "stoploss_target_example.py"]


class Broker:
    def __init__(self, held=0, reply=None):
        self.held, self.sent = held, []
        self.reply = reply or {"status": "success", "orderid": "X1"}

    def __call__(self, **_):
        return self

    def openposition(self, **_):
        if self.held is None:
            return {"status": "error", "message": "book down"}
        return {"status": "success", "quantity": str(self.held)}

    def placeorder(self, action, quantity, **_):
        self.sent.append((action, quantity))
        return self.reply

    def orderstatus(self, **_):
        return {"data": {"order_status": "complete", "price": "100", "average_price": "100"}}

    def connect(self):
        pass

    subscribe_ltp = unsubscribe_ltp = lambda self, *a, **k: None
    disconnect = connect


class Script:
    """One example, run from a private folder so its saved state lands there."""

    def __init__(self, monkeypatch, tmp_path, name, broker):
        sdk = types.ModuleType("openalgo")
        sdk.api = broker
        monkeypatch.setitem(sys.modules, "openalgo", sdk)
        self.path = tmp_path / name
        shutil.copy(EXAMPLES / name, self.path)
        self.now = 1_000_000.0
        self.clock = types.SimpleNamespace(time=lambda: self.now, sleep=time.sleep)
        self.g = run_with_clock(self.path, name="example", clock=self.clock)
        exit_name = "send_exit_order" if "send_exit_order" in self.g else "exit_position"
        self.g = self.g[exit_name].__globals__
        self.g["client"] = broker
        self.exit_name = exit_name
        self.broker = broker

    def bought(self):
        self.g["remember_entry"](100.0)
        self.g["position_active"] = True

    def trigger(self):
        self.g["ltp_hit"] = True
        self.g[self.exit_name](*(("stop",) if self.exit_name == "exit_position" else ()))

    def watching(self):
        if self.exit_name == "exit_position":
            return self.g["position_active"]
        return not self.g["ltp_hit"]


@pytest.mark.parametrize("name", STOPS)
def test_a_fill_the_book_does_not_show_yet_keeps_the_stop(monkeypatch, tmp_path, name):
    script = Script(monkeypatch, tmp_path, name, Broker(held=0))
    script.bought()
    script.trigger()
    assert script.watching() and script.broker.sent == []
    script.broker.held = script.g["QUANTITY"]
    script.trigger()
    assert script.broker.sent == [("SELL", script.g["QUANTITY"])]
    assert not script.watching()


@pytest.mark.parametrize("name", STOPS)
def test_a_flat_book_long_after_the_fill_ends_the_watch(monkeypatch, tmp_path, name):
    script = Script(monkeypatch, tmp_path, name, Broker(held=0))
    script.bought()
    script.now += 120
    script.trigger()
    assert not script.watching() and script.broker.sent == []


@pytest.mark.parametrize("name", STOPS)
def test_a_refused_exit_is_tried_again(monkeypatch, tmp_path, name):
    broker = Broker(held=100, reply={"status": "error", "message": "no", "code": 400})
    script = Script(monkeypatch, tmp_path, name, broker)
    script.bought()
    script.trigger()
    assert script.watching()
    script.trigger()  # not on the very next tick
    assert len(broker.sent) == 1
    script.now += 10
    script.trigger()
    assert len(broker.sent) == 2


def test_a_remainder_shown_later_gets_its_exit_and_no_more(monkeypatch, tmp_path):
    script = Script(monkeypatch, tmp_path, "stoploss_target_example.py", Broker(held=40))
    script.bought()  # 100 bought, the book shows 40 so far
    script.trigger()
    assert script.watching()
    script.trigger()  # the book still reads 40 because it has not taken the sale yet
    assert script.broker.sent == [("SELL", 40)]
    script.now += 120
    script.broker.held = 60
    script.trigger()
    assert script.broker.sent == [("SELL", 40), ("SELL", 60)]
    assert not script.watching()
    assert not script.g["STATE_FILE"].exists()


def _restart(monkeypatch, tmp_path, name, broker, state=None, age=300):
    """Run the whole script again over the state an earlier run left."""
    script = Script(monkeypatch, tmp_path, name, broker)
    if state is not None:
        script.bought()
        saved = json.loads(script.g["STATE_FILE"].read_text())
        saved.update(state)
        script.g["STATE_FILE"].write_text(json.dumps(saved))
        script.now += age

    def stop_waiting(_seconds):
        raise KeyboardInterrupt

    script.clock.sleep = stop_waiting
    broker.subscribed = []
    broker.subscribe_ltp = lambda *a, **k: broker.subscribed.append(a)
    run_with_clock(script.path, name="__main__", clock=script.clock)


@pytest.mark.parametrize("name", STOPS)
@pytest.mark.parametrize("held", [100, None])
def test_a_restart_watches_its_own_position_again(monkeypatch, tmp_path, name, held):
    broker = Broker(held=held)
    _restart(monkeypatch, tmp_path, name, broker, state={})
    assert broker.subscribed and broker.sent == []


@pytest.mark.parametrize("name", STOPS)
@pytest.mark.parametrize(
    "held,state",
    [(100, {"exit_unanswered": True}), (-100, {}), (100, {"contract": ["OTHER", "MCX", "MIS"]})],
)
def test_a_restart_does_not_watch_what_it_cannot_trust(monkeypatch, tmp_path, name, held, state):
    broker = Broker(held=held)
    with pytest.raises(SystemExit, match="No entry"):
        _restart(monkeypatch, tmp_path, name, broker, state=state)
    assert broker.sent == []


@pytest.mark.parametrize("name", STOPS)
def test_an_exit_with_no_clear_answer_is_not_sent_again(monkeypatch, tmp_path, name):
    broker = Broker(held=100, reply={"status": "error", "code": 500})
    script = Script(monkeypatch, tmp_path, name, broker)
    script.bought()
    with pytest.raises(SystemExit):
        script.trigger()
    assert json.loads(script.g["STATE_FILE"].read_text())["exit_unanswered"]


def _ema(monkeypatch, tmp_path, broker, clock):
    sdk = types.ModuleType("openalgo")
    sdk.api = broker
    monkeypatch.setitem(sys.modules, "openalgo", sdk)
    monkeypatch.setenv("QUANTITY", "100")
    script = run_with_clock(
        EXAMPLES / "emacrossover_strategy_python.py", name="example", clock=clock
    )
    bot = script["ConfigurableEMABot"]()
    bot.position, bot.entry_price = "BUY", 100.0
    bot.get_executed_price = lambda _order_id: 99.0
    return bot


def test_the_ema_bot_waits_for_its_fill_to_show(monkeypatch, tmp_path):
    now = [1_000_000.0]
    clock = types.SimpleNamespace(time=lambda: now[0], sleep=time.sleep)
    broker = Broker(held=0)
    bot = _ema(monkeypatch, tmp_path, broker, clock)
    bot.filled_at = now[0]
    bot.place_exit_order("Stoploss")
    assert bot.running and bot.position == "BUY" and broker.sent == []

    broker.held = 40
    bot.place_exit_order("Stoploss")
    assert bot.position == "BUY"  # 60 are not shown yet
    bot.place_exit_order("Stoploss")
    assert broker.sent == [("SELL", 40)]

    now[0] += 120
    broker.held = 60
    bot.place_exit_order("Stoploss")
    assert broker.sent == [("SELL", 40), ("SELL", 60)]
    assert bot.position is None
