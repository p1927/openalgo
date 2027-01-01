"""A replay the user started cancels and closes only what it created (sandbox/replay_pass.py).

Live market time leaves a row unstamped (None), the market-closed fallback marks it FALLBACK. Both
are the user's: an explicit replay never cancels, sells, fills, triggers or reprices them. The
fallback leaves live-made rows alone and works its own as before.
"""

import threading
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import pytz

from database.sandbox_db import (
    SandboxDayFigures,
    SandboxFunds,
    SandboxGTT,
    SandboxGTTLeg,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxReplaySeen,
    SandboxTrades,
    db_session,
)
from sandbox import replay_pass
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.gtt_manager import GTTManager, try_claim_trigger
from sandbox.holdings_manager import HoldingsManager
from sandbox.order_manager import OrderManager
from sandbox.position_manager import PositionManager, settle_expired_position
from sandbox.squareoff_manager import SquareOffManager

USER = "replay-pass-user"
FALLBACK = "fallback"
RUN = "sim_a_e1"
NEXT = "sim_a_e2"


def _wipe():
    SandboxReplaySeen.query.delete()
    for gtt in SandboxGTT.query.filter_by(user_id=USER).all():
        SandboxGTTLeg.query.filter_by(gtt_id=gtt.gtt_id).delete()
    for model in (
        SandboxGTT, SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions, SandboxHoldings,
        SandboxDayFigures,
    ):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


@pytest.fixture
def market(monkeypatch):
    """``market.run``: None (live), FALLBACK or an explicit replay's run id; ``market.ltp``."""

    class Market:
        run = None
        ltp = 100

        def quote(self, *args, **kwargs):
            return {"ltp": self.ltp, "bid": 0, "ask": 0, "high": self.ltp, "low": self.ltp}

        def buy(self, quantity=10, product="CNC", price_type="MARKET", action="BUY", **kw):
            data = {
                "symbol": "ZEEL", "exchange": "NSE", "action": action, "quantity": quantity,
                "price_type": price_type, "product": product, **kw,
            }
            return OrderManager(USER).place_order(data, prefetched_quote=self.quote())

    m = Market()
    monkeypatch.setattr(replay_pass, "_current_run_id", lambda: m.run)
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", m.quote)
    monkeypatch.setattr(
        ExecutionEngine, "_fetch_quotes_batch", lambda self, s: {k: m.quote() for k in s}
    )
    _wipe()
    FundManager(USER).initialize_funds()
    yield m
    _wipe()


def _position():
    db_session.expire_all()
    return SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").first()


def _order(response):
    db_session.expire_all()
    return SandboxOrders.query.filter_by(orderid=response[1]["orderid"]).first()


def _funds():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).first()


@pytest.mark.parametrize("opened_in", [None, FALLBACK])
def test_a_position_opened_outside_an_explicit_replay_is_never_closed_or_repriced(market, opened_in):
    market.run = opened_in
    assert market.buy()[0]
    assert _position().replay_run_id == opened_in
    market.run = None
    used = _funds().used_margin

    for market.run, market.ltp in ((RUN, 50), (NEXT, 60), (None, 100)):
        ok, response, _ = PositionManager(USER).get_open_positions(
            update_mtm=market.run is not None
        )
        assert ok and [p["quantity"] for p in response["data"]] == [10]
        assert _position().ltp == 100  # a replay's price is not written onto it
        assert _funds().used_margin == used
    assert SandboxTrades.query.filter_by(user_id=USER).count() == 1


def test_an_explicit_replay_closes_its_own_position_when_the_pass_wraps(market):
    market.run = RUN
    capital = _funds().available_balance
    assert market.buy()[0]
    assert _position().replay_run_id == RUN
    replay_pass.end_previous_pass()
    assert _position().quantity == 10

    PositionManager(USER).get_open_positions(update_mtm=False)
    position = _position()
    position.ltp = Decimal("110")
    db_session.commit()
    market.run = NEXT
    ok, response, _ = PositionManager(USER).get_open_positions(update_mtm=False)

    # The flat row stays listed: agents read it as the close
    assert ok and [(p["quantity"], p["today_realized_pnl"]) for p in response["data"]] == [(0, 100)]
    assert _funds().used_margin == 0
    assert _funds().available_balance == capital + Decimal("100")
    # the close is a trade, so the Trade Book nets to the flat position; no charges are taken
    close = SandboxTrades.query.filter(SandboxTrades.tradeid.startswith("REPLAYEND-")).one()
    assert (close.action, close.quantity, close.price, close.total_charges) == ("SELL", 10, 110, 0)


def test_a_replay_position_closed_at_no_profit_is_still_listed_and_reopens_as_the_users(market):
    market.run = RUN
    assert market.buy()[0]
    market.run = None  # disarmed, or the market opened
    ok, response, _ = PositionManager(USER).get_open_positions(update_mtm=False)
    assert ok and [p["quantity"] for p in response["data"]] == [0]

    assert market.buy()[0]
    assert (_position().quantity, _position().replay_run_id) == (10, None)


def test_the_users_resting_order_does_not_fill_while_a_replay_runs(market):
    response = market.buy(price_type="LIMIT", price=90)
    assert response[0] and _order(response).order_status == "open"

    market.run, market.ltp = RUN, 80
    ExecutionEngine().check_and_execute_pending_orders()
    assert _order(response).order_status == "open"
    assert _position() is None

    market.run = None
    ExecutionEngine().check_and_execute_pending_orders()
    assert _order(response).order_status == "complete"
    assert _position().replay_run_id is None


