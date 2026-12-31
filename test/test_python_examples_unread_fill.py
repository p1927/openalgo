"""Fork (Trade): a stop example never gives up on a position because its fill price is not read."""

import json
import shutil
import sys
import types
from pathlib import Path

import pytest

from test.python_example_clock import run_with_clock

EXAMPLES = Path(__file__).resolve().parent.parent / "examples/python"
STOPS = ["stoploss_example.py", "stoploss_target_example.py"]
UNREAD = {"status": "success", "data": {"order_status": "complete", "price": 0, "average_price": 0}}


class Broker:
    """Fake account: flat until the entry is accepted, then `held` of what was bought."""

    def __init__(self, status=UNREAD, held=100, ltp=250.0):
        self.status, self.after, self.ltp = status, held, ltp
        self.sent, self.reads, self.subscribed = [], 0, []

    def __call__(self, **_):
        return self

    def openposition(self, **_):
        held = self.after if self.sent else 0
        if held is None:
            return {"status": "error", "message": "book down"}
        return {"status": "success", "quantity": str(held)}

    def placeorder(self, action, **_):
        self.sent.append(action)
        return {"status": "success", "orderid": "X1"}

    def orderstatus(self, **_):
        self.reads += 1
        reply = self.status(self.reads) if callable(self.status) else self.status
        if isinstance(reply, Exception):
            raise reply
        return reply

    def quotes(self, **_):
        return {"status": "success", "data": {"ltp": self.ltp}}

    def subscribe_ltp(self, *a, **k):
        self.subscribed.append(a)

    unsubscribe_ltp = connect = disconnect = lambda self, *a, **k: None


def run(monkeypatch, tmp_path, name, broker, give_up_after=600):
    """Run the whole script on a fake clock. Returns the saved state."""
    sdk = types.ModuleType("openalgo")
    sdk.api = broker
    monkeypatch.setitem(sys.modules, "openalgo", sdk)
    path = tmp_path / name
    shutil.copy(EXAMPLES / name, path)
    now = [1_000_000.0]
    start = now[0]
    watches = len(broker.subscribed)

    def sleep(seconds):
        now[0] += seconds
        if len(broker.subscribed) > watches:
            raise KeyboardInterrupt  # the script is watching: end the run here
        if now[0] - start > give_up_after:
            raise TimeoutError("still waiting")

    clock = types.SimpleNamespace(time=lambda: now[0], sleep=sleep)
    run_with_clock(path, name="__main__", clock=clock)
    state = path.with_suffix(".state.json")
    return json.loads(state.read_text()) if state.exists() else None


@pytest.mark.parametrize("name", STOPS)
@pytest.mark.parametrize(
    "status",
    [UNREAD, {"status": "error"}, ConnectionError("down")],
    ids=["zero", "error", "raises"],
)
def test_an_unread_fill_price_still_gets_a_stop_and_says_so(
    monkeypatch, tmp_path, capsys, name, status
):
    broker = Broker(status=status)
    state = run(monkeypatch, tmp_path, name, broker)
    assert broker.subscribed and broker.sent == ["BUY"]
    assert state["entry_price"] == 250.0  # not zero, so the stop can be hit
    assert "current price" in capsys.readouterr().out


@pytest.mark.parametrize("name", STOPS)
def test_a_fill_price_read_late_is_used(monkeypatch, tmp_path, name):
    good = {"status": "success", "data": {"order_status": "complete", "average_price": "101"}}
    broker = Broker(status=lambda n: good if n > 5 else UNREAD)
    state = run(monkeypatch, tmp_path, name, broker)
    assert state["entry_price"] == 101.0


@pytest.mark.parametrize("name", STOPS)
@pytest.mark.parametrize("held", [0, None])
def test_no_stop_is_set_and_nothing_given_up_while_the_fill_is_unproven(
    monkeypatch, tmp_path, capsys, name, held
):
    """Order not read, book flat or down: keep asking, keep saying so, send nothing more."""
    broker = Broker(status={"status": "error"}, held=held)
    with pytest.raises(TimeoutError):
        run(monkeypatch, tmp_path, name, broker)
    assert broker.sent == ["BUY"] and not broker.subscribed
    assert capsys.readouterr().out.count("NO stop") > 1


@pytest.mark.parametrize("name", STOPS)
@pytest.mark.parametrize("word", ["rejected", "cancelled"])
def test_a_dead_order_with_nothing_held_ends_the_run(monkeypatch, tmp_path, name, word):
    broker = Broker(status={"status": "success", "data": {"order_status": word}}, held=0)
    try:
        run(monkeypatch, tmp_path, name, broker)
    except SystemExit:
        pass
    assert broker.sent == ["BUY"] and not broker.subscribed
    assert not (tmp_path / name).with_suffix(".state.json").exists()


@pytest.mark.parametrize("name", STOPS)
def test_a_restart_while_waiting_does_not_buy_again(monkeypatch, tmp_path, name):
    broker = Broker(status={"status": "error"}, held=0)
    with pytest.raises(TimeoutError):
        run(monkeypatch, tmp_path, name, broker)
    broker.status, broker.after = UNREAD, 100
    run(monkeypatch, tmp_path, name, broker)
    assert broker.sent == ["BUY"] and broker.subscribed
