"""Fork (Trade): the EMA example enters once on one closed bar."""

import runpy
import sys
import types
from pathlib import Path

import pandas as pd

SCRIPT = Path(__file__).resolve().parent.parent / "examples/python/emacrossover_strategy_python.py"


def _bot(monkeypatch):
    sdk = types.ModuleType("openalgo")
    sdk.api = lambda **_: None
    monkeypatch.setitem(sys.modules, "openalgo", sdk)
    bot = runpy.run_path(str(SCRIPT), run_name="example")["ConfigurableEMABot"]()
    sent = []
    bot.check_for_signal = lambda data: "BUY"
    bot.place_entry_order = sent.append
    return bot, sent


def _bars(count):
    return pd.DataFrame(
        {"close": [100.0] * count},
        index=pd.date_range("2026-01-05 09:15", periods=count, freq="5min"),
    )


def test_one_bar_gives_one_entry(monkeypatch):
    bot, sent = _bot(monkeypatch)
    bot.act_on(_bars(10))  # closed before the start: not acted on
    assert sent == []
    for _ in range(3):  # the trade may have been stopped out between these polls
        bot.act_on(_bars(11))
    assert sent == ["BUY"]
    bot.act_on(_bars(12))
    assert sent == ["BUY", "BUY"]


def test_the_polling_loop_uses_it(monkeypatch):
    bot, sent = _bot(monkeypatch)
    polls = iter([_bars(10), _bars(11), _bars(11), _bars(11)])

    def history():
        data = next(polls, None)
        if data is None:
            bot.stop_event.set()
        return data

    bot.get_historical_data = history
    monkeypatch.setitem(
        bot.strategy_thread.__globals__, "time", types.SimpleNamespace(sleep=lambda _: None)
    )
    bot.strategy_thread()
    assert sent == ["BUY"]
