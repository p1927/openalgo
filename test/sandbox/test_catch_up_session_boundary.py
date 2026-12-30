"""Tests for sandbox session boundary resolution and MIS catch-up filtering."""

import os
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

IST = ZoneInfo("Asia/Kolkata")


def _last_session_expiry():
    """Return the current last session expiry using the same helper as production."""
    from sandbox.session_boundary import last_session_expiry_utc

    return last_session_expiry_utc("03:00", datetime.now(IST))


def _clear_test_user(user_id: str):
    """Remove any leftover position and funds rows for a test user."""
    from database.sandbox_db import SandboxFunds, SandboxPositions, db_session

    SandboxPositions.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    SandboxFunds.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    db_session.commit()


def _create_position(
    user_id,
    symbol,
    exchange,
    product,
    quantity,
    average_price,
    created_at,
    updated_at,
):
    from database.sandbox_db import SandboxPositions, db_session

    position = SandboxPositions(
        user_id=user_id,
        symbol=symbol,
        exchange=exchange,
        product=product,
        quantity=quantity,
        average_price=Decimal(str(average_price)),
        ltp=Decimal(str(average_price)),
        created_at=created_at,
        updated_at=updated_at,
    )
    db_session.add(position)
    db_session.commit()
    db_session.refresh(position)
    return position


def test_last_session_expiry_utc_after_boundary_ist():
    """After 03:00 IST the boundary is today's 03:00 IST expressed in UTC."""
    from sandbox.session_boundary import last_session_expiry_utc

    now = datetime(2026, 8, 18, 10, 0, tzinfo=IST)
    boundary = last_session_expiry_utc("03:00", now)
    # 03:00 IST on Aug 18 = 21:30 UTC on Aug 17
    assert boundary == datetime(2026, 8, 17, 21, 30)


def test_last_session_expiry_utc_before_boundary_ist():
    """Before 03:00 IST the boundary is yesterday's 03:00 IST in UTC."""
    from sandbox.session_boundary import last_session_expiry_utc

    now = datetime(2026, 8, 18, 1, 0, tzinfo=IST)
    boundary = last_session_expiry_utc("03:00", now)
    # 03:00 IST on Aug 17 = 21:30 UTC on Aug 16
    assert boundary == datetime(2026, 8, 16, 21, 30)


@pytest.mark.parametrize(
    "bad_value",
    ["", "abc", "3", "03:00:00", "25:00", "-1:00", "03:99"],
)
def test_malformed_session_expiry_falls_back_to_default(bad_value):
    """A bad SESSION_EXPIRY_TIME must fall back, never raise.

    catch_up_mis_squareoff() wraps its whole body in `except Exception`, so a
    raise here is swallowed and the MIS square-off silently does not run. An
    out-of-range hour like "25:00" parses as two ints and only fails later in
    replace(), so parsing and range-checking have to happen together.
    """
    from sandbox.session_boundary import last_session_expiry_utc

    now = datetime(2026, 8, 18, 10, 0, tzinfo=IST)
    expected = last_session_expiry_utc("03:00", now)

    assert last_session_expiry_utc(bad_value, now) == expected


def test_valid_session_expiry_is_not_swallowed_by_the_fallback():
    """The fallback must not mask a perfectly good non-default value."""
    from sandbox.session_boundary import last_session_expiry_utc

    now = datetime(2026, 8, 18, 10, 0, tzinfo=IST)
    # 09:15 IST on Aug 18 = 03:45 UTC the same day.
    assert last_session_expiry_utc("09:15", now) == datetime(2026, 8, 18, 3, 45)


def test_t1_catch_up_cutoff_is_ist_midnight():
    """CNC created_at is IST wall time (execution_engine), so the login catch-up cuts at IST midnight.

    A UTC cutoff (18:30 the day before) left a position of the previous evening unsettled.
    """
    from database.sandbox_db import SandboxFunds, SandboxHoldings, SandboxPositions, db_session
    from sandbox.catch_up_processor import catch_up_t1_settlement

    user_id = "test-t1-cutoff"

    def clear():
        _clear_test_user(user_id)
        SandboxHoldings.query.filter_by(user_id=user_id).delete(synchronize_session=False)
        db_session.commit()

    clear()
    db_session.add(SandboxFunds(user_id=user_id))
    midnight = datetime.combine(datetime.now(IST).date(), datetime.min.time())
    for symbol, at in (
        ("SBIN", midnight + timedelta(hours=1)),  # today
        ("INFY", midnight - timedelta(hours=4)),  # 20:00 yesterday
    ):
        _create_position(
            user_id=user_id,
            symbol=symbol,
            exchange="NSE",
            product="CNC",
            quantity=10,
            average_price=800.00,
            created_at=at,
            updated_at=at,
        )

    catch_up_t1_settlement()

    left = [p.symbol for p in SandboxPositions.query.filter_by(user_id=user_id)]
    clear()
    assert left == ["SBIN"]


