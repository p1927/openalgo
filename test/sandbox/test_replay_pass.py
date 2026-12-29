"""A replay the user started cancels and closes only what it created (sandbox/replay_pass.py).

Live market time and the market-closed fallback both leave a row unstamped (run id None): it is
the user's, survives every replay, and an explicit replay neither fills, triggers, squares off
nor reprices it.
"""

import threading
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxGTT,
    SandboxGTTLeg,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
)
from sandbox import replay_pass
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.gtt_manager import GTTManager, try_claim_trigger
from sandbox.holdings_manager import HoldingsManager
from sandbox.order_manager import OrderManager
from sandbox.position_manager import PositionManager
from sandbox.squareoff_manager import SquareOffManager

USER = "replay-pass-user"
RUN = "sim_a_e1"
NEXT = "sim_a_e2"


def _wipe():
    for gtt in SandboxGTT.query.filter_by(user_id=USER).all():
        SandboxGTTLeg.query.filter_by(gtt_id=gtt.gtt_id).delete()
    for model in (
        SandboxGTT, SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions, SandboxHoldings
    ):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


@pytest.fixture
def market(monkeypatch):
    """``market.run``: the explicit replay's run id (None: live or fallback); ``market.ltp``."""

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


@pytest.mark.parametrize("opened_in", ["live", "fallback"])
def test_a_position_opened_outside_an_explicit_replay_is_never_closed_or_repriced(market, opened_in):
    # Live market time and the market-closed fallback are the same here: no explicit run id.
    assert market.buy()[0]
    assert _position().replay_run_id is None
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
    assert closed == [] and som._last_checked is None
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
        ({"mode": "off", "reason": "replay_stopped"}, None),
        ({"mode": "replay", "reason": "market_closed_fallback", "clock": {}}, None),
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
    tables = ("sandbox_orders", "sandbox_positions", "sandbox_gtt")
    with old.begin() as conn:
        for table in tables:
            conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
            conn.execute(text(f"INSERT INTO {table} (id) VALUES (1)"))
    monkeypatch.setattr(sandbox_db, "engine", old)

    sandbox_db._migrate_add_replay_run_id()
    sandbox_db._migrate_add_replay_run_id()  # idempotent

    with old.connect() as conn:
        for table in tables:
            assert conn.execute(text(f"SELECT id, replay_run_id FROM {table}")).all() == [(1, None)]


def test_the_closed_book_is_committed_under_the_funds_lock(market, monkeypatch):
    """Released margin and the closed row land together, as at expiry settlement: no other funds
    writer may read the row between the release and the commit."""
    market.run = RUN
    assert market.buy()[0]

    free = []
    real_commit = db_session.commit

    def commit():
        if any(isinstance(row, SandboxPositions) for row in db_session.dirty):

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
    market.run = NEXT
    replay_pass.end_previous_pass()

    assert free == [False]
