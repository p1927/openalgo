"""Fork (Trade): an entry-on-start example restarted by /python does not buy again."""

import runpy
import sys
import types
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parent.parent / "examples/python"


class Broker:
    def __init__(self, held):
        self.held, self.sent = held, []

    def __call__(self, **_):
        return self

    def openposition(self, **_):
        if self.held is None:
            return {"status": "error", "message": "book down"}
        return {"status": "success", "quantity": str(self.held)}

    def placeorder(self, **order):
        self.sent.append(order["action"])
        return {"status": "error", "message": "refused", "code": 400}


def _start(monkeypatch, name, broker):
    sdk = types.ModuleType("openalgo")
    sdk.api = broker
    monkeypatch.setitem(sys.modules, "openalgo", sdk)
    runpy.run_path(str(EXAMPLES / name), run_name="__main__")


@pytest.mark.parametrize("name", ["stoploss_example.py", "stoploss_target_example.py"])
@pytest.mark.parametrize("held", [1, -1, None])
def test_no_entry_on_top_of_a_position(monkeypatch, name, held):
    broker = Broker(held)
    with pytest.raises(SystemExit, match="No entry"):
        _start(monkeypatch, name, broker)
    assert broker.sent == []


@pytest.mark.parametrize("name", ["stoploss_example.py", "stoploss_target_example.py"])
def test_a_flat_account_still_enters(monkeypatch, name):
    broker = Broker(0)
    _start(monkeypatch, name, broker)
    assert broker.sent == ["BUY"]