def test_reopened_mis_position_survives_catch_up():
    """Row reuse keeps old created_at; updated_at after boundary means live MIS."""
    from database.sandbox_db import SandboxPositions
    from sandbox.catch_up_processor import catch_up_mis_squareoff

    user_id = "test-reopened"
    _clear_test_user(user_id)

    last_session_expiry = _last_session_expiry()
    position = _create_position(
        user_id=user_id,
        symbol="ZEEL",
        exchange="NSE",
        product="MIS",
        quantity=50,
        average_price=100.00,
        created_at=last_session_expiry - timedelta(days=2),
        updated_at=last_session_expiry + timedelta(hours=6),
    )

    catch_up_mis_squareoff()

    refreshed = SandboxPositions.query.filter_by(id=position.id).first()
    assert refreshed is not None
    assert refreshed.quantity == 50
    assert refreshed.today_realized_pnl == Decimal("0.00")
    assert refreshed.margin_blocked == Decimal("0.00")

    _clear_test_user(user_id)


def test_overnight_mis_position_is_settled_on_catch_up(monkeypatch):
    """Genuine overnight MIS: non-zero qty and updated_at before session boundary."""
    from database.sandbox_db import SandboxPositions
    from sandbox.catch_up_processor import catch_up_mis_squareoff

    user_id = "test-overnight"
    _clear_test_user(user_id)

    last_session_expiry = _last_session_expiry()
    position = _create_position(
        user_id=user_id,
        symbol="RELIANCE",
        exchange="NSE",
        product="MIS",
        quantity=-25,
        average_price=200.00,
        created_at=last_session_expiry - timedelta(days=1),
        updated_at=last_session_expiry - timedelta(hours=6),
    )

    told = []  # no order event: the strategy book hears of this close only if told
    monkeypatch.setattr(
        "sandbox.position_manager.tell_strategy_book",
        lambda p, quantity, price, still_held=0: told.append((p.symbol, quantity, price)),
    )

    catch_up_mis_squareoff()

    refreshed = SandboxPositions.query.filter_by(id=position.id).first()
    assert refreshed is not None
    assert refreshed.quantity == 0
    assert refreshed.today_realized_pnl == Decimal("0.00")
    assert ("RELIANCE", -25, Decimal("200")) in told

    _clear_test_user(user_id)


def test_crypto_mis_positions_are_skipped(monkeypatch):
    """When session expiry is disabled (crypto/24x7), catch-up must not square-off."""
    monkeypatch.setenv("DISABLE_SESSION_EXPIRY", "true")

    from database.sandbox_db import SandboxPositions
    from sandbox.catch_up_processor import catch_up_mis_squareoff

    user_id = "test-crypto"
    _clear_test_user(user_id)

    last_session_expiry = _last_session_expiry()
    position = _create_position(
        user_id=user_id,
        symbol="BTCUSD.P",
        exchange="CRYPTO",
        product="MIS",
        quantity=10,
        average_price=3000.00,
        created_at=last_session_expiry - timedelta(days=2),
        updated_at=last_session_expiry - timedelta(hours=6),
    )

    catch_up_mis_squareoff()

    refreshed = SandboxPositions.query.filter_by(id=position.id).first()
    assert refreshed is not None
    assert refreshed.quantity == 10

    _clear_test_user(user_id)


