"""Adversarial cases for the multi-leg hedge holds (Trade D712, D714). No broker is ever called."""

from datetime import date

import pytest

import restx_api  # noqa: F401  (the app's import order; a service imported first hits a cycle)
import services.basket_order_service as basket
import services.reduce_only_service as reduce_only
import services.strategy_module.engine as engine
from database import strategy_module_db as store
from services.strategy_module import order_dispatch, recovery, state
from utils import order_outcome

USER = "hedge_adversarial_user"
LONG, SHORT = "NIFTY30DEC3024500CE", "NIFTY30DEC3024000CE"


class _Clock:
    """time.sleep advances it, so a fill can be timed against the wait."""

    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("fills_at,filled", [(3.5, True), (3.6, False)])
def test_a_hedge_filled_after_the_wait_is_not_a_hedge(module_sleep, fills_at, filled):
    clock = _Clock()
    module_sleep(order_outcome, clock.sleep)

    read = lambda order_id: "complete" if clock.now >= fills_at else "open"  # noqa: E731
    assert order_outcome.all_filled(["1"], read) is filled
    assert clock.now == 3.5


@pytest.mark.parametrize("read", [lambda i: "cancelled", lambda i: 1 / 0])
def test_a_cancelled_or_unreadable_hedge_is_not_a_hedge(module_sleep, read):
    module_sleep(order_outcome, lambda s: None)
    assert not order_outcome.all_filled(["1"], read)


def _legs(run_id, long_status="complete"):
    state.init_run_state(
        run_id,
        1,
        [
            {"leg_id": 1, "position": "B", "symbol": LONG, "exchange": "NFO", "quantity": 65},
            {"leg_id": 2, "position": "S", "symbol": SHORT, "exchange": "NFO", "quantity": 65},
        ],
    )
    with state.run_state(run_id) as run:
        run["legs"]["1"].update(status="open", entry_status=long_status)
        run["stopping"] = True


def test_a_stop_that_keeps_the_hedge_for_an_unconfirmed_short_says_so_once(monkeypatch):
    """A short whose entry reply was lost is never bought back, so the long waits for the owner:
    the owner must be told, and not on every retry."""
    run_id = 987601
    _legs(run_id)
    events, sent = [], []
    monkeypatch.setattr(
        order_dispatch, "dispatch_order", lambda **kw: sent.append(kw["order"]["symbol"])
    )
    monkeypatch.setattr(engine, "_binding_for", lambda *a: None)
    monkeypatch.setattr(engine, "_emit", lambda *a, **k: events.append((a[3], k.get("severity"))))
    try:
        for _retry in range(3):
            exits = engine._exit_legs(
                run_id, {"id": 1}, [1, 2], "exit_overall_sl", "live", "k", USER
            )
            assert [o.get("held_back") for o in exits] == [True]
        assert sent == []
        assert len(events) == 1 and events[0][1] == "critical"
    finally:
        state.clear_run_state(run_id)


@pytest.fixture
def interrupted_start():
    """The process died in the hedge wait: the long has its row, the short was never recorded,
    and only a checkpoint names it."""
    store.db_session.remove()
    store.init_db()

    def purge():
        for row in store.list_strategies(USER):
            for run in store.list_runs(row["id"]):
                state.clear_run_state(run["id"])
            store.set_strategy_status(row["id"], "stopped", None)
            store.delete_strategy(row["id"], USER)
        store.clear_strategy_module_cache()

    purge()
    created, error = store.create_strategy(
        USER,
        {
            "name": "Interrupted spread",
            "underlying": "NIFTY",
            "underlying_exchange": "NSE_INDEX",
            "universe_tab": "weekly_monthly",
            "legs": [
                {"id": 1, "segment": "options", "position": "B", "lots": 1},
                {"id": 2, "segment": "options", "position": "S", "lots": 1},
            ],
        },
    )
    assert error is None, error
    run_id = store.create_run(created["id"], "sandbox", "zerodha").id
    assert store.set_strategy_status(created["id"], "running", run_id)
    _legs(run_id, long_status="pending")
    row = store.record_order(
        run_id,
        1,
        "entry",
        {"symbol": LONG, "exchange": "NFO", "action": "BUY", "qty": 65, "status": "pending"},
    )
    store.update_order(row.id, status="complete", broker_order_id="L1", avg_fill_price=100.0)
    snapshot = state.snapshot_for_checkpoint(state.get_run_state(run_id))
    assert store.write_checkpoint(run_id, snapshot)
    state.clear_run_state(run_id)
    yield run_id
    purge()


