"""The paper account adds up: cash + margin + cost of holdings = capital + realized - charges.

Fake quotes, temporary database. Also the daily figures across a day boundary.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
import pytz

from database.sandbox_db import (
    SandboxDailyPnL,
    SandboxDayFigures,
    SandboxFunds,
    SandboxFundsDay,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
)
from sandbox import session_boundary
from sandbox.fund_manager import FundManager, rebase_starting_capital, reconcile_margin
from sandbox.holdings_manager import HoldingsManager
from sandbox.order_manager import OrderManager

USER = "invariant-user"
IST = pytz.timezone("Asia/Kolkata")
CAPITAL = Decimal("10000000.00")


@pytest.fixture
def om(monkeypatch):
    init_db()
    monkeypatch.setattr(session_boundary, "market_closed", lambda *a: False)
    for model in (
        SandboxOrders,
        SandboxPositions,
        SandboxFunds,
        SandboxTrades,
        SandboxHoldings,
        SandboxDayFigures,
        SandboxDailyPnL,
        SandboxFundsDay,
    ):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()
    manager = OrderManager(USER)
    manager.fund_manager.initialize_funds()
    return manager


def _trade(om, action, quantity, ltp, spread="0", product="CNC"):
    quote = {
        "ltp": ltp,
        "bid": float(Decimal(str(ltp)) - Decimal(spread)),
        "ask": float(Decimal(str(ltp)) + Decimal(spread)),
    }
    ok, body, _ = om.place_order(
        {
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": action,
            "quantity": quantity,
            "price_type": "MARKET",
            "product": product,
        },
        prefetched_quote=quote,
    )
    assert ok, body
    order = SandboxOrders.query.filter_by(orderid=body["orderid"]).populate_existing().one()
    assert order.order_status == "complete", order.order_status


def _funds():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).one()


def _next_day():
    """Age the CNC rows so T+1 takes them."""
    for row in SandboxPositions.query.filter_by(user_id=USER).all():
        row.created_at = datetime.now(IST).replace(tzinfo=None) - timedelta(days=1)
    db_session.commit()
    ok, message = HoldingsManager(USER).process_t1_settlement()
    assert ok, message


def _assert_adds_up():
    reconcile_margin(USER)
    funds = _funds()
    held = sum(
        (h.quantity * h.average_price for h in SandboxHoldings.query.filter_by(user_id=USER)),
        Decimal("0"),
    )
    total = funds.available_balance + funds.used_margin + held
    expected = funds.total_capital + funds.realized_pnl - funds.total_charges
    assert abs(total - expected) < Decimal("0.02"), (total, expected)
    return funds


@pytest.mark.parametrize("spread", ["0.50", "-0.50"])
def test_delivery_bought_away_from_the_margin_price_settles_at_its_cost(om, spread):
    """Margin is blocked at the LTP, the fill takes the ask: T+1 must charge the fill, not invent money."""
    _trade(om, "BUY", 100, 200, spread)
    _next_day()
    funds = _assert_adds_up()
    assert funds.used_margin == 0
    assert funds.unrealized_pnl == 0
    assert funds.available_balance == CAPITAL - 100 * (200 + Decimal(spread))


def test_settling_takes_the_settled_rows_open_pnl_out_of_funds(om):
    _trade(om, "BUY", 100, 200)
    SandboxPositions.query.filter_by(user_id=USER).one().pnl = Decimal("500")
    FundManager(USER).stage_unrealized_pnl()
    db_session.commit()
    assert _funds().unrealized_pnl == 500

    _next_day()

    funds = _funds()
    assert (funds.unrealized_pnl, funds.total_pnl) == (0, funds.realized_pnl)


def test_selling_a_holding_books_its_profit(om):
    _trade(om, "BUY", 100, 200)
    _next_day()
    _trade(om, "SELL", 40, 250)
    _next_day()
    funds = _assert_adds_up()
    assert funds.realized_pnl == 40 * 50
    assert funds.available_balance == CAPITAL - 100 * 200 + 40 * 250


def test_shares_sold_from_a_holding_are_not_an_open_loss(om):
    """Until T+1 the sale is a negative CNC row; a later price rise costs the account nothing."""
    _trade(om, "BUY", 100, 200)
    _next_day()
    _trade(om, "SELL", 100, 200)
    row = SandboxPositions.query.filter_by(user_id=USER).one()
    row.pnl = Decimal("-5000")
    db_session.commit()
    assert FundManager(USER).open_loss() == 0


def test_new_starting_capital_moves_the_cash_by_the_difference_only(om):
    _trade(om, "BUY", 100, 200)
    _next_day()
    _trade(om, "BUY", 10, 200, product="MIS")
    funds = _funds()
    funds.unrealized_pnl, funds.total_pnl = Decimal("700"), Decimal("700")
    db_session.commit()
    before = _funds().available_balance
    assert rebase_starting_capital(CAPITAL + 1000) >= 1
    assert _funds().available_balance == before + 1000
    _assert_adds_up()


def _age_funds():
    """The account was last booked two days ago and the 03:00 job never ran."""
    from sqlalchemy import text

    old = datetime.utcnow() - timedelta(days=2)
    db_session.execute(
        text("UPDATE sandbox_funds SET updated_at = :t WHERE user_id = :u"), {"t": old, "u": USER}
    )
    db_session.execute(
        text(
            "UPDATE sandbox_trades SET trade_timestamp = :t, broker_timestamp = :t WHERE user_id = :u"
        ),
        {"t": old, "u": USER},
    )
    db_session.execute(
        text("UPDATE sandbox_funds_day SET day = :d WHERE user_id = :u"),
        {"d": old.date(), "u": USER},
    )
    db_session.commit()


def test_a_missed_day_reset_neither_shows_nor_grows_yesterdays_figures(om):
    _trade(om, "BUY", 100, 200, product="MIS")
    _trade(om, "SELL", 50, 210, product="MIS")
    _age_funds()
    FundManager(USER).update_unrealized_pnl(Decimal("5"))  # a positionbook read after the restart
    assert FundManager(USER).get_funds()["today_realized_pnl"] == 0
    _trade(om, "SELL", 50, 220, product="MIS")
    assert FundManager(USER).get_funds()["today_realized_pnl"] == 50 * 20
    row = SandboxPositions.query.filter_by(user_id=USER).one()
    assert row.today_realized_pnl == 50 * 20
    assert _funds().realized_pnl == 50 * 10 + 50 * 20


def test_a_missed_snapshot_takes_that_days_figures_not_all_time(om):
    from sandbox.catch_up_processor import catch_up_daily_pnl_snapshot

    yesterday = datetime.now().date() - timedelta(days=1)
    funds = _funds()
    funds.realized_pnl = Decimal("900")
    db_session.add(SandboxDayFigures(user_id=USER, day=yesterday, realized_pnl=100, charges=0))
    db_session.commit()
    import sandbox.catch_up_processor as catch_up

    real, catch_up.is_pnl_snapshot_day = catch_up.is_pnl_snapshot_day, lambda d: True
    try:
        catch_up_daily_pnl_snapshot()
    finally:
        catch_up.is_pnl_snapshot_day = real
    row = SandboxDailyPnL.query.filter_by(user_id=USER, date=yesterday).one()
    assert row.realized_pnl == 100


def _snapshot(monkeypatch):
    from sandbox import catch_up_processor as catch_up
    from sandbox.squareoff_thread import capture_daily_pnl_snapshot

    monkeypatch.setattr(catch_up, "is_pnl_snapshot_day", lambda day: True)
    capture_daily_pnl_snapshot()
    db_session.expire_all()
    return SandboxDailyPnL.query.filter_by(user_id=USER, date=datetime.now().date()).one()


def test_a_days_snapshot_books_the_holding_sale_and_values_the_holdings(om, monkeypatch):
    _trade(om, "BUY", 100, 200)
    _next_day()
    _trade(om, "SELL", 40, 250)
    row = _snapshot(monkeypatch)
    assert row.realized_pnl == 40 * 50
    assert row.portfolio_value == CAPITAL + 40 * 50  # cash, plus the holding's cost and the gain
    _next_day()
    assert _snapshot(monkeypatch).portfolio_value == CAPITAL + 40 * 50
    assert _funds().realized_pnl == 40 * 50


@pytest.mark.parametrize("set_before", [True, False])
def test_a_scheduled_reset_missed_on_its_day_runs_later_unless_just_scheduled(om, set_before):
    from database.sandbox_db import SandboxConfig, set_config

    due = datetime.now(IST) - timedelta(days=2)
    set_config("reset_day", due.strftime("%A"))
    set_config("reset_time", "00:00")
    changed = datetime.utcnow() - timedelta(days=9 if set_before else 0)
    SandboxConfig.query.filter(SandboxConfig.config_key.in_(["reset_day", "reset_time"])).update(
        {"updated_at": changed}, synchronize_session=False
    )
    funds = _funds()
    funds.available_balance = Decimal("5")
    funds.last_reset_date = datetime.now() - timedelta(days=8)
    db_session.commit()
    try:
        cash = FundManager(USER).get_funds()["availablecash"]
    finally:
        set_config("reset_day", "Never")
    assert cash == (float(CAPITAL) if set_before else 5.0)
