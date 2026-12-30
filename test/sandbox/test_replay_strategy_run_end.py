"""A Sandbox strategy run does not outlive the replay positions it holds (services/strategy_module/replay_end.py).

The end of a replay closes the pass's positions with no order. Before this, the run kept the leg
open and its stop sent an exit for a position that was gone, opening a new one the other way.
"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api  # noqa: F401
from database import auth_db
from database import strategy_module_db as store
from database.sandbox_db import (
    SandboxFunds,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
)
from sandbox import replay_pass
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.order_manager import OrderManager
from sandbox.session_boundary import IST
from sandbox.squareoff_manager import SquareOffManager
from services.strategy_module import engine, order_dispatch, state

USER = "replay-strategy-user"
RUN = "sim_a_e1"


def _wipe():
    for model in (SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()
    for row in store.list_strategies(USER):
        for run in store.list_runs(row["id"]):
            state.clear_run_state(run["id"])
        store.set_strategy_status(row["id"], "stopped", None)
        store.delete_strategy(row["id"], USER)
    store.clear_strategy_module_cache()


@pytest.fixture
def market(monkeypatch):
    """``market.run`` is the replay pass (None: live time)."""

    class Market:
        run = None

        def quote(self, *args, **kwargs):
            return {"ltp": 100, "bid": 0, "ask": 0, "high": 100, "low": 100}

    m = Market()
    monkeypatch.setattr(replay_pass, "_current_run_id", lambda: m.run)
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", m.quote)
    monkeypatch.setattr(
        ExecutionEngine, "_fetch_quotes_batch", lambda self, s: {k: m.quote() for k in s}
    )
    init_db()
    store.init_db()
    _wipe()
    FundManager(USER).initialize_funds()
    yield m
    _wipe()


def _run_holding_a_leg(kind: str, mode: str = "sandbox", product: str = "CNC") -> tuple[int, int]:
    """A run whose one leg was bought 10 at 100 by the current pass."""
    ok, response, _ = OrderManager(USER).place_order(
        {
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": "BUY",
            "quantity": 10,
            "price_type": "MARKET",
            "product": product,
        },
        prefetched_quote={"ltp": 100, "bid": 0, "ask": 0, "high": 100, "low": 100},
    )
    assert ok, response
    created, error = store.create_strategy(
        USER,
        {
            "name": f"Replay end {kind} {mode}",
            "strategy_kind": kind,
            "underlying": "NIFTY",
            "underlying_exchange": "NSE_INDEX",
            "universe_tab": "weekly_monthly",
            "product": product,
            "legs": [{"id": 1, "segment": "cash", "position": "B", "qty": 10}],
        },
    )
    assert error is None, error
    run_id = store.create_run(created["id"], mode, "zerodha").id
    store.set_strategy_status(created["id"], "running", run_id)
    row_id = store.record_order(
        run_id,
        1,
        "entry",
        {
            "symbol": "ZEEL",
            "exchange": "NSE",
            "action": "BUY",
            "qty": 10,
            "product": product,
            "broker_order_id": response["orderid"],
            "status": "complete",
        },
    ).id
    state.init_run_state(
        run_id,
        created["id"],
        [{"leg_id": 1, "position": "B", "symbol": "ZEEL", "exchange": "NSE", "quantity": 10}],
    )
    with state.run_state(run_id) as run:
        run["legs"]["1"].update(
            entry_order_id=row_id, entry_status="complete", entry_avg=100.0, status="open", qty=10
        )
    return created["id"], run_id


def _end_the_pass(market, price: str) -> None:
    position = SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").one()
    position.ltp = Decimal(price)
    db_session.commit()
    market.run = None
    replay_pass.end_previous_pass()


def _exit_rows(run_id: int) -> list[tuple]:
    return [
        (row["kind"], row["action"], row["qty"], row["status"], row["avg_fill_price"])
        for row in store.list_orders(run_id)
        if row["kind"] != "entry"
    ]


def test_a_batch_run_ends_with_its_replay_and_its_stop_sends_nothing(market):
    market.run = RUN
    _strategy_id, run_id = _run_holding_a_leg("batch")

    _end_the_pass(market, "110")

    run = store.get_run(run_id)
    assert run.stopped_at is not None
    assert float(run.pnl_realized) == 100.0
    assert state.get_run_state(run_id) is None
    assert _exit_rows(run_id) == [("exit_replay_end", "SELL", 10, "complete", 110.0)]
    assert engine.stop_run(run_id, USER) == {"ok": False, "error": "Run is not active"}
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 1  # the entry alone


def test_a_signal_run_stays_open_and_flat(market):
    market.run = RUN
    _strategy_id, run_id = _run_holding_a_leg("signal")

    _end_the_pass(market, "90")

    assert store.get_run(run_id).stopped_at is None
    leg = state.get_run_state(run_id)["legs"]["1"]
    assert (leg["status"], leg["qty"], leg["realized_pnl"]) == ("closed", 0, -100.0)
    replay_pass.end_previous_pass()  # a second look books nothing twice
    assert len(_exit_rows(run_id)) == 1


def test_a_stop_that_finds_the_pass_over_sends_no_exit(market):
    market.run = RUN
    _strategy_id, run_id = _run_holding_a_leg("batch")
    market.run = None  # over, and nothing has read the sandbox since

    result = engine.stop_run(run_id, USER)

    assert result["ok"], result
    assert store.get_run(run_id).stopped_at is not None
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 1


def test_a_run_of_the_running_pass_or_of_live_time_keeps_its_leg(market):
    for market.run, later in ((RUN, RUN), (None, None)):
        _strategy_id, run_id = _run_holding_a_leg("signal")
        market.run = later
        replay_pass.end_previous_pass()
        assert state.get_run_state(run_id)["legs"]["1"]["status"] == "open"
        assert _exit_rows(run_id) == []
        _wipe()
        FundManager(USER).initialize_funds()


def test_a_live_run_keeps_its_leg_when_the_sandbox_closes_the_same_contract(market, monkeypatch):
    """The sandbox's close says nothing about a position held at the broker, and nothing is sent."""
    sent = []
    monkeypatch.setattr(order_dispatch, "_dispatch_live", lambda *a, **k: sent.append(a))
    market.run = RUN
    _strategy_id, run_id = _run_holding_a_leg("signal", mode="live")

    _end_the_pass(market, "110")

    assert SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").one().quantity == 0
    assert state.get_run_state(run_id)["legs"]["1"]["status"] == "open"
    assert _exit_rows(run_id) == []
    assert sent == []