def test_a_short_that_was_never_recorded_does_not_hold_the_hedge_after_a_restart(
    interrupted_start,
):
    assert recovery.recover_run(interrupted_start).ok

    legs = state.get_run_state(interrupted_start)["legs"]
    assert legs["1"]["status"] == "open"
    assert legs["2"]["status"] == "rejected"  # no row, so it was never dispatched
    assert not engine._short_still_held(interrupted_start)


def test_a_short_that_was_recorded_still_holds_the_hedge_after_a_restart(interrupted_start):
    """Its row exists, so it may be at the broker (a lost reply or a crash mid-send)."""
    store.record_order(
        interrupted_start,
        2,
        "entry",
        {"symbol": SHORT, "exchange": "NFO", "action": "SELL", "qty": 65, "status": "pending"},
    )
    assert recovery.recover_run(interrupted_start).ok
    assert engine._short_still_held(interrupted_start)


def test_a_withheld_sell_is_not_counted_as_an_exit_on_its_way(monkeypatch):
    """It was never sent, so the next stop on that long must not be refused as "already exiting"."""
    reduce_only.reset_recent()
    orders = [
        {"symbol": SHORT, "exchange": "NFO", "product": "NRML", "action": "BUY", "quantity": "65"},
        {"symbol": LONG, "exchange": "NFO", "product": "NRML", "action": "SELL", "quantity": "65"},
    ]
    positions = [
        {"symbol": SHORT, "exchange": "NFO", "product": "NRML", "quantity": -65},
        {"symbol": LONG, "exchange": "NFO", "product": "NRML", "quantity": 65},
    ]
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: positions)
    monkeypatch.setattr(reduce_only, "get_analyze_mode", lambda: False)
    # A "still resting" warning for a position that was not closed would get its stop cancelled.
    monkeypatch.setattr(reduce_only, "leftover_stops", lambda *a, **k: f" resting on {a[-3]}")

    def send(paper_only):  # the buy-back rests, so the basket withholds the sell
        return (
            True,
            {
                "status": "success",
                "results": [
                    {"symbol": SHORT, "status": "success", "orderid": "B1", "quantity": "65"},
                    basket._withheld_row(orders[1]),
                ],
            },
            200,
        )

    refused, result = reduce_only.send_reduce_only(orders, USER, "k", "t", "zerodha", send)
    assert refused is None
    assert LONG not in result[1].get("warning", "")
    try:
        # Not "already exiting". market_only=False is the approved path; without approval the
        # sale is still held, because the short it covers has not been bought back (D703).
        assert reduce_only.refusal([orders[1]], USER, "k", "t", "zerodha", False, False) is None
        assert "uncovered" in reduce_only.refusal([orders[1]], USER, "k", "t", "zerodha", False)
        assert "already exiting" in reduce_only.refusal(
            [orders[0]], USER, "k", "t", "zerodha", False
        )  # the buy did go out
    finally:
        reduce_only.reset_recent()