def test_unconfigured_exchange_mis_positions_are_skipped():
    """Exchanges with no configured square-off time are skipped, matching squareoff_manager."""
    from database.sandbox_db import SandboxPositions
    from sandbox.catch_up_processor import catch_up_mis_squareoff

    user_id = "test-unconfigured-exchange"
    _clear_test_user(user_id)

    last_session_expiry = _last_session_expiry()
    position = _create_position(
        user_id=user_id,
        symbol="UNKNOWN",
        exchange="UNKNOWN",
        product="MIS",
        quantity=10,
        average_price=100.00,
        created_at=last_session_expiry - timedelta(days=2),
        updated_at=last_session_expiry - timedelta(hours=6),
    )

    catch_up_mis_squareoff()

    refreshed = SandboxPositions.query.filter_by(id=position.id).first()
    assert refreshed is not None
    assert refreshed.quantity == 10

    _clear_test_user(user_id)


def test_catch_up_square_off_leaves_no_unrealized_pnl_in_funds():
    """The stale position's P&L becomes realized; left in unrealized too, funds showed it twice."""
    from database.sandbox_db import SandboxFunds, db_session, init_db
    from sandbox.catch_up_processor import catch_up_mis_squareoff
    from sandbox.fund_manager import FundManager

    init_db()
    user = "catch-up-funds"
    _clear_test_user(user)
    FundManager(user).initialize_funds()
    stale = _last_session_expiry() - timedelta(days=1)
    position = _create_position(user, "SBIN", "NSE", "MIS", 100, 500, stale, stale)
    position.ltp = Decimal("600")
    position.pnl = Decimal("10000")
    position.updated_at = stale - timedelta(hours=1)  # a changed value, or onupdate stamps it as today's
    funds = SandboxFunds.query.filter_by(user_id=user).one()
    funds.unrealized_pnl = funds.total_pnl = Decimal("10000")
    db_session.commit()

    catch_up_mis_squareoff()

    db_session.expire_all()
    funds = SandboxFunds.query.filter_by(user_id=user).one()
    assert funds.unrealized_pnl == 0
    assert funds.total_pnl == funds.realized_pnl
    _clear_test_user(user)


@pytest.mark.parametrize("replay_hour, filled_at", [(None, "210.00"), (10, "200.00")])
def test_catch_up_square_off_fills_at_the_missed_sessions_price_and_charges(
    monkeypatch, replay_hour, filled_at
):
    """The close is a real fill: the last 1m close before square-off, with a trade and charges.

    A replay that has not reached that square-off cannot price it: the last seen price does.
    """
    from database.sandbox_db import (
        SandboxFunds,
        SandboxOrders,
        SandboxPositions,
        SandboxTrades,
        db_session,
    )
    from sandbox import catch_up_processor
    from sandbox.charges import Charges
    from sandbox.fund_manager import FundManager

    user_id = "test-catchup-price"
    _clear_test_user(user_id)
    for model in (SandboxOrders, SandboxTrades):
        model.query.filter_by(user_id=user_id).delete()
    db_session.commit()
    FundManager(user_id).initialize_funds()
    opened = _last_session_expiry() - timedelta(hours=12)
    day = (opened + timedelta(hours=5, minutes=30)).date()
    position = _create_position(user_id, "RELIANCE", "NSE", "MIS", 10, 200, opened, opened)

    def epoch(hour, minute):
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST).timestamp()

    monkeypatch.setattr(
        "sandbox.replay_range.replay_now",
        lambda: None if replay_hour is None else epoch(replay_hour, 0),
    )
    bars = [
        {"timestamp": epoch(15, 14), "close": 210.0},
        {"timestamp": epoch(15, 29), "close": 250.0},  # after square-off
    ]
    monkeypatch.setattr(
        "services.history_service.get_history", lambda *a, **k: (True, {"data": bars}, 200)
    )
    monkeypatch.setattr(
        "database.auth_db.ApiKeys",
        type("K", (), {"query": type("Q", (), {"first": staticmethod(lambda: type("R", (), {"api_key_encrypted": "x"}))})}),
    )
    monkeypatch.setattr("database.auth_db.decrypt_token", lambda _: "key")
    fee = Charges(brokerage=Decimal("20"))
    monkeypatch.setattr("sandbox.charge_manager.charges_for_fill", lambda *a, **k: fee)

    catch_up_processor.catch_up_mis_squareoff()

    db_session.expire_all()
    trade = SandboxTrades.query.filter_by(user_id=user_id).one()
    assert (trade.action, trade.quantity, trade.price) == ("SELL", 10, Decimal(filled_at))
    assert trade.total_charges == Decimal("20.00")
    assert trade.trade_timestamp.date() == day
    assert SandboxOrders.query.filter_by(user_id=user_id).one().order_status == "complete"
    row = SandboxPositions.query.filter_by(id=position.id).one()
    assert (row.quantity, row.pnl) == (0, (Decimal(filled_at) - 200) * 10)
    funds = SandboxFunds.query.filter_by(user_id=user_id).one()
    assert (funds.total_charges, funds.today_charges) == (Decimal("20.00"), Decimal("0.00"))

    _clear_test_user(user_id)


