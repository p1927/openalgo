"""The default broker Broker Configuration preselects."""

import pytest

from blueprints.broker_config import _default_broker

ENABLED = ["angel", "stock_simulator", "zerodha"]


@pytest.mark.parametrize(
    "saved, env_name, expected",
    [
        ("Angel", "zerodha", "angel"),
        ("", "zerodha", "zerodha"),
        ("gone", None, "stock_simulator"),
    ],
)
def test_the_saved_choice_wins_then_env_then_the_simulator(monkeypatch, saved, env_name, expected):
    monkeypatch.setenv("DEFAULT_BROKER", saved)
    assert _default_broker(env_name, ENABLED) == expected


def test_no_enabled_broker_gives_no_default(monkeypatch):
    monkeypatch.delenv("DEFAULT_BROKER", raising=False)
    assert _default_broker("zerodha", []) is None