class _Broker:
    """A broker that accepts, and fills only when told to."""

    def __init__(self):
        self.sent = []  # (action, symbol, quantity)
        self.orders = {}
        self.answer = "accept"  # or "reject", "lose"

    def dispatch(self, **kwargs):
        order = kwargs["order"]
        self.sent.append((order["action"], order["symbol"], int(order["quantity"])))
        if self.answer != "accept":
            return order_dispatch.DispatchResult(
                ok=False, error=self.answer, unknown=self.answer == "lose"
            )
        order_id = f"X{len(self.sent)}"
        self.orders[order_id] = {"order_status": "open", "quantity": int(order["quantity"])}
        return order_dispatch.DispatchResult(ok=True, broker_order_id=order_id)

    def status(self, **kwargs):
        order = self.orders.get(kwargs["broker_order_id"])
        return order_dispatch.OrderStatusResult(ok=order is not None, order=order and dict(order))

    def fill(self, order_id, quantity=None, status="complete"):
        order = self.orders[order_id]
        order.update(
            order_status=status,
            filled_quantity=order["quantity"] if quantity is None else quantity,
            average_price=50.0,
        )


@pytest.fixture
def spread(monkeypatch, module_sleep):
    """A filled long and short, recorded in the store, with a broker that is told what to do."""
    store.db_session.remove()
    store.init_db()

    def purge():
        for row in store.list_strategies(USER):
            for run in store.list_runs(row["id"]):
                state.clear_run_state(run["id"])
            store.set_strategy_status(row["id"], "stopped", None)
            store.delete_strategy(row["id"], USER)
        store.clear_strategy_module_cache()

    purge()
    created, error = store.create_strategy(
        USER,
        {
            "name": "Spread",
            "underlying": "NIFTY",
            "underlying_exchange": "NSE_INDEX",
            "universe_tab": "weekly_monthly",
            "legs": [
                {"id": 1, "segment": "options", "position": "B", "lots": 1},
                {"id": 2, "segment": "options", "position": "S", "lots": 1},
            ],
        },
    )
    assert error is None, error
    run_id = store.create_run(created["id"], "sandbox", "zerodha").id
    assert store.set_strategy_status(created["id"], "running", run_id)
    _legs(run_id)
    with state.run_state(run_id) as run:
        run["stopping"] = False
        run["legs"]["2"].update(status="open", entry_status="complete")
        for leg_id, symbol, action in (("1", LONG, "BUY"), ("2", SHORT, "SELL")):
            row = store.record_order(
                run_id,
                int(leg_id),
                "entry",
                {
                    "symbol": symbol,
                    "exchange": "NFO",
                    "action": action,
                    "qty": 65,
                    "status": "pending",
                },
            )
            store.update_order(
                row.id,
                status="complete",
                broker_order_id=f"E{leg_id}",
                avg_fill_price=100.0,
                filled_qty=65,
            )
            run["legs"][leg_id].update(entry_order_id=row.id, entry_avg=100.0)
    broker = _Broker()
    monkeypatch.setattr(order_dispatch, "dispatch_order", broker.dispatch)
    monkeypatch.setattr(order_dispatch, "fetch_order_status", broker.status)
    monkeypatch.setattr(engine, "_api_key_for", lambda _user: "key")
    monkeypatch.setattr(engine, "_binding_for", lambda *a: None)
    module_sleep(engine, lambda s: None)
    yield run_id, broker
    purge()


def _stopped(run_id):
    return store.get_run(run_id).stopped_at is not None


BUY_BACK, SELL_LONG = ("BUY", SHORT, 65), ("SELL", LONG, 65)


def test_a_resting_buy_back_holds_the_long_until_it_fills_then_sells_it(spread):
    run_id, broker = spread
    for _retry in range(3):
        engine.stop_run(run_id, USER, reason="manual")
    assert broker.sent == [BUY_BACK]  # never re-sent while it rests

    broker.fill("X1")
    engine.reconcile_pending_stop(run_id)
    assert broker.sent == [BUY_BACK, SELL_LONG]
    broker.fill("X2")
    engine.reconcile_pending_stop(run_id)
    assert _stopped(run_id)


