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
    # The session boundary (03:00 IST by default) is kept 12 hours away, so an order aged by minutes
    # is never "from an earlier day" because the test ran just after it.
    boundary = datetime.now(UTC) + timedelta(hours=5, minutes=30) - timedelta(hours=12)
    monkeypatch.setenv("SESSION_EXPIRY_TIME", boundary.strftime("%H:%M"))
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


def test_an_order_id_of_only_commas_is_refused(lost, monkeypatch):
    _book(monkeypatch, [])
    result = _resolve(lost, outcome="filled", broker_order_id=" , ")
    assert not result["ok"]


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

    unstated = _entry("B", "cancelled", quantity=45)
    del unstated["filled_quantity"]
    _book(monkeypatch, [_entry("A", **half), unstated])
    refused = _resolve(lost, outcome="filled", broker_order_id="A, B")
    assert not refused["ok"] and "no filled quantity" in refused["error"]

    _book(monkeypatch, [_entry("A", **half), _entry("B", **rest)])
    assert _resolve(lost, outcome="filled", broker_order_id="A, B") == {
        "ok": True,
        "status": "complete",
    }
    assert _row(lost)["broker_order_id"] == "A"
    assert _row(lost)["filled_qty"] == 75
    assert _row(lost)["avg_fill_price"] == pytest.approx((30 * 101.5 + 45 * 100.0) / 75)


# ---------------------------------------------------------------------------
# A cancelled order whose filled quantity the broker does not state (Trade D759)
# ---------------------------------------------------------------------------


def _books(monkeypatch, *, net, trades=(), orders=None):
    """Order, trade and position books of a broker that states no filled quantity."""
    unstated = _entry(status="cancelled", action="BUY")
    del unstated["filled_quantity"]
    _book(monkeypatch, [unstated] if orders is None else orders)
    monkeypatch.setattr(
        order_dispatch, "fetch_tradebook", lambda *a: (True, {"data": list(trades)})
    )
    position = {"symbol": SYMBOL, "exchange": "NFO", "product": "NRML", "quantity": net}
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, {"data": [position]}))


@pytest.fixture
def stuck(lost):
    """The leg is short 75 and its exit (a buy) is working under a broker order id."""
    store.update_order(lost.order_id, status="complete", filled_qty=75, avg_fill_price=100.0)
    row = store.record_order(
        lost.run_id,
        leg_id=1,
        kind="exit",
        order={
            "symbol": SYMBOL,
            "exchange": "NFO",
            "action": "BUY",
            "qty": 75,
            "product": "NRML",
            "status": "open",
            "broker_order_id": "BRK-9",
        },
    )
    exit_id = row.id
    with state.run_state(lost.run_id) as live:
        live["legs"]["1"].update(
            entry_status="complete", status="open", qty=75, entry_price=100.0, exit_order_id=exit_id
        )
    return SimpleNamespace(sid=lost.sid, run_id=lost.run_id, order_id=exit_id)


def _exit_row(stuck):
    return next(r for r in store.list_orders(stuck.run_id) if r["id"] == stuck.order_id)


def test_a_cancel_with_nothing_filled_frees_the_leg_for_a_new_exit(stuck, monkeypatch):
    _books(monkeypatch, net=-150)  # a hand-held position: the app cannot prove the fill

    assert "outside these strategies" in _resolve(stuck, outcome="cancelled", filled_qty=0)["error"]
    result = _resolve(stuck, outcome="cancelled", filled_qty=0, confirm_extra_position=True)

    assert result == {"ok": True, "status": "cancelled"}
    assert _leg(stuck)["status"] == "open" and _leg(stuck)["qty"] == 75
    assert not _leg(stuck).get("exit_order_id")


def test_a_part_filled_cancel_leaves_only_the_rest_to_exit(stuck, monkeypatch):
    _books(monkeypatch, net=-50)

    result = _resolve(stuck, outcome="cancelled", filled_qty=25, average_price=90.0)

    assert result == {"ok": True, "status": "cancelled"}
    assert _leg(stuck)["qty"] == 50
    assert _exit_row(stuck)["filled_qty"] == 25


@pytest.mark.parametrize("bad", [None, "", "x", -1, 76, 1.5, True, float("nan"), float("inf")])
def test_a_filled_quantity_outside_the_order_is_refused(stuck, monkeypatch, bad):
    _books(monkeypatch, net=-150)

    assert not _resolve(stuck, outcome="cancelled", filled_qty=bad, average_price=90.0)["ok"]
    assert _exit_row(stuck)["status"] == "open"


