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

    def close_on(underlying, day, **_):
        if close is None:
            raise LookupError("no close")
        assert underlying == "NIFTY" and day.isoformat() == "2026-03-24"
        return close

    monkeypatch.setattr(quotes, "close_on", close_on)
    position = SimpleNamespace(symbol=symbol, ltp=ltp, average_price=100)
    return pm.get_expiry_settlement_price(position, pm.read_settlement_close(symbol))


@pytest.mark.parametrize(
    "symbol, expected",
    [("NIFTY24MAR2624000CE", "150.5"), ("NIFTY24MAR2624000PE", "0.0"), ("NIFTY24MAR2624500PE", "349.5")],
)
def test_index_option_settles_at_intrinsic(monkeypatch, symbol, expected):
    assert _settle(monkeypatch, symbol, 24150.5) == Decimal(expected)


def test_from_7_december_2026_it_settles_on_the_published_price_not_the_close(monkeypatch):
    # 29 Dec 2026: NIFTY closed 25274.85 and settled at 25177.65 (NSE F&O bhavcopy)
    from trade_integrations.stock_simulator import quotes
    from trade_integrations.stock_simulator.client import StockSimulatorClient

    monkeypatch.setattr(pm, "get_config", lambda key, default=None: default)
    monkeypatch.setattr("utils.stock_simulator_session.forces_sandbox_routing", lambda: True)
    monkeypatch.setattr(quotes, "close_on", lambda *a, **k: 25274.85)
    monkeypatch.setattr(
        StockSimulatorClient, "get_final_settlement", lambda self, **k: {"data": {"price": 25177.65}}
    )

    assert pm.read_settlement_close("NIFTY29DEC2625000CE") == Decimal("177.65")


def test_another_broker_or_a_missing_close_keeps_the_last_ltp(monkeypatch):
    assert _settle(monkeypatch, "NIFTY24MAR2624000CE", 24150.5, simulator=False) == Decimal(100)
    assert _settle(monkeypatch, "NIFTY24MAR2624000CE", None) == Decimal(100)


def test_a_new_order_on_an_expired_contract_is_refused():
    from sandbox.position_manager import expired_contract_refusal

    assert "no longer trades" in expired_contract_refusal("NIFTY28MAR2424000CE", "NFO")
    assert expired_contract_refusal("NIFTY28MAR3024000CE", "NFO") is None
    assert expired_contract_refusal("RELIANCE", "NSE") is None


def test_a_recent_expiry_without_its_close_is_left_to_retry(monkeypatch):
    import datetime as dt

    from broker.stock_simulator.api import expiry_reference

    monkeypatch.setattr(expiry_reference, "expiry_reference_now", lambda *a, **k: dt.datetime(2026, 3, 25, 10, 0))
    with pytest.raises(LookupError):
        _settle(monkeypatch, "NIFTY24MAR2624000CE", None)