def test_a_part_filled_buy_back_is_finished_before_the_long_is_sold(spread):
    run_id, broker = spread
    engine.stop_run(run_id, USER, reason="manual")
    broker.fill("X1", quantity=30, status="cancelled")
    engine.reconcile_pending_stop(run_id)
    engine.reconcile_pending_stop(run_id)
    assert broker.sent == [BUY_BACK, ("BUY", SHORT, 35)]

    broker.fill("X2")
    engine.reconcile_pending_stop(run_id)
    assert broker.sent[-1] == SELL_LONG


def test_a_refused_buy_back_is_retried_and_never_sells_the_long(spread):
    run_id, broker = spread
    broker.answer = "reject"
    for _retry in range(3):
        engine.stop_run(run_id, USER, reason="manual")
    assert broker.sent == [BUY_BACK] * 3
    broker.answer = "accept"
    engine.reconcile_pending_stop(run_id)
    broker.fill("X4")
    engine.reconcile_pending_stop(run_id)
    assert broker.sent[-1] == SELL_LONG


@pytest.mark.parametrize("answer", ["accept", "lose"])
def test_a_restart_mid_stop_neither_resends_the_buy_back_nor_sells_the_long(spread, answer):
    run_id, broker = spread
    broker.answer = answer
    engine.stop_run(run_id, USER, reason="manual")
    snapshot = state.snapshot_for_checkpoint(state.get_run_state(run_id))
    assert store.write_checkpoint(run_id, snapshot)
    state.clear_run_state(run_id)

    assert recovery.recover_run(run_id).ok
    broker.answer = "accept"
    engine.reconcile_pending_stop(run_id)
    assert broker.sent == [BUY_BACK] and not _stopped(run_id)
    if answer == "accept":
        broker.fill("X1")
        engine.reconcile_pending_stop(run_id)
        assert broker.sent == [BUY_BACK, SELL_LONG]


@pytest.mark.parametrize("leg_id,held", [(1, True), (2, False)])
def test_a_manual_leg_close_is_never_held_for_the_short_only_for_the_hedge(spread, leg_id, held):
    run_id, broker = spread
    result = engine.close_leg(run_id, leg_id, USER)
    assert result["ok"] is not held
    assert broker.sent == ([] if held else [BUY_BACK])


@pytest.mark.parametrize(
    "long,short,held",
    [
        (LONG, SHORT, True),
        ("NIFTY30DEC3023000PE", SHORT, False),  # a put does not cover a short call
        ("NIFTY30DEC30FUT", SHORT, True),  # covered call
        ("NIFTY30DEC30FUT", "NIFTY30DEC3024000PE", False),
        ("NIFTY30DEC30FUT", "NIFTY28NOV30FUT", True),
        (LONG, "NIFTY30DEC30FUT", True),
        ("NIFTY30DEC3023000PE", "NIFTY30DEC30FUT", False),
        ("BANKNIFTY30DEC30FUT", SHORT, False),
        (LONG, "NIFTY02JAN2524000CE", False),  # the short has expired
        ("NIFTY30DEC30FUT", "UNREADABLE", True),
    ],
)
def test_a_stop_keeps_only_the_longs_that_could_cover_a_held_short(monkeypatch, long, short, held):
    from broker.stock_simulator.api import expiry_reference

    monkeypatch.setattr(expiry_reference, "expiry_reference_date", lambda key: date(2026, 12, 29))
    run_id = 987602
    state.init_run_state(
        run_id,
        1,
        [
            {"leg_id": 1, "position": "B", "symbol": long, "exchange": "NFO", "quantity": 65},
            {"leg_id": 2, "position": "S", "symbol": short, "exchange": "NFO", "quantity": 65},
        ],
    )
    try:
        with state.run_state(run_id) as run:
            run["stopping"] = True
        leg = state.get_run_state(run_id)["legs"]["1"]
        assert engine._short_still_held(run_id, leg) is held
    finally:
        state.clear_run_state(run_id)
