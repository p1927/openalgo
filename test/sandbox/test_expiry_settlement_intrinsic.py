"""Under stock_simulator an expired index option settles at intrinsic on the underlying's close, not a stale LTP."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path
from sandbox import position_manager as pm
from utils import stock_simulator_session

ensure_trade_integrations_path()
from trade_integrations.stock_simulator import quotes  # noqa: E402


def _settle(monkeypatch, symbol, close, simulator=True, ltp=100):
    monkeypatch.setattr(pm, "get_config", lambda k, d=None: d)
    monkeypatch.setattr(stock_simulator_session, "forces_sandbox_routing", lambda: simulator)

    def close_on(underlying, day):
        if close is None:
            raise LookupError("no close")
        assert underlying == "NIFTY" and day.isoformat() == "2026-03-24"
        return close

    monkeypatch.setattr(quotes, "close_on", close_on)
    return pm.get_expiry_settlement_price(SimpleNamespace(symbol=symbol, ltp=ltp, average_price=100))


@pytest.mark.parametrize(
    "symbol, expected",
    [("NIFTY24MAR2624000CE", "150.5"), ("NIFTY24MAR2624000PE", "0.0"), ("NIFTY24MAR2624500PE", "349.5")],
)
def test_index_option_settles_at_intrinsic(monkeypatch, symbol, expected):
    assert _settle(monkeypatch, symbol, 24150.5) == Decimal(expected)


def test_another_broker_or_a_missing_close_keeps_the_last_ltp(monkeypatch):
    assert _settle(monkeypatch, "NIFTY24MAR2624000CE", 24150.5, simulator=False) == Decimal(100)
    assert _settle(monkeypatch, "NIFTY24MAR2624000CE", None) == Decimal(100)