def test_the_users_stop_loss_is_not_triggered_by_a_replay_price(market):
    response = market.buy(price_type="SL", price=120, trigger_price=110)
    assert _order(response).order_status == "trigger pending"
    market.run, market.ltp = RUN, 130
    ExecutionEngine().check_and_execute_pending_orders()
    assert _order(response).order_status == "trigger pending"


def test_a_replays_resting_order_is_cancelled_in_the_next_pass_and_never_fills(market):
    market.run = RUN
    response = market.buy(price_type="LIMIT", price=90)
    order = _order(response)
    assert order.replay_run_id == RUN

    market.run = NEXT
    ExecutionEngine()._execute_order(order, Decimal("90"))
    assert _order(response).order_status == "cancelled"
    assert "replay ended" in _order(response).rejection_reason  # the order book says why
    assert SandboxTrades.query.filter_by(user_id=USER).count() == 0
    assert _funds().used_margin == 0


def test_a_replay_cannot_trade_a_contract_the_user_holds(market):
    assert market.buy()[0]
    market.run = RUN
    for action in ("BUY", "SELL"):
        for product in ("CNC", "MIS"):
            ok, response, status = market.buy(action=action, product=product)
            assert not ok and status == 400 and "You already hold ZEEL" in response["message"]
    ok, response, status = PositionManager(USER).close_position("ZEEL", "NSE", "CNC")
    assert not ok and "You already hold ZEEL" in response["message"]
    ok, response, status = GTTManager(USER).place_gtt(_gtt(), 100)
    assert not ok and "You already hold ZEEL" in response["message"]
    assert _position().quantity == 10


def _holding(quantity=10):
    db_session.add(
        SandboxHoldings(
            user_id=USER, symbol="ZEEL", exchange="NSE", quantity=quantity,
            average_price=Decimal("100"), ltp=Decimal("130"), settlement_date=date(2026, 1, 1),
        )
    )
    db_session.commit()


def test_holdings_survive_a_replay_which_cannot_sell_them(market):
    _holding()
    capital = _funds().available_balance
    for market.run in (RUN, NEXT, None):
        ok, response, _ = HoldingsManager(USER).get_holdings(update_mtm=market.run is not None)
        assert ok and [h["quantity"] for h in response["data"]["holdings"]] == [10]
    market.run = RUN
    ok, response, _ = market.buy(action="SELL", product="CNC")
    assert not ok and "You already hold ZEEL" in response["message"]
    assert _funds().available_balance == capital


def test_a_replays_cnc_position_never_settles_into_holdings(market):
    market.run = RUN
    assert market.buy(product="CNC")[0]
    assert market.buy(quantity=4, action="SELL", product="CNC")[0]

    ok, message = HoldingsManager(USER).process_t1_settlement(cutoff=datetime.max)
    assert ok, message
    assert SandboxHoldings.query.filter_by(user_id=USER).count() == 0
    assert _position().quantity == 6

    market.run = None
    replay_pass.end_previous_pass()
    assert _position().quantity == 0
    assert _funds().used_margin == 0


def _gtt():
    return {
        "trigger_type": "SINGLE", "symbol": "ZEEL", "exchange": "NSE", "action": "BUY",
        "product": "CNC", "quantity": 1, "pricetype": "LIMIT", "price": 90,
        "triggerprice_sl": 90,
    }


def _leg(response):
    return SandboxGTTLeg.query.filter_by(gtt_id=response[1]["trigger_id"]).first().id


def test_the_users_gtt_is_neither_triggered_nor_cancelled_by_a_replay(market):
    placed = GTTManager(USER).place_gtt(_gtt(), 100)
    assert placed[0]
    market.run = RUN
    assert not try_claim_trigger(_leg(placed))
    market.run = None
    assert try_claim_trigger(_leg(placed))


def test_a_replays_gtt_is_cancelled_when_its_pass_ends(market):
    market.run = RUN
    placed = GTTManager(USER).place_gtt(_gtt(), 100)
    leg = _leg(placed)
    market.run = NEXT
    assert not try_claim_trigger(leg)
    db_session.expire_all()
    gtt = SandboxGTT.query.filter_by(gtt_id=placed[1]["trigger_id"]).one()
    assert (gtt.replay_run_id, gtt.gtt_status) == (RUN, "cancelled")


def test_a_replays_gtt_child_order_carries_its_stamp(market):
    from sandbox.gtt_manager import fire_leg

    market.run = RUN
    leg = _leg(GTTManager(USER).place_gtt(_gtt(), 100))
    assert try_claim_trigger(leg) and fire_leg(leg, execution_price=90)
    assert SandboxOrders.query.filter_by(user_id=USER, gtt_leg_id=leg).one().replay_run_id == RUN


def test_a_replay_does_not_square_off_the_users_mis(market, monkeypatch):
    db_session.add(
        SandboxPositions(
            user_id=USER, symbol="ZEEL", exchange="NSE", product="MIS", quantity=10,
            average_price=Decimal("100"), ltp=Decimal("100"), margin_blocked=Decimal("0"),
        )
    )
    db_session.commit()
    closed = []
    monkeypatch.setattr(
        SquareOffManager, "_square_off_positions", lambda self, rows: closed.extend(rows)
    )
    monkeypatch.setattr(SquareOffManager, "_due", lambda self, exchange, now: True)
    som = SquareOffManager()

    market.run = RUN
    som.check_and_square_off()
    assert closed == []
    market.run = None
    som.check_and_square_off()
    assert [p.quantity for p in closed] == [10]