@pytest.mark.parametrize(
    ("books", "filled", "needle"),
    [
        ({"net": -150}, 25, "average fill price"),
        ({"net": -50, "trades": [{"orderid": "BRK-9", "quantity": 25}]}, 0, "trade book shows 25"),
        # The broker is short only 50: saying nothing filled would later buy back 75.
        ({"net": -50}, 0, "position book shows -50"),
        ({"net": -75, "orders": [_entry(status="open", action="BUY")]}, 0, "Cancel it"),
        ({"net": -75, "orders": []}, 0, "does not list order BRK-9"),
    ],
)
def test_a_figure_the_brokers_books_contradict_is_refused(
    stuck, monkeypatch, books, filled, needle
):
    _books(monkeypatch, **books)

    result = _resolve(stuck, outcome="cancelled", filled_qty=filled)

    assert not result["ok"] and needle in result["error"]
    assert _exit_row(stuck)["status"] == "open" and _leg(stuck)["qty"] == 75


def test_a_filled_quantity_the_broker_states_wins(stuck, monkeypatch):
    stated = _entry(status="cancelled", action="BUY", filled_quantity=50, average_price=90.0)
    _books(monkeypatch, net=-25, orders=[stated])

    result = _resolve(stuck, outcome="cancelled", filled_qty=0)

    assert result == {"ok": True, "status": "cancelled"}
    assert _leg(stuck)["qty"] == 25


def test_an_entry_cannot_claim_more_than_the_broker_holds(lost, monkeypatch):
    store.update_order(lost.order_id, status="open", broker_order_id="BRK-9")
    store.get_order(lost.order_id).product = "NRML"
    store.db_session.commit()
    unstated = _entry(status="cancelled")
    del unstated["filled_quantity"]
    _books(monkeypatch, net=0, orders=[unstated])

    assert not _resolve(lost, outcome="cancelled", filled_qty=75, average_price=100.0)["ok"]
    assert _resolve(lost, outcome="cancelled", filled_qty=0) == {"ok": True, "status": "cancelled"}
    assert _leg(lost)["status"] == "rejected"


@pytest.mark.parametrize(("net", "filled"), [(-75, 75), (-75, 25)])
def test_an_overstated_fill_cannot_drop_the_stop_of_a_held_position(
    stuck, monkeypatch, net, filled
):
    # The broker is still short the whole 75: nothing traded, whatever was typed.
    _books(monkeypatch, net=net)

    result = _resolve(stuck, outcome="cancelled", filled_qty=filled, average_price=90.0)

    assert not result["ok"] and "position book shows -75" in result["error"]
    assert _exit_row(stuck)["status"] == "open" and _leg(stuck)["qty"] == 75


def test_an_entry_the_broker_holds_cannot_be_settled_as_nothing_filled(lost, monkeypatch):
    store.update_order(lost.order_id, status="open", broker_order_id="BRK-9")
    store.get_order(lost.order_id).product = "NRML"
    store.db_session.commit()
    unstated = _entry(status="cancelled")
    del unstated["filled_quantity"]
    _books(monkeypatch, net=-75, orders=[unstated])

    assert not _resolve(lost, outcome="cancelled", filled_qty=0)["ok"]
    assert _leg(lost)["entry_status"] != "cancelled"


def test_a_flips_outgoing_side_counts_as_held(stuck, monkeypatch):
    # Short 75 still being bought back while the new long 75 fills: the broker nets to 0.
    with state.run_state(stuck.run_id) as live:
        leg = live["legs"]["1"]
        leg["superseded"] = {
            "position": "S",
            "qty": 75,
            "position_ref": leg.get("position_ref"),
            "exit_order_id": stuck.order_id,
        }
        leg.update(position="B", exit_order_id=None, position_ref="new-side")
    _books(monkeypatch, net=0)

    assert not _resolve(stuck, outcome="cancelled", filled_qty=75, average_price=90.0)["ok"]
    assert _resolve(stuck, outcome="cancelled", filled_qty=0) == {"ok": True, "status": "cancelled"}
    assert _leg(stuck)["superseded"]["qty"] == 75


