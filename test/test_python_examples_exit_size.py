"""Fork (Trade): a bundled example never exits more than the account still holds."""

import runpy
import sys
import types
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parent.parent / "examples/python"


class Broker:
    def __init__(self, held):
        self.held, self.sent = held, []

    def openposition(self, **_):
        if self.held is None:
            return {"status": "error", "message": "book down"}
        return {"status": "success", "quantity": str(self.held)}

    def placeorder(self, action, quantity, **_):
        self.sent.append((action, quantity))
        return {"status": "error", "message": "refused", "code": 400}


def _exit(monkeypatch, script_name, broker, position="BUY"):
    sdk = types.ModuleType("openalgo")
    sdk.api = lambda **_: broker
    monkeypatch.setitem(sys.modules, "openalgo", sdk)
    script = runpy.run_path(str(EXAMPLES / script_name), run_name="example")
    if script_name.startswith("emacrossover"):
        bot = script["ConfigurableEMABot"]()
        bot.position, bot.entry_price = position, 100.0
        bot.place_exit_order("Stoploss")
        return script, bot
    function = script.get("send_exit_order") or script["exit_position"]
    function.__globals__["client"] = broker
    function(*(("stop",) if function.__name__ == "exit_position" else ()))
    return script, None


SCRIPTS = [
    "emacrossover_strategy_python.py",
    "stoploss_example.py",
    "stoploss_target_example.py",
]


@pytest.mark.parametrize("name", SCRIPTS)
@pytest.mark.parametrize("held", [0, -5, None])
def test_nothing_is_sent_without_a_position_to_close(monkeypatch, name, held):
    broker = Broker(held)
    _exit(monkeypatch, name, broker)
    assert broker.sent == []


@pytest.mark.parametrize("name", SCRIPTS)
def test_the_exit_is_never_more_than_the_script_bought(monkeypatch, name):
    broker = Broker(10_000)
    script, _ = _exit(monkeypatch, name, broker)
    assert broker.sent == [("SELL", script["QUANTITY"])]


def test_the_exit_is_cut_to_what_is_left(monkeypatch):
    broker = Broker(40)  # this example buys 100
    _exit(monkeypatch, "stoploss_target_example.py", broker)
    assert broker.sent == [("SELL", 40)]


def test_a_short_is_bought_back_only_when_still_short(monkeypatch):
    broker = Broker(5)
    _exit(monkeypatch, "emacrossover_strategy_python.py", broker, position="SELL")
    assert broker.sent == []