def test_an_unreachable_simulator_fills_nothing(market, monkeypatch):
    response = market.buy(price_type="LIMIT", price=90)

    def down():
        raise RuntimeError("stock_simulator mode unavailable")

    monkeypatch.setattr(replay_pass, "_current_run_id", down)
    ExecutionEngine()._execute_order(_order(response), Decimal("90"))
    assert _order(response).order_status == "open"
    assert not market.buy()[0]
    assert SandboxTrades.query.filter_by(user_id=USER).count() == 0


@pytest.mark.parametrize(
    "status,expected",
    [
        ({"mode": "live", "reason": "market_open"}, None),
        ({"mode": "off", "reason": "replay_stopped"}, FALLBACK),
        ({"mode": "replay", "reason": "market_closed_fallback", "clock": {}}, FALLBACK),
        (
            {"mode": "replay", "reason": "explicit",
             "clock": {"week_dates": ["2026-01-05"], "simulation_epoch": 3}},
            "e3",
        ),
    ],
)
def test_only_an_explicit_replay_has_a_run_id(monkeypatch, status, expected):
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    integration = pytest.importorskip("trade_integrations.stock_simulator.integration")
    monkeypatch.setattr(replay_pass, "forces_sandbox_routing", lambda: True)
    monkeypatch.setattr(integration, "simulator_status", lambda: status)
    run_id = replay_pass._current_run_id()
    assert run_id is None if expected is None else run_id.endswith(expected)