@pytest.mark.parametrize("kind", ["batch", "signal"])
def test_expiry_settlement_ends_the_leg_and_its_stop_sends_nothing(market, monkeypatch, kind):
    """Settlement closes the position with no order, as the end of a replay does."""
    from sandbox import position_manager

    monkeypatch.setattr(replay_pass, "may_settle_expired", lambda row, run_id: True)
    monkeypatch.setattr(position_manager, "get_expiry_settlement_price", lambda row, close: Decimal("120"))
    _strategy_id, run_id = _run_holding_a_leg(kind)
    position = SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").one()

    assert position_manager.settle_expired_position(position)

    assert _exit_rows(run_id) == [("exit_expiry", "SELL", 10, "complete", 120.0)]
    if kind == "batch":
        assert store.get_run(run_id).stopped_at is not None
        assert state.get_run_state(run_id) is None
    else:
        leg = state.get_run_state(run_id)["legs"]["1"]
        assert (leg["status"], leg["qty"], leg["realized_pnl"]) == ("closed", 0, 200.0)
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 1  # the entry alone


def test_a_stop_after_the_replay_clock_squared_the_leg_off_ends_the_run(market, monkeypatch):
    """Trade D771: the sandbox's MIS square-off runs on the replay clock, so the run's own wall-clock
    test says nothing. The stop still sends no order and does not stay pending."""
    market.run = RUN
    auth_db.init_db()
    key = "k" * 64
    auth_db.upsert_api_key(USER, key)
    monkeypatch.setattr(engine, "_api_key_for", lambda _user: key)
    # The entry is backdated below: keep the session boundary (03:00 IST) half a day away from it.
    far = datetime.now(IST) + timedelta(hours=12)
    monkeypatch.setenv("SESSION_EXPIRY_TIME", far.strftime("%H:%M"))
    with monkeypatch.context() as entry:  # bought in market hours, whatever the hour this runs at
        entry.setattr(OrderManager, "_mis_after_square_off_refusal", lambda *a, **k: None)
        _strategy_id, run_id = _run_holding_a_leg("batch", product="MIS")
    # Entry and square-off are hours apart in life; trade times have second resolution.
    for trade in SandboxTrades.query.filter_by(user_id=USER):
        trade.trade_timestamp -= timedelta(minutes=1)
    db_session.commit()
    position = SandboxPositions.query.filter_by(user_id=USER, symbol="ZEEL").one()
    assert SquareOffManager()._square_off_positions([position]) == set()

    result = engine.stop_run(run_id, USER)

    assert result["ok"] and not result["stop_pending"], result
    assert store.get_run(run_id).stopped_at is not None
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 2  # the entry and the square-off