@pytest.mark.parametrize("held, resting", [(100, 100), (100, 40), (-100, 40)])
def test_catch_up_closes_only_what_no_resting_exit_covers(monkeypatch, held, resting):
    """Trade D701: an exit sent after the close rests into this session. The catch-up leaves that much to
    it (closing it here too would open a new position the other way) and closes the rest."""
    from database.sandbox_db import (
        SandboxFunds,
        SandboxOrders,
        SandboxPositions,
        SandboxTrades,
        db_session,
        init_db,
    )
    from sandbox.catch_up_processor import catch_up_mis_squareoff
    from sandbox.fund_manager import FundManager

    init_db()
    user = "catch-up-waiting-exit"
    _clear_test_user(user)
    for model in (SandboxOrders, SandboxTrades):
        model.query.filter_by(user_id=user).delete()
    FundManager(user).initialize_funds()
    SandboxFunds.query.filter_by(user_id=user).update({"used_margin": Decimal("1000")})
    stale = _last_session_expiry() - timedelta(days=1)
    position = _create_position(user, "SBIN", "NSE", "MIS", held, 500, stale, stale)
    SandboxPositions.query.filter_by(id=position.id).update(
        {"margin_blocked": Decimal("1000"), "updated_at": stale}
    )
    exit_side = "SELL" if held > 0 else "BUY"
    exit_id = f"catch-up-exit-{held}-{resting}"  # trades are kept by order id
    now = datetime.now(IST)  # placed now, so its session has not closed
    common = {
        "user_id": user, "symbol": "SBIN", "exchange": "NSE", "action": exit_side, "product": "MIS",
        "filled_quantity": 0, "order_timestamp": now, "update_timestamp": now, "broker_timestamp": now,
    }
    db_session.add(SandboxOrders(
        orderid=exit_id, quantity=resting, pending_quantity=resting, price_type="MARKET",
        order_status="open", **common,
    ))
    if resting < abs(held):  # a stop for the whole position would now open the other side
        db_session.add(SandboxOrders(
            orderid="catch-up-stop", quantity=100, pending_quantity=100, price_type="SL-M", trigger_price=1,
            order_status="trigger pending", **common,
        ))
    db_session.commit()
    told = []
    monkeypatch.setattr(
        "sandbox.position_manager.tell_strategy_book",
        lambda p, quantity, price, still_held=0: told.append((quantity, still_held)),
    )

    catch_up_mis_squareoff()

    sign = 1 if held > 0 else -1
    closed = abs(held) - resting
    db_session.refresh(position)
    assert position.quantity == sign * resting
    assert position.margin_blocked == Decimal(10 * resting)
    assert told == ([(sign * closed, sign * resting)] if closed else [])
    status = {
        o.orderid: o.order_status
        for o in SandboxOrders.query.filter_by(user_id=user).filter(
            SandboxOrders.strategy.is_(None) | (SandboxOrders.strategy != "AUTO_SQUARE_OFF")
        ).populate_existing()
    }
    assert status[exit_id] == "open"
    assert status.get("catch-up-stop", "cancelled") == "cancelled"
    filled = SandboxOrders.query.filter_by(user_id=user, strategy="AUTO_SQUARE_OFF").all()
    assert [o.filled_quantity for o in filled] == ([closed] if closed else [])

    # The resting exit fills: flat, not reversed, and the margin is all back.
    from sandbox.execution_engine import ExecutionEngine

    order = SandboxOrders.query.filter_by(orderid=exit_id).one()
    ExecutionEngine()._process_order(order, {"ltp": 500, "bid": 500, "ask": 500})
    db_session.refresh(position)
    assert (position.quantity, position.margin_blocked) == (0, 0)
    for model in (SandboxOrders, SandboxTrades):
        model.query.filter_by(user_id=user).delete()
    db_session.commit()
    _clear_test_user(user)