def _other_short(product):
    """A second running strategy short 75 of the same contract, its exit (a buy) stuck as BRK-10."""
    created, error = store.create_strategy(
        USER,
        {
            "name": "Lost reply other",
            "underlying": "NIFTY",
            "underlying_exchange": "NSE_INDEX",
            "universe_tab": "weekly_monthly",
            "legs": [{"id": 1, "segment": "options", "position": "S", "lots": 1}],
        },
    )
    assert error is None, error
    run = store.create_run(created["id"], "sandbox", "zerodha")
    order = {"symbol": SYMBOL, "exchange": "NFO", "qty": 75, "product": product}
    entry_id = store.record_order(
        run.id, leg_id=1, kind="entry", order={**order, "action": "SELL", "status": "complete"}
    ).id
    exit_id = store.record_order(
        run.id,
        leg_id=1,
        kind="exit",
        order={**order, "action": "BUY", "status": "open", "broker_order_id": "BRK-10"},
    ).id
    run_id = run.id
    assert store.set_strategy_status(created["id"], "running", run_id)
    state.init_run_state(
        run_id,
        created["id"],
        [{"leg_id": 1, "position": "S", "symbol": SYMBOL, "exchange": "NFO", "quantity": 75}],
    )
    with state.run_state(run_id) as live:
        live["legs"]["1"].update(
            entry_status="complete",
            status="open",
            qty=75,
            entry_price=100.0,
            entry_order_id=entry_id,
            exit_order_id=exit_id,
        )
    return SimpleNamespace(sid=created["id"], run_id=run_id, order_id=exit_id)


def _cancelled(orderid, **over):
    order = _entry(orderid, status="cancelled", action="BUY", **over)
    if "filled_quantity" not in over:
        del order["filled_quantity"]
    return order


def test_two_part_filled_stuck_cancels_on_one_contract_do_not_block_each_other(stuck, monkeypatch):
    other = _other_short("NRML")
    # Each exit bought back 25 of 75, so the broker is short 100 and the runs still claim 150.
    _books(monkeypatch, net=-100, orders=[_cancelled("BRK-9"), _cancelled("BRK-10")])

    # The most this pair can explain is 50 of this order: 75 filled would drop a held stop.
    assert (
        "outside"
        in _resolve(stuck, outcome="cancelled", filled_qty=75, average_price=90.0)["error"]
    )
    assert _resolve(stuck, outcome="cancelled", filled_qty=25, average_price=90.0)["ok"]
    assert _leg(stuck)["qty"] == 50
    # The last one is held to the whole book again: 0 would exit 125 of 100 held.
    assert not _resolve(other, outcome="cancelled", filled_qty=0)["ok"]
    assert _resolve(other, outcome="cancelled", filled_qty=25, average_price=90.0)["ok"]
    assert _leg(other)["qty"] == 50


@pytest.mark.parametrize(
    "sibling",
    [
        None,  # still working at the broker: it can still fill, so its 75 stays claimed
        _cancelled("BRK-10", filled_quantity=0),  # stated: folds by itself, nothing unknown
    ],
)
def test_only_a_sibling_cancel_with_no_stated_fill_loosens_the_check(stuck, monkeypatch, sibling):
    _other_short("NRML")
    sibling = sibling or _entry("BRK-10", status="open", action="BUY")
    _books(monkeypatch, net=-100, orders=[_cancelled("BRK-9"), sibling])

    result = _resolve(stuck, outcome="cancelled", filled_qty=25, average_price=90.0)

    assert not result["ok"] and "position book shows -100" in result["error"]


def test_a_stuck_sibling_never_lets_the_exits_exceed_what_is_held(stuck, monkeypatch):
    _other_short("NRML")
    # Only 25 held: the 75 - 25 = 50 this run would go on to exit is more than that.
    _books(monkeypatch, net=-25, orders=[_cancelled("BRK-9"), _cancelled("BRK-10")])

    result = _resolve(stuck, outcome="cancelled", filled_qty=25, average_price=90.0)

    assert not result["ok"] and "position book shows -25" in result["error"]


def test_another_products_holding_is_not_counted(stuck, monkeypatch):
    _other_short("MIS")
    _books(monkeypatch, net=-75)  # the NRML book: this run's 75 only

    assert _resolve(stuck, outcome="cancelled", filled_qty=0) == {"ok": True, "status": "cancelled"}
