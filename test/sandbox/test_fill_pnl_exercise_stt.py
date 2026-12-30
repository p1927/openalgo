"""A fill and an expiry settlement leave funds, positions and charges as a contract note would."""

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from sandbox import charge_manager as cm
from sandbox import execution_engine as ee
from sandbox import position_manager as pm
from sandbox.fund_manager import FundManager

USER = "fill-pnl-user"
OPTION = "NIFTY24MAR2624000CE"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    # the shared test database has charges switched off
    monkeypatch.setattr(cm, "brokerage_plan", lambda key: (True, Decimal("0"), Decimal("0")))

    def wipe():
        for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
            model.query.filter_by(user_id=USER).delete()
        db_session.commit()

    # A fill asks the real clock whether the market is shut, once any earlier test has made the calendar
    # tables: these figures must not depend on the hour they run at.
    monkeypatch.setattr(ee.session_boundary, "market_closed", lambda *args: False)
    wipe()
    FundManager(USER).initialize_funds()
    yield
    wipe()


def _fill(number, action, quantity, price):
    order = SandboxOrders(
        orderid=f"fill-pnl-{number}",
        user_id=USER,
        symbol="ZEEL",
        exchange="NSE",
        action=action,
        quantity=quantity,
        price=Decimal(price),
        price_type="LIMIT",
        product="MIS",
        order_status="open",
        filled_quantity=0,
        pending_quantity=quantity,
        margin_blocked=Decimal("0"),
        # As OrderManager stamps it: the column's default is UTC, which reads hours early and so lapsed.
        order_timestamp=datetime.now(ZoneInfo("Asia/Kolkata")),
    )
    db_session.add(order)
    db_session.commit()
    ee.ExecutionEngine()._execute_order(order, Decimal(price))
    db_session.remove()
    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    position = SandboxPositions.query.filter_by(user_id=USER).one()
    return funds, position


def _mark(price):
    """What the MTM loop leaves behind when the price moves."""
    position = SandboxPositions.query.filter_by(user_id=USER).one()
    position.ltp = Decimal(price)
    position.pnl = (Decimal(price) - position.average_price) * position.quantity
    db_session.commit()
    FundManager(USER).update_unrealized_pnl(position.pnl)


def test_a_fill_revalues_what_it_left_open():
    _fill(1, "BUY", 150, "100")
    _mark("200")
    funds, position = _fill(2, "SELL", 100, "200")
    assert (funds.realized_pnl, funds.unrealized_pnl, position.pnl) == (10000, 5000, 5000)
    funds, position = _fill(3, "SELL", 100, "200")  # reversal: 50 long to 50 short
    assert (funds.realized_pnl, funds.unrealized_pnl, position.pnl) == (15000, 0, 0)
    funds, _ = _fill(4, "BUY", 50, "200")
    assert (funds.unrealized_pnl, funds.total_pnl) == (0, 15000)

    ok, book, _ = pm.PositionManager(USER).get_open_positions(update_mtm=False)
    assert ok and book["data"][0]["unrealized_pnl"] == 0


def test_average_price_keeps_its_decimals():
    _fill(1, "BUY", 75, "100.05")
    _fill(2, "BUY", 150, "100.10")
    funds, _ = _fill(3, "SELL", 225, "100.10")
    assert funds.realized_pnl == Decimal("3.75")


def _expired_option(quantity):
    funds = FundManager(USER)
    assert funds.block_margin(Decimal("500"), "test")[0]
    position = SandboxPositions(
        user_id=USER,
        symbol=OPTION,
        exchange="NFO",
        product="NRML",
        quantity=quantity,
        average_price=Decimal("100"),
        ltp=Decimal("200"),
        margin_blocked=Decimal("500"),
        accumulated_realized_pnl=Decimal("0"),
    )
    db_session.add(position)
    db_session.commit()
    return position


@pytest.mark.parametrize(
    "symbol, settled_on, stt, sell_rate",
    [
        # 75 x 200 = 15000 at 0.125% for an expiry up to 2026-03-31, 0.15% from 2026-04-01,
        # whatever day the settlement is processed on
        ("NIFTY30MAR2624000CE", "2026-03-30", 19, "0.1"),
        ("NIFTY30MAR2624000CE", "2026-04-01", 19, "0.15"),
        ("NIFTY07APR2624000CE", "2026-04-07", 23, "0.15"),
    ],
)
def test_a_long_option_pays_exercise_stt_of_its_expiry_day(
    monkeypatch, symbol, settled_on, stt, sell_rate
):
    from datetime import date

    from broker.stock_simulator.api import expiry_reference

    monkeypatch.setattr(
        expiry_reference, "expiry_reference_date", lambda key: date.fromisoformat(settled_on)
    )
    monkeypatch.setattr(pm, "get_expiry_settlement_price", lambda position: Decimal("200"))
    position = _expired_option(75)
    position.symbol = symbol
    db_session.commit()
    assert pm.settle_expired_position(position)

    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    trade = SandboxTrades.query.filter_by(user_id=USER).one()
    assert (trade.stt, trade.total_charges, funds.total_charges) == (stt, stt, stt)
    assert funds.unrealized_pnl == 0
    # without a day, the card is still the market day's
    assert cm.rates_in_force("fno_options", "NFO", symbol).stt_sell == Decimal(sell_rate)


@pytest.mark.parametrize(
    "quantity, expiry, action, prefix",
    [(-75, True, "BUY", "EXPIRY-"), (75, False, "SELL", "REPLAYEND-")],
)
def test_a_close_with_no_exercise_writes_a_row_with_no_charges(quantity, expiry, action, prefix):
    position = _expired_option(quantity)
    cm.stage_close_trade(position, quantity, Decimal("200"), expiry=expiry)
    db_session.commit()

    trade = SandboxTrades.query.filter_by(user_id=USER).one()
    assert (trade.action, trade.quantity, trade.price, trade.total_charges) == (action, 75, 200, 0)
    assert trade.tradeid == trade.orderid and trade.tradeid.startswith(prefix)
