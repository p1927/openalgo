"""Settling a lost-reply order (Trade D716). No broker is ever called."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api  # noqa: F401
from database import strategy_module_db as store
from services.strategy_module import engine, lost_reply, order_dispatch, state

USER = "lost_reply_user"
SYMBOL = "NIFTY28MAY2624000CE"


@pytest.fixture(autouse=True)
def clean_slate(monkeypatch):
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
    monkeypatch.setattr(engine, "_api_key_for", lambda _user: "key")
    yield
    purge()


def _book(monkeypatch, orders, error=None):
    monkeypatch.setattr(order_dispatch, "fetch_order_book", lambda **_: (orders, error))


def _entry(orderid="BRK-9", status="complete", **over):
    return {
        "orderid": orderid,
        "symbol": SYMBOL,
        "exchange": "NFO",
        "action": "SELL",
        "quantity": 75,
        "order_status": status,
        "filled_quantity": 75 if status == "complete" else 0,
        "average_price": 101.5 if status == "complete" else 0,
        **over,
    }


@pytest.fixture
def lost():
    """A running strategy whose entry order got no reply."""
    created, error = store.create_strategy(
        USER,
        {
            "name": "Lost reply",
            "underlying": "NIFTY",
            "underlying_exchange": "NSE_INDEX",
            "universe_tab": "weekly_monthly",
            "legs": [{"id": 1, "segment": "options", "position": "S", "lots": 1}],
        },
    )
    assert error is None, error
    run = store.create_run(created["id"], "sandbox", "zerodha")
    row = store.record_order(
        run.id,
        leg_id=1,
        kind="entry",
        order={
            "symbol": SYMBOL,
            "exchange": "NFO",
            "action": "SELL",
            "qty": 75,
            "status": "pending",
        },
    )
    order_id, run_id = row.id, run.id
    _age(order_id, timedelta(minutes=10))
    assert store.set_strategy_status(created["id"], "running", run_id)
    state.init_run_state(
        run_id,
        created["id"],
        [{"leg_id": 1, "position": "S", "symbol": SYMBOL, "exchange": "NFO", "quantity": 75}],
    )
    with state.run_state(run_id) as live:
        live["legs"]["1"]["entry_order_id"] = order_id
        live["legs"]["1"]["entry_status"] = "pending"
    return SimpleNamespace(sid=created["id"], run_id=run_id, order_id=order_id)


def _age(order_id, age):
    store.get_order(order_id).placed_at = datetime.now(UTC).replace(tzinfo=None) - age
    store.db_session.commit()


def _resolve(lost, **kwargs):
    return lost_reply.resolve(lost.sid, lost.order_id, USER, **kwargs)


def _leg(lost):
    return state.get_run_state(lost.run_id)["legs"]["1"]


def _row(lost):
    return store.list_orders(lost.run_id)[0]


def test_filled_takes_the_brokers_facts(lost, monkeypatch):
    _book(monkeypatch, [_entry()])
    monkeypatch.setattr(engine, "apply_fill", lambda *a, **k: None)

    result = _resolve(lost, outcome="filled", broker_order_id="BRK-9")

    assert result == {"ok": True, "status": "complete"}
    assert _row(lost)["broker_order_id"] == "BRK-9"
    assert _row(lost)["avg_fill_price"] == 101.5


def test_not_sent_retires_the_leg(lost, monkeypatch):
    _book(monkeypatch, [])

    result = _resolve(lost, outcome="not_sent")

    assert result == {"ok": True, "status": "rejected"}
    assert _leg(lost)["status"] == "rejected"


def test_not_sent_is_refused_while_the_broker_holds_a_matching_order(lost, monkeypatch):
    _book(monkeypatch, [_entry()])

    result = _resolve(lost, outcome="not_sent")

    assert not result["ok"] and "BRK-9" in result["error"]
    assert _row(lost)["status"] == "pending"


def test_an_unreadable_book_settles_nothing(lost, monkeypatch):
    _book(monkeypatch, None, "session expired")

    assert not _resolve(lost, outcome="not_sent")["ok"]
    assert _row(lost)["status"] == "pending"


def test_an_order_that_may_be_in_flight_is_refused(lost, monkeypatch):
    _book(monkeypatch, [])
    _age(lost.order_id, timedelta(seconds=10))

    assert not _resolve(lost, outcome="not_sent")["ok"]


def test_an_id_for_another_contract_is_refused(lost, monkeypatch):
    _book(monkeypatch, [_entry(quantity=150)])

    assert not _resolve(lost, outcome="filled", broker_order_id="BRK-9")["ok"]
    assert _row(lost)["broker_order_id"] is None


def test_an_earlier_day_needs_the_owners_confirmation(lost, monkeypatch):
    _book(monkeypatch, [])
    monkeypatch.setattr(engine, "apply_fill", lambda *a, **k: None)
    _age(lost.order_id, timedelta(days=3))

    assert not _resolve(lost, outcome="not_sent")["ok"]
    result = _resolve(
        lost,
        outcome="filled",
        broker_order_id="OLD-1",
        average_price=99.0,
        confirm_earlier_day=True,
    )
    assert result == {"ok": True, "status": "complete"}
    assert _row(lost)["avg_fill_price"] == 99.0


def test_a_lost_reply_that_cannot_be_written_leaves_no_unbindable_witness(lost, monkeypatch):
    monkeypatch.setattr(store, "update_order", lambda *a, **k: False)

    engine._record_acknowledgement(
        lost.order_id,
        order_dispatch.DispatchResult(ok=False, error="lost", unknown=True),
        lost.sid,
        USER,
        lost.run_id,
        1,
    )

    assert store.list_order_ack_events(lost.run_id) == []


def test_a_sliced_exit_is_held_and_resolved_from_every_slice(lost, monkeypatch):
    """Several freeze-slice order ids: never followed by the first alone (it would exit again)."""
    result = order_dispatch._normalise(True, {"orderid": "A", "orderids": ["A", "B"]})
    assert not result.ok and result.unknown and result.broker_order_id is None
    assert "A, B" in result.error

    monkeypatch.setattr(engine, "apply_fill", lambda *a, **k: None)
    half = {"quantity": 30, "filled_quantity": 30}
    rest = {"quantity": 45, "filled_quantity": 45, "average_price": 100.0}
    _book(monkeypatch, [_entry("A", **half), _entry("B", "open", quantity=45)])
    assert not _resolve(lost, outcome="filled", broker_order_id="A, B")["ok"]

    _book(monkeypatch, [_entry("A", **half), _entry("B", **rest)])
    assert _resolve(lost, outcome="filled", broker_order_id="A, B") == {
        "ok": True,
        "status": "complete",
    }
    assert _row(lost)["broker_order_id"] == "A"
    assert _row(lost)["filled_qty"] == 75
    assert _row(lost)["avg_fill_price"] == pytest.approx((30 * 101.5 + 45 * 100.0) / 75)