def test_an_existing_database_gains_the_column_and_keeps_its_rows(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, text

    from database import sandbox_db

    old = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    tables = ("sandbox_orders", "sandbox_positions", "sandbox_gtt", "sandbox_holdings")
    with old.begin() as conn:
        for table in tables:
            conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
            conn.execute(text(f"INSERT INTO {table} (id) VALUES (1)"))
    monkeypatch.setattr(sandbox_db, "engine", old)

    assert sandbox_db.migrate_add_replay_run_id()
    assert sandbox_db.migrate_add_replay_run_id()  # idempotent

    with old.connect() as conn:
        for table in tables:
            assert conn.execute(text(f"SELECT id, replay_run_id FROM {table}")).all() == [(1, None)]


def test_the_closed_book_is_committed_under_the_funds_lock(market, monkeypatch):
    """Released margin and the closed row land together, as at expiry settlement: no other funds
    writer may read the row between the release and the commit."""
    market.run = RUN
    assert market.buy()[0]

    free = []
    releasing = []
    real_commit = db_session.commit
    real_release = FundManager.stage_release_margin

    def release(self, *args, **kwargs):
        releasing.append(True)
        return real_release(self, *args, **kwargs)

    def commit():
        if releasing:
            releasing.clear()

            def probe():
                got = FundManager._lock.acquire(blocking=False)
                free.append(got)
                if got:
                    FundManager._lock.release()

            thread = threading.Thread(target=probe)
            thread.start()
            thread.join()
        real_commit()

    monkeypatch.setattr(db_session, "commit", commit)
    monkeypatch.setattr(FundManager, "stage_release_margin", release)
    market.run = NEXT
    replay_pass.end_previous_pass()

    assert free == [False]


# -- MIS square-off window, remembered per pass ------------------------------------------------


def _mis(stamp=None):
    db_session.add(
        SandboxPositions(
            user_id=USER, symbol="ZEEL", exchange="NSE", product="MIS", quantity=10,
            average_price=Decimal("100"), ltp=Decimal("100"), margin_blocked=Decimal("0"),
            replay_run_id=stamp,
        )
    )
    db_session.commit()


@pytest.fixture
def clock(monkeypatch):
    """Sets the broker's "now" for square-off checks; ``closed`` collects what they close."""

    class Clock:
        closed = []
        now = None

        def check(self, when):
            self.now = datetime.fromisoformat(when)
            self.som.check_and_square_off()
            return [p.replay_run_id for p in self.closed]

    c = Clock()
    monkeypatch.setattr("sandbox.squareoff_manager.expiry_reference_now", lambda: c.now)
    monkeypatch.setattr("sandbox.position_manager.cleanup_expired_contracts", lambda: None)
    monkeypatch.setattr(
        SquareOffManager, "_square_off_positions", lambda self, rows: c.closed.extend(rows)
    )
    c.som = SquareOffManager()
    return c


def test_a_fast_replay_cannot_skip_the_square_off_window(market, clock):
    market.run = RUN
    _mis(RUN)
    assert clock.check("2026-01-05T10:00") == []
    assert clock.check("2026-01-06T10:00") == [RUN]  # 15:15 on the 5th passed between the two


def test_a_fallback_check_leaves_no_clock_behind_for_live(market, clock):
    _mis()
    market.run = FALLBACK
    assert clock.check("2026-01-05T10:00") == []
    market.run = None
    assert clock.check("2026-03-02T10:00") == []


def test_the_fallback_squares_off_its_own_mis_only(market, clock):
    _mis()
    market.run = FALLBACK
    assert clock.check("2026-01-05T15:20") == []
    _wipe()
    _mis(FALLBACK)
    assert clock.check("2026-01-05T15:20") == [FALLBACK]


# -- the market-closed fallback leaves live-made rows alone ------------------------------------


def test_the_fallback_does_not_fill_or_trigger_the_users_live_orders(market):
    limit = market.buy(price_type="LIMIT", price=90)
    stop = market.buy(price_type="SL", price=120, trigger_price=110)
    gtt = GTTManager(USER).place_gtt(_gtt(), 100)

    market.run = FALLBACK
    for market.ltp in (80, 130):
        ExecutionEngine().check_and_execute_pending_orders()
    assert _order(limit).order_status == "open"
    assert _order(stop).order_status == "trigger pending"
    assert not try_claim_trigger(_leg(gtt))
    assert _position() is None


def test_the_fallback_cannot_trade_into_a_live_position(market):
    assert market.buy()[0]
    market.run, market.ltp = FALLBACK, 50
    for ok, response, _status in (
        market.buy(action="SELL"),
        PositionManager(USER).close_position("ZEEL", "NSE", "CNC"),
        GTTManager(USER).place_gtt(_gtt(), 100),
    ):
        assert not ok and "live market" in response["message"]
    assert (_position().quantity, _position().replay_run_id) == (10, None)


def test_a_resting_fallback_order_does_not_fill_into_a_later_live_position(market):
    market.run = FALLBACK
    resting = market.buy(price_type="LIMIT", price=90)
    gtt = GTTManager(USER).place_gtt(_gtt(), 100)
    market.run = None
    assert market.buy()[0]
    market.run, market.ltp = FALLBACK, 80
    ExecutionEngine().check_and_execute_pending_orders()
    assert _order(resting).order_status == "open"
    assert not try_claim_trigger(_leg(gtt))
    assert _position().quantity == 10


def test_rows_made_in_the_fallback_work_there_and_in_live_time(market):
    market.run = FALLBACK
    assert market.buy()[0]
    resting = market.buy(price_type="LIMIT", price=90)
    market.ltp = 120
    PositionManager(USER).get_open_positions(update_mtm=False)
    assert PositionManager(USER).close_position("ZEEL", "NSE", "CNC")[0]
    assert _position().quantity == 0

    market.run, market.ltp = None, 80
    ExecutionEngine().check_and_execute_pending_orders()
    assert _order(resting).order_status == "complete"
    assert _position().replay_run_id is None  # filled in live market time: live-made


def test_an_explicit_replay_leaves_fallback_rows_alone(market):
    market.run = FALLBACK
    assert market.buy()[0]
    resting = market.buy(price_type="LIMIT", price=90)
    gtt = GTTManager(USER).place_gtt(_gtt(), 100)

    market.run, market.ltp = RUN, 80
    ExecutionEngine().check_and_execute_pending_orders()
    ok, response, _ = market.buy(action="SELL")
    assert not ok and "You already hold ZEEL" in response["message"]
    assert not try_claim_trigger(_leg(gtt))
    market.run = NEXT
    replay_pass.end_previous_pass()
    assert _order(resting).order_status == "open"
    assert _position().quantity == 10


def test_the_fallback_reprices_only_its_own_holdings(market, monkeypatch):
    repriced = []
    monkeypatch.setattr(
        HoldingsManager, "_update_holdings_mtm", lambda self, rows: repriced.extend(rows)
    )
    _holding()
    market.run = FALLBACK
    HoldingsManager(USER).get_holdings()
    assert repriced == []
    ok, response, _ = market.buy(action="SELL", product="CNC")
    assert not ok and "live market" in response["message"]

    _wipe()
    FundManager(USER).initialize_funds()
    assert market.buy()[0]
    ok, message = HoldingsManager(USER).process_t1_settlement(cutoff=datetime.max)
    assert ok, message
    HoldingsManager(USER).get_holdings()
    assert [h.replay_run_id for h in repriced] == [FALLBACK]
    assert market.buy(action="SELL", product="CNC")[0]


# -- reading then ordering ---------------------------------------------------------------------


def test_closing_a_position_of_an_ended_pass_does_not_open_a_reverse_one(market):
    market.run = RUN
    assert market.buy()[0]
    market.run = NEXT
    ok, response, status = PositionManager(USER).close_position("ZEEL", "NSE", "CNC")
    assert not ok and status == 404
    assert _position().quantity == 0


# -- a fallback-made GTT in live time ----------------------------------------------------------


@pytest.mark.parametrize("evaluator", ["claim", "boot_catch_up"])
@pytest.mark.parametrize("kind", ["SINGLE", "OCO"])
def test_a_gtt_made_in_the_fallback_fires_in_live_time(market, kind, evaluator):
    from sandbox.catch_up_processor import catch_up_gtts
    from sandbox.gtt_manager import fire_leg

    market.run = FALLBACK
    data = _gtt()
    if kind == "OCO":
        data = {**data, "trigger_type": "OCO", "triggerprice_tg": 130, "target": 130}
    placed = GTTManager(USER).place_gtt(data, 100)
    assert placed[0], placed[1]
    market.run = None
    assert market.buy()[0]  # held from live time: the fallback would be refused, live time is not

    market.ltp = 89
    leg = _leg(placed)
    if evaluator == "boot_catch_up":
        catch_up_gtts()
    else:
        assert try_claim_trigger(leg) and fire_leg(leg, execution_price=89)
    db_session.expire_all()
    child = SandboxOrders.query.filter_by(user_id=USER, gtt_leg_id=leg).one()
    assert child.replay_run_id is None  # placed in live market time
    assert SandboxGTT.query.filter_by(gtt_id=placed[1]["trigger_id"]).one().gtt_status == "triggered"


def test_a_failed_live_square_off_is_retried_after_a_fallback_check(market, clock, monkeypatch):
    _mis()
    failing = []

    def fail(self, rows):
        failing.append([p.id for p in rows])
        return {p.id for p in rows}

    monkeypatch.setattr(SquareOffManager, "_square_off_positions", fail)
    clock.check("2026-03-02T15:20")
    market.run = FALLBACK
    clock.check("2026-03-02T09:00")
    market.run = None
    clock.check("2026-03-03T09:00")  # before today's square-off time: due only as a retry
    assert failing == [[_position().id]] * 2


# -- the upgrade script ------------------------------------------------------------------------


def test_the_upgrade_script_adds_the_columns_and_is_registered(tmp_path):
    import os
    import sqlite3
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    old = tmp_path / "old.db"
    tables = ("sandbox_orders", "sandbox_positions", "sandbox_gtt", "sandbox_holdings")
    with sqlite3.connect(old) as conn:
        for table in tables:
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")

    def run(*args):
        return subprocess.run(
            [sys.executable, str(root / "upgrade" / "migrate_replay_run_id.py"), *args],
            env={**os.environ, "SANDBOX_DATABASE_URL": f"sqlite:///{old}"},
            cwd=tmp_path, capture_output=True, text=True,
        )

    def has_column():
        with sqlite3.connect(old) as conn:
            return [
                any(row[1] == "replay_run_id" for row in conn.execute(f"PRAGMA table_info({t})"))
                for t in tables
            ]

    status = run("--status")
    assert status.returncode == 0 and "Migration needed" in status.stdout, status.stderr
    assert not any(has_column())
    for _ in range(2):  # idempotent
        done = run()
        assert done.returncode == 0, done.stdout + done.stderr
        assert all(has_column())

    sys.path.insert(0, str(root / "upgrade"))
    try:
        import migrate_all
    finally:
        sys.path.pop(0)
    assert [s for s, _ in migrate_all.MIGRATIONS].count("migrate_replay_run_id.py") == 1
    assert "migrate_replay_run_id.py" in migrate_all.REQUIRED_MIGRATIONS


@pytest.mark.parametrize(("mode", "settles"), [("off", True), ("replay", False)])
def test_a_live_position_is_settled_at_expiry_only_when_no_replay_runs(market, monkeypatch, mode, settles):
    from trade_integrations.stock_simulator import integration

    market.run = FALLBACK
    monkeypatch.setattr(integration, "simulator_status", lambda: {"mode": mode})
    assert replay_pass.may_settle_expired(SandboxPositions(replay_run_id=None), FALLBACK) is settles
    assert replay_pass.may_settle_expired(SandboxPositions(replay_run_id=FALLBACK), FALLBACK) is True
    assert replay_pass.may_settle_expired(SandboxPositions(replay_run_id=RUN), FALLBACK) is False


@pytest.mark.parametrize("sweep", [True, False])
def test_a_resting_day_order_dies_at_its_sessions_close(market, monkeypatch, sweep):
    """By the sweep, or at the fill when no sweep ran; on the broker's clock, not the wall's."""
    from datetime import datetime

    from broker.stock_simulator.api import expiry_reference
    from database.market_calendar_db import ensure_market_calendar_tables_exists
    from sandbox import squareoff_manager
    from sandbox.session_boundary import IST

    ensure_market_calendar_tables_exists()  # the close comes from the market calendar

    def clock(day, hour):
        now = IST.localize(datetime(2026, 3, day, hour, 0))
        for module in (expiry_reference, squareoff_manager):
            monkeypatch.setattr(module, "expiry_reference_now", lambda *a: now)

    clock(2, 18)  # Monday evening, Tuesday is Holi: the order is for Wednesday's session
    resting = market.buy(price_type="LIMIT", price=90)
    assert resting[0], resting
    clock(4, 10)
    SquareOffManager().check_and_square_off()
    assert _order(resting).order_status == "open"

    clock(5, 10)
    if sweep:
        SquareOffManager().check_and_square_off()
    else:
        market.ltp = 80
        ExecutionEngine().check_and_execute_pending_orders()
    assert _order(resting).order_status == "cancelled"
    assert _order(resting).rejection_reason.startswith("Its session closed")
    assert _funds().used_margin == 0


def _rows(market):
    ok, response, _ = PositionManager(USER).get_open_positions(update_mtm=False)
    assert ok
    return response["data"]


def test_the_percent_is_the_open_positions_own_and_pnl_stays_the_days(market):
    assert market.buy()[0]
    market.ltp = 110
    assert market.buy(action="SELL")[0]  # +100 booked
    market.ltp = 100
    assert market.buy()[0]
    position = _position()
    position.pnl = Decimal("-10")  # marked at 99
    db_session.commit()

    (row,) = _rows(market)
    assert (row["pnl"], row["pnlpercent"]) == (90, -1.0)


@pytest.mark.parametrize("later", [NEXT, None])
def test_a_contract_reopened_after_its_replay_pass_does_not_carry_that_passs_profit(market, later):
    market.run = RUN
    assert market.buy()[0]
    market.ltp = 110
    assert market.buy(action="SELL")[0]
    assert [(r["today_realized_pnl"], r["replay_run_id"]) for r in _rows(market)] == [(100, RUN)]

    market.run = later
    assert market.buy()[0]
    (row,) = _rows(market)
    assert (row["today_realized_pnl"], row["pnl"], row["replay_run_id"]) == (0, 0, later)
    assert _funds().today_realized_pnl == Decimal("100")  # the money was still made today


@pytest.mark.parametrize("opened_in", [None, FALLBACK, RUN])
def test_a_contract_reopened_in_the_same_book_keeps_the_days_profit(market, opened_in):
    market.run = opened_in
    assert market.buy()[0]
    market.ltp = 110
    assert market.buy(action="SELL")[0]
    assert market.buy()[0]
    (row,) = _rows(market)
    assert (row["today_realized_pnl"], row["replay_run_id"]) == (100, RUN if opened_in == RUN else None)


@pytest.mark.parametrize("close_at", [110, 0])
def test_a_close_with_no_order_ends_the_strategys_leg(market, close_at):
    """A replay pass end (and an expiry, at any price down to 0) sends no order to book."""
    from database import strategy_book_db as book

    book.init_strategy_book_db()
    book.reset_strategy(USER, "replayed")
    market.run = RUN
    ok, response, _ = market.buy()
    assert ok
    book.record_order_tag(
        response["orderid"], USER, "replayed", "ZEEL", "NSE", "CNC", mode=book.SANDBOX
    )
    book.apply_fill(response["orderid"], 10, 100, "BUY", mode=book.SANDBOX, completes_order=True)

    if close_at:
        position = _position()
        position.ltp = Decimal(close_at)
        db_session.commit()
        market.run = NEXT
        replay_pass.end_previous_pass()
    else:
        book.end_position(USER, "ZEEL", "NSE", "CNC", 10, 0.0, mode=book.SANDBOX)

    legs = book.get_strategy_legs(book.SANDBOX, USER, "replayed")
    assert [(leg["quantity"], leg["realized_pnl"]) for leg in legs] == [(0, 10 * (close_at - 100))]
    book.reset_strategy(USER, "replayed")


def test_a_part_close_with_no_order_leaves_the_strategys_leg_what_is_still_held(market):
    """The catch-up square-off leaves what a resting exit covers; that exit's fill then books the rest."""
    from database import strategy_book_db as book

    book.init_strategy_book_db()
    book.reset_strategy(USER, "part")
    ok, response, _ = market.buy()
    assert ok
    book.record_order_tag(response["orderid"], USER, "part", "ZEEL", "NSE", "CNC", mode=book.SANDBOX)
    book.apply_fill(response["orderid"], 10, 100, "BUY", mode=book.SANDBOX, completes_order=True)

    book.end_position(USER, "ZEEL", "NSE", "CNC", 6, 110.0, mode=book.SANDBOX, still_held=4)

    legs = book.get_strategy_legs(book.SANDBOX, USER, "part")
    assert [(leg["quantity"], leg["realized_pnl"]) for leg in legs] == [(4, 60)]
    book.reset_strategy(USER, "part")


def test_the_books_state_the_replay_instant_each_order_and_trade_was_made_at(market, monkeypatch):
    """`timestamp` stays the wall clock (sessions, ageing and sorting read it); `broker_timestamp`
    is the broker's clock, the simulator's own while a replay runs."""
    from broker.stock_simulator.api import expiry_reference

    replayed = pytz.timezone("Asia/Kolkata").localize(datetime(2026, 6, 29, 10, 0, 30))
    monkeypatch.setattr(expiry_reference, "expiry_reference_now", lambda api_key=None: replayed)
    market.run = RUN
    assert market.buy()[0]
    market.run = NEXT  # the pass ends: its close is a trade with no order
    PositionManager(USER).get_open_positions(update_mtm=False)

    orders = OrderManager(USER).get_orderbook()[1]["data"]["orders"]
    status = OrderManager(USER).get_order_status(orders[0]["orderid"])[1]["data"]
    trades = PositionManager(USER).get_tradebook()[1]["data"]
    stamp = "2026-06-29 10:00:30"
    assert [o["broker_timestamp"] for o in orders] == [stamp] == [status["broker_timestamp"]]
    assert [t["broker_timestamp"] for t in trades] == [stamp, stamp]  # the fill and the close
    assert orders[0]["timestamp"] != stamp


def test_the_tradebook_states_what_each_fill_was_charged(market):
    """Trade's execution ledger sums this instead of working the charges a second time."""
    market.buy()
    db_session.expire_all()
    stored = SandboxTrades.query.filter_by(user_id=USER).one()
    rows = PositionManager(USER).get_tradebook()[1]["data"]
    assert [r["total_charges"] for r in rows] == [float(stored.total_charges)]


def test_a_flat_row_keeps_a_live_price_and_its_realized_figure(market, monkeypatch):
    """Two strategies holding opposite sides net the row to zero; each prices its own leg off this LTP."""
    monkeypatch.setattr(
        PositionManager, "_fetch_quotes_batch", lambda self, s: {k: market.quote() for k in s}
    )
    market.buy()
    market.buy(action="SELL")
    before = PositionManager(USER).get_open_positions()[1]["data"][0]
    stamp = _position().updated_at
    market.ltp = 140
    row = PositionManager(USER).get_open_positions()[1]["data"][0]
    assert row["quantity"] == 0 and row["ltp"] == 140
    assert row["pnl"] == before["pnl"] and _position().updated_at == stamp


@pytest.fixture
def replayed(monkeypatch):
    """``replayed(day)`` puts the replay clock at 10:00 of that day; ``replayed(None)`` is live."""
    from sandbox import replay_range

    now = {"at": None}
    monkeypatch.setattr(replay_range, "replay_now", lambda: now["at"])
    monkeypatch.setattr(replay_pass, "_last_seen", {}, raising=False)

    def move(day):
        now["at"] = (
            day
            and pytz.timezone("Asia/Kolkata")
            .localize(datetime(day.year, day.month, day.day, 10))
            .timestamp()
        )

    return move


ONE, TWO = date(2026, 6, 29), date(2026, 6, 30)


def _figures():
    db_session.expire_all()
    return {
        row.day: row.realized_pnl for row in SandboxDayFigures.query.filter_by(user_id=USER).all()
    }


def _stamp_fills(day):
    """The fills so far were made at 10:00 of ``day`` by the replay's clock."""
    SandboxTrades.query.filter_by(user_id=USER).update(
        {"broker_timestamp": datetime(day.year, day.month, day.day, 10)}
    )
    db_session.commit()


def _mark(price):
    position = _position()
    position.ltp = Decimal(price)
    db_session.commit()


def test_a_replays_profit_is_not_netted_off_the_live_days_loss(market, replayed):
    assert market.buy()[0]
    market.ltp = 90
    assert market.buy(action="SELL")[0]
    assert FundManager(USER).get_funds()["today_realized_pnl"] == -100

    market.run, market.ltp = RUN, 100
    replayed(ONE)
    assert market.buy()[0]
    market.ltp = 130
    assert market.buy(action="SELL")[0]
    assert FundManager(USER).get_funds()["today_realized_pnl"] == 300

    market.run = None
    replayed(None)
    assert FundManager(USER).get_funds()["today_realized_pnl"] == -100


@pytest.mark.parametrize("then", [None, TWO])
def test_a_position_force_closed_at_pass_end_is_booked_to_the_day_it_was_traded(
    market, replayed, then
):
    market.run = RUN
    replayed(ONE)
    assert market.buy()[0]
    _stamp_fills(ONE)
    _mark("90")

    market.run = then and NEXT  # disarmed, or re-armed on another day
    replayed(then)
    replay_pass.end_previous_pass()

    assert _position().quantity == 0
    assert _figures() == {ONE: Decimal("-100.00")}
    assert _funds().today_realized_pnl == 0  # not the live day's
    close = SandboxTrades.query.filter(SandboxTrades.tradeid.startswith("REPLAYEND-")).one()
    assert close.broker_timestamp.date() == ONE
    ok, response, _ = PositionManager(USER).get_open_positions(update_mtm=False)
    assert ok and [p["quantity"] for p in response["data"]] == ([0] if then is None else [])


def test_a_position_carried_into_a_later_day_of_its_pass_is_booked_to_that_day(market, replayed):
    market.run = RUN
    replayed(ONE)
    assert market.buy()[0]
    _stamp_fills(ONE)
    _mark("90")
    replay_pass._last_seen[RUN] = datetime(2026, 6, 30, 15, 0)  # the pass was last seen there

    market.run = None
    replayed(None)
    replay_pass.end_previous_pass()

    assert _figures() == {TWO: Decimal("-100.00")}


def test_the_pass_end_is_booked_to_the_day_last_seen_also_after_a_restart(market, replayed, monkeypatch):
    market.run = RUN
    replayed(ONE)
    assert market.buy()[0]
    _stamp_fills(ONE)
    _mark("90")
    replay_pass._note_seen(RUN, datetime(2026, 6, 30, 15, 0))
    monkeypatch.setattr(replay_pass, "_last_seen", {})  # a new process

    market.run = None
    replayed(None)
    replay_pass.end_previous_pass()

    assert _figures() == {TWO: Decimal("-100.00")}


def test_the_pass_clock_is_noted_from_the_simulators_answer(monkeypatch):
    from trade_integrations.stock_simulator import integration, sim_runs

    monkeypatch.setattr(replay_pass, "_last_seen", {}, raising=False)
    monkeypatch.setattr(replay_pass, "forces_sandbox_routing", lambda: True)
    monkeypatch.setattr(sim_runs, "simulation_run_id", lambda status: RUN)
    monkeypatch.setattr(
        integration,
        "simulator_status",
        lambda: {
            "mode": "replay",
            "reason": "explicit",
            "clock": {"sim_now": "2026-06-30T15:00:00+05:30"},
        },
    )
    assert replay_pass._current_run_id() == RUN
    assert replay_pass._last_seen == {RUN: datetime(2026, 6, 30, 15, 0)}


def test_the_login_catch_up_leaves_an_explicit_replays_mis_position(market):
    """Its own clock squares it off; the machine's day turning over while it is paused does not."""
    from sandbox.catch_up_processor import catch_up_mis_squareoff, stage_daily_pnl_reset

    market.run = RUN
    assert market.buy()[0]
    position = _position()
    position.product, position.updated_at = "MIS", datetime(2020, 1, 1)
    position.today_realized_pnl = Decimal("5.00")
    db_session.commit()

    catch_up_mis_squareoff()
    stage_daily_pnl_reset()  # the 03:00 job
    db_session.commit()
    ok, response, _ = PositionManager(USER).get_open_positions(update_mtm=False)

    assert (_position().quantity, _position().today_realized_pnl) == (10, Decimal("5.00"))
    assert ok and [p["quantity"] for p in response["data"]] == [10]


def test_settling_an_expired_position_stores_the_replays_last_instant(market, monkeypatch):
    """Asked under the settlement's own claim, the instant could not be written: every expired position waited out
    SQLite's lock before settling, and the replay's last instant was never stored."""
    seen = datetime(2026, 6, 30, 15, 30)

    def current() -> str:
        replay_pass._note_seen(RUN, seen)
        return RUN

    monkeypatch.setattr(replay_pass, "_current_run_id", current)
    monkeypatch.setattr(replay_pass, "_last_seen", {})
    position = SandboxPositions(
        user_id=USER, symbol="NIFTY30JUN26FUT", exchange="NFO", product="NRML", quantity=65,
        average_price=Decimal("24100"), ltp=Decimal("24150"), margin_blocked=Decimal("0"), replay_run_id=RUN,
    )
    db_session.add(position)
    db_session.commit()

    assert settle_expired_position(position)

    db_session.expire_all()
    assert SandboxReplaySeen.query.filter_by(run_id=RUN).one().seen == seen


def test_an_order_composed_under_an_earlier_pass_is_refused_not_filled(market):
    market.run = RUN
    sent = market.buy(replay_pass=replay_pass.pass_token(RUN))
    assert sent[0]

    market.run = NEXT  # a re-arm between composing the form and sending it
    refused = market.buy(replay_pass=replay_pass.pass_token(RUN))

    assert (refused[0], refused[2]) == (False, 409)
    assert "replay changed" in refused[1]["message"]
    db_session.expire_all()
    assert SandboxOrders.query.filter_by(user_id=USER, replay_run_id=NEXT).count() == 0


def test_an_order_naming_the_current_pass_or_none_is_placed(market):
    market.run = NEXT
    assert market.buy(replay_pass=replay_pass.pass_token(NEXT))[0]
    assert market.buy(replay_pass=None)[0]
    assert market.buy()[0]  # names none: follows the current pass


@pytest.mark.parametrize("composed_in, now", [(None, RUN), (RUN, None), (FALLBACK, RUN)])
def test_live_time_and_the_fallback_are_passes_too(market, composed_in, now):
    market.run = now
    refused = market.buy(replay_pass=replay_pass.pass_token(composed_in))
    assert (refused[0], refused[2]) == (False, 409)


def test_a_gtt_composed_under_an_earlier_pass_is_refused(market):
    market.run = NEXT
    refused = GTTManager(USER).place_gtt({**_gtt(), "replay_pass": RUN}, 100)
    assert (refused[0], refused[2]) == (False, 409)
    assert GTTManager(USER).place_gtt({**_gtt(), "replay_pass": NEXT}, 100)[0]



def _paper_basket(monkeypatch, market, *, legs=1):
    from restx_api.schemas import BasketOrderSchema
    from services import basket_order_service, quotes_service, sandbox_service

    monkeypatch.setattr(basket_order_service, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(basket_order_service.bus, "publish", lambda _event: None)
    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda _key: USER)
    monkeypatch.setattr(
        quotes_service, "get_multiquotes",
        lambda **_kwargs: (
            True, {"results": [{"symbol": "ZEEL", "exchange": "NSE", "data": market.quote()}]}, 200
        ),
    )
    leg = {"symbol": "ZEEL", "exchange": "NSE", "action": "BUY", "quantity": 10, "product": "CNC"}
    payload = {
        "apikey": "key", "strategy": "paper-replay", "orders": [leg] * legs,
        "require_analyze": True, "replay_pass": RUN,
    }
    basket = BasketOrderSchema().load(payload)
    return basket_order_service.process_basket_order_with_auth(basket, "token", "stock_simulator", payload)


@pytest.mark.parametrize("current_pass", [None, FALLBACK, NEXT])
def test_an_autonomous_paper_basket_cannot_enter_a_later_pass(market, monkeypatch, current_pass):
    market.run = current_pass
    ok, response, status = _paper_basket(monkeypatch, market)
    assert (ok, status) == (False, 409)
    assert "replay changed" in response["message"]
    assert not SandboxOrders.query.filter_by(user_id=USER).count()


def test_each_paper_basket_leg_remains_bound_if_the_pass_changes_mid_basket(market, monkeypatch):
    from services import sandbox_service

    market.run = RUN
    original_place = sandbox_service.sandbox_place_order

    def place_and_wrap(*args, **kwargs):
        result = original_place(*args, **kwargs)
        market.run = NEXT
        return result

    monkeypatch.setattr(sandbox_service, "sandbox_place_order", place_and_wrap)
    ok, response, status = _paper_basket(monkeypatch, market, legs=2)
    assert (ok, status) == (True, 200)
    first, second = response["results"]
    assert first["status"] == "success"
    assert second["status"] == "error" and "replay changed" in second["message"]
    assert not SandboxOrders.query.filter_by(user_id=USER, replay_run_id=NEXT).count()


def test_the_simulator_is_never_asked_while_the_pass_locks_are_held(market, monkeypatch):
    """Every fill, funds change and order waits on these locks; the simulator's answer (an HTTP call and a DB
    write) must come before them, not while they are held."""
    market.run = RUN
    market.buy()
    asked_under_lock = []

    def ask():
        asked_under_lock.append(
            replay_pass._lock.locked()
            or FundManager._lock._is_owned()
            or ExecutionEngine._position_lock._is_owned()
        )
        return NEXT

    monkeypatch.setattr(replay_pass, "_current_run_id", ask)
    assert replay_pass.end_previous_pass() == NEXT
    assert asked_under_lock == [False]
    assert SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").one().quantity == 0


def test_one_failed_cancel_does_not_keep_the_rest_of_the_ended_pass_open(market, monkeypatch):
    market.run = RUN
    assert market.buy()[0]  # a position of RUN
    response = market.buy(price_type="LIMIT", price=90)  # a resting order of RUN
    real = OrderManager.cancel_order
    monkeypatch.setattr(
        OrderManager, "cancel_order", lambda self, *a, **k: (False, {"message": "boom"}, 500)
    )
    market.run = NEXT
    with pytest.raises(RuntimeError, match="boom"):
        replay_pass.end_previous_pass()
    assert _position().quantity == 0  # the stale position is closed all the same
    assert _order(response).order_status == "open"  # the failed one stays stale, to be retried
    monkeypatch.setattr(OrderManager, "cancel_order", real)
    replay_pass.end_previous_pass()
    assert _order(response).order_status == "cancelled"
