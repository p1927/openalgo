"""A short index option carried into its expiry day owes the 2% ELM it was not charged when sold (D677)."""

from datetime import date
from decimal import Decimal

import pytest

from database.sandbox_db import SandboxFunds, SandboxPositions, db_session
from sandbox import fund_manager
from sandbox.fund_manager import FundManager

USER = "carried-elm-user"
SHORT = "NIFTY29DEC2624000CE"  # strike 24000, 75 qty at 100: 2% is 36,000; a sale blocks 211,747.50


class _Contract:
    strike = 24000


@pytest.fixture
def book(monkeypatch):
    def wipe():
        for model in (SandboxFunds, SandboxPositions):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()

    monkeypatch.setattr(fund_manager, "get_symbol_info", lambda *a: _Contract())
    monkeypatch.setattr(
        "broker.stock_simulator.api.expiry_reference.expiry_reference_date",
        lambda *a: date(2026, 12, 29),
    )
    wipe()
    FundManager(USER).initialize_funds()

    def hold(symbol, quantity, blocked):
        db_session.add(
            SandboxPositions(
                user_id=USER,
                symbol=symbol,
                exchange="NFO",
                product="NRML",
                quantity=quantity,
                average_price=Decimal("100"),
                pnl=Decimal("0"),
                margin_blocked=Decimal(blocked),
            )
        )
        db_session.commit()

    yield hold
    wipe()


@pytest.mark.parametrize(
    "symbol, quantity, blocked, owed",
    [
        (SHORT, -75, "211747.50", "36000"),  # carried in: sold before expiry day
        (SHORT, -75, "247747.50", "0"),  # sold today: already charged
        (
            SHORT,
            -75,
            "112500",
            "135247.50",
        ),  # blocked under the old 6.25% rule: the gap is held too
        (SHORT, 75, "7500", "0"),  # long
        ("NIFTY05JAN2724000CE", -75, "112500", "0"),  # expires later
        ("NIFTY29DEC26FUT", -75, "112500", "0"),  # not an option
    ],
)
def test_unpaid_expiry_day_margin_is_not_spendable(book, symbol, quantity, blocked, owed):
    book(symbol, quantity, blocked)

    assert FundManager(USER).open_loss() == Decimal(owed)
