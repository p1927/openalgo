"""A paper holding across a split or bonus: adjusted once, never on a guessed ratio (Trade D827)."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxGTT,
    SandboxGTTLeg,
    SandboxHoldings,
    SandboxPositions,
    db_session,
    init_db,
)
from sandbox import corporate_actions, gtt_manager
from sandbox.holdings_manager import HoldingsManager
from sandbox.order_manager import OrderManager

USER = "split_user"
NOW = datetime.now(corporate_actions.IST).replace(tzinfo=None)
TODAY = NOW.date()
BOUGHT = TODAY - timedelta(days=20)
EX = TODAY - timedelta(days=3)


@pytest.fixture(autouse=True)
def book(monkeypatch):
    """A clean account and a fake of Trade's one read; ``announced`` is what it knows."""
    init_db()
    for model in (SandboxHoldings, SandboxPositions, SandboxFunds, SandboxGTT):
        for row in model.query.filter_by(user_id=USER):
            db_session.delete(row)
    db_session.commit()
    db_session.add(
        SandboxFunds(
            user_id=USER,
            total_capital=Decimal("1000000"),
            available_balance=Decimal("1000000"),
            used_margin=Decimal("0"),
        )
    )
    db_session.commit()
    announced = []

    def actions(symbols, after, through):
        return [
            a
            for a in announced
            if a["symbol"] in symbols and after.isoformat() < a["date"] <= through.isoformat()
        ], None

    monkeypatch.setattr(corporate_actions, "_actions", actions)
    yield announced
    db_session.rollback()


def act(ratio, day=EX):
    return {"symbol": "RELIANCE", "date": day.isoformat(), "ratio": ratio}


def hold(quantity=10, average="1000", mark=BOUGHT):
    db_session.add(
        SandboxHoldings(
            user_id=USER,
            symbol="RELIANCE",
            exchange="NSE",
            quantity=quantity,
            average_price=Decimal(average),
            ltp=Decimal(average),
            pnl=Decimal("0"),
            pnl_percent=Decimal("0"),
            settlement_date=BOUGHT,
            split_adjusted_through=mark,
        )
    )
    db_session.commit()


def held():
    db_session.expire_all()
    h = SandboxHoldings.query.filter_by(user_id=USER).one()
    return h.quantity, h.average_price, h.split_adjusted_through


def cash():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).one().available_balance


def test_a_split_is_applied_once(book):
    hold()
    book.append(act(5.0))
    for _ in range(3):
        assert corporate_actions.apply_corporate_actions(USER) == {}
    assert held() == (50, Decimal("200"), EX)
    assert cash() == Decimal("1000000")


def test_a_bonus_fraction_is_paid_at_cost(book):
    hold(quantity=5, average="900")
    book.append(act(1.5))  # 1 for 2: 7.5 shares
    corporate_actions.apply_corporate_actions(USER)
    assert held() == (7, Decimal("600"), EX)
    assert cash() == Decimal("1000300")


def test_shares_bought_after_the_ex_date_are_not_multiplied(book):
    hold(quantity=50, average="200", mark=TODAY - timedelta(days=1))
    book.append(act(5.0))
    corporate_actions.apply_corporate_actions(USER)
    assert held()[0] == 50


def test_an_unknown_ratio_changes_nothing_and_refuses_a_sale(book):
    hold()
    book.append(act(None))
    assert ("RELIANCE", "NSE") in corporate_actions.apply_corporate_actions(USER)
    assert held() == (10, Decimal("1000"), BOUGHT)
    reason = OrderManager(USER)._cnc_sell_rejection("RELIANCE", "NSE", "CNC", 1)
    assert "unknown ratio" in reason


def test_a_failed_read_refuses_rather_than_guesses(monkeypatch):
    hold()

    def broken(*_args):
        raise OSError("hub unreadable")

    monkeypatch.setattr(corporate_actions, "_actions", broken)
    assert "could not be checked" in OrderManager(USER)._cnc_sell_rejection(
        "RELIANCE", "NSE", "CNC", 1
    )
    assert held()[0] == 10


def test_settlement_adjusts_the_holding_before_adding_to_it(book):
    hold()
    book.append(act(5.0))
    db_session.add(
        SandboxPositions(
            user_id=USER,
            symbol="RELIANCE",
            exchange="NSE",
            product="CNC",
            quantity=10,
            average_price=Decimal("200"),
            ltp=Decimal("200"),
            margin_blocked=Decimal("0"),
            created_at=NOW - timedelta(days=1),
        )
    )
    db_session.commit()
    assert HoldingsManager(USER).process_t1_settlement()[0]
    assert held() == (60, Decimal("200"), TODAY - timedelta(days=1))


def test_a_sale_waiting_from_before_the_ex_date_settles_first(book):
    hold()
    book.append(act(5.0))
    db_session.add(
        SandboxPositions(
            user_id=USER,
            symbol="RELIANCE",
            exchange="NSE",
            product="CNC",
            quantity=-4,
            average_price=Decimal("1100"),
            ltp=Decimal("1100"),
            margin_blocked=Decimal("0"),
            created_at=datetime.combine(EX - timedelta(days=1), NOW.time()),
        )
    )
    db_session.commit()
    corporate_actions.apply_corporate_actions(USER)
    assert held()[0] == 10  # not yet: the 4 sold are old shares
    assert HoldingsManager(USER).process_t1_settlement()[0]
    corporate_actions.apply_corporate_actions(USER)
    assert held()[:2] == (30, Decimal("200"))  # (10 - 4) x 5


def test_a_stop_placed_before_the_split_does_not_fire(book):
    hold()
    book.append(act(5.0))
    gtt = SandboxGTT(
        gtt_id="GTT-SPLIT",
        user_id=USER,
        trigger_type="single",
        symbol="RELIANCE",
        exchange="NSE",
        last_price=Decimal("1000"),
        created_at=NOW - timedelta(days=10),
    )
    gtt.legs.append(
        SandboxGTTLeg(
            leg_number=1,
            action="SELL",
            quantity=10,
            pricetype="MARKET",
            price=Decimal("0"),
            product="CNC",
            trigger_price=Decimal("900"),
            trigger_direction="below",
        )
    )
    db_session.add(gtt)
    db_session.commit()
    leg_id = gtt.legs[0].id
    assert gtt_manager.try_claim_trigger(leg_id) is False
    db_session.expire_all()
    assert SandboxGTT.query.filter_by(gtt_id="GTT-SPLIT").one().gtt_status == "cancelled"
