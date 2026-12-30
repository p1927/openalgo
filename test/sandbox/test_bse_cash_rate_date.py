"""The BSE cash transaction rate is the one of the market's day (Trade's presets.json), in the
paper engine, its settings card and the portfolio cost schedule."""

from datetime import date
from decimal import Decimal

import pytest

from broker.stock_simulator.api import expiry_reference
from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path
from portfolio.costs import schedule_for
from sandbox.charge_manager import rates_in_force

ensure_trade_integrations_path()
pytest.importorskip("trade_integrations.dataflows.broker_charges.calculate")


@pytest.mark.parametrize(
    "day, percent", [(date(2026, 12, 31), "0.00375"), (date(2027, 1, 1), "0.003")]
)
def test_bse_cash_is_charged_the_rate_of_the_day(monkeypatch, day, percent):
    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda _key: day)

    for segment in ("equity_delivery", "equity_intraday"):
        assert rates_in_force(segment, "BSE", "SBIN").exchange_txn["BSE"] == Decimal(percent)
    (line,) = [c for c in schedule_for("india_delivery_bse").charges if c.key == "exchange_txn"]
    assert line.rate == pytest.approx(float(percent) / 100)
