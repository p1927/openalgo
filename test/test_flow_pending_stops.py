"""Fork (Trade D832): a stop behind a resting entry is held, then placed for what fills."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_flow_partial_legs import CE
from test_flow_protective_stops import LEG, _book, _entry, _short, _stop

import services.flow_executor_service as flow
import services.flow_pending_stops_service as pending
from database import flow_db
from events.order_events import OrderUpdateEvent
from services.flow_openalgo_client import FlowOpenAlgoClient


@pytest.fixture
def held(monkeypatch):
    """A resting SELL CE entry with a BUY CE SL-M stop wired after it; the entry's book row is
    ``book`` (status, filled), and every pending stop is in the real table."""
    flow_db.init_db()
    flow_db.db_session.query(flow_db.FlowPendingStop).delete()
    flow_db.db_session.commit()
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE), resting=True)
    book = {"status": "open", "filled": 0}
    told = []

    def order_row(self, order_id):
        data = {**LEG, "symbol": CE, "action": "SELL", "order_status": book["status"]}
        return {"status": "success", "data": {**data, "filled_quantity": book["filled"]}}

    monkeypatch.setattr(FlowOpenAlgoClient, "get_order_status", order_row)
    monkeypatch.setattr(pending, "_tell", lambda stop, subject, text: told.append(subject))
    edge_map = {"s": [{"source": "s", "target": "a"}], "a": [{"source": "a", "target": "c"}]}
    context = flow.WorkflowContext()
    client = FlowOpenAlgoClient("k")
    client.workflow_id = 9
    executor = flow.NodeExecutor(client, context, [])
    nodes = [{"id": "s", "type": "start", "data": {}}, _entry("a", CE), _stop("c", CE)]
    flow.execute_node_chain("s", nodes, edge_map, {}, executor, context, {})
    message = " ".join(e["message"] for e in executor.errors)
    return SimpleNamespace(sent=sent, book=book, told=told, message=message)


def _rows():
    return flow_db.get_pending_stops()


def _stops(h):
    return h.sent.count(("BUY", CE))


def test_a_stop_behind_a_resting_entry_is_held_not_sent(held):
    assert _stops(held) == 0
    (row,) = _rows()
    assert row["asked_qty"] == 130 and row["placed_qty"] == 0
    assert row["entry_key"] == (CE, "NFO", "NRML", "SELL")
    assert row["analyze"] is False and row["api_key"] == "k"


@pytest.mark.parametrize("status", ["open", "trigger pending"])  # a breakout (SL) entry too
def test_nothing_is_placed_while_the_entry_is_unfilled(held, status):
    (row,) = _rows()
    held.book.update(status=status)
    assert pending.reconcile(row["id"]) == "waiting"
    assert _stops(held) == 0


def test_the_stop_goes_once_when_the_entry_fills_and_a_repeated_update_adds_none(held):
    (row,) = _rows()
    held.book.update(status="complete", filled=130)
    assert pending.reconcile(row["id"]) == "done"
    assert pending.reconcile(row["id"]) == "gone"  # the row is done: a second update does nothing
    assert _stops(held) == 1
    assert _rows() == []


def test_a_part_fill_is_stopped_for_the_part_and_the_rest_when_it_fills(held):
    (row,) = _rows()
    held.book.update(status="open", filled=65)
    assert pending.reconcile(row["id"]) == "placed"
    assert pending.reconcile(row["id"]) == "waiting"  # the same 65 is not stopped again
    assert _stops(held) == 1
    assert _rows()[0]["placed_qty"] == 65
    held.book.update(status="complete", filled=130)
    assert pending.reconcile(row["id"]) == "done"
    assert _stops(held) == 2
    assert _rows() == []


@pytest.mark.parametrize("status", ["rejected", "cancelled", "expired"])
def test_an_entry_that_dies_unfilled_drops_the_stop(held, status):
    (row,) = _rows()
    held.book.update(status=status, filled=0)
    assert pending.reconcile(row["id"]) == "dropped"
    assert _stops(held) == 0
    assert _rows() == []


def test_a_cancelled_part_fill_keeps_the_stop_for_what_filled(held):
    (row,) = _rows()
    held.book.update(status="cancelled", filled=65)
    assert pending.reconcile(row["id"]) == "done"
    assert _stops(held) == 1
    assert _rows() == []


def test_an_order_update_places_the_stop_without_the_timer(held, monkeypatch):
    monkeypatch.setattr(pending, "_pool", SimpleNamespace(submit=lambda fn, *a: fn(*a)))
    monkeypatch.setattr("utils.db_sessions.remove_all_scoped_sessions", lambda: None)
    held.book.update(status="complete", filled=130)
    pending.on_order_update(OrderUpdateEvent(orderid="O1", symbol=CE, order_status="complete"))
    assert _stops(held) == 1


def test_an_update_for_another_order_does_nothing(held, monkeypatch):
    monkeypatch.setattr(pending, "_pool", SimpleNamespace(submit=lambda fn, *a: fn(*a)))
    held.book.update(status="complete", filled=130)
    pending.on_order_update(OrderUpdateEvent(orderid="other", symbol=CE, order_status="complete"))
    assert _stops(held) == 0


def test_a_restart_between_entry_and_fill_is_reconciled_from_the_table(held):
    """No in-memory state: the timer's pass (also run at startup) finds the row and places."""
    pending._locks.clear()
    held.book.update(status="complete", filled=130)
    assert pending.reconcile_all() == 1
    assert _stops(held) == 1


def test_an_unreadable_entry_is_told_once_it_has_waited_an_hour(held, monkeypatch):
    (row,) = _rows()
    monkeypatch.setattr(pending, "_read", lambda client, order_id: None)
    assert pending.reconcile(row["id"]) == "waiting"
    flow_db.update_pending_stop(row["id"], created_at=datetime.now(UTC) - timedelta(hours=2))
    assert pending.reconcile(row["id"]) == "unread"
    assert held.told == ["A held Flow stop cannot read its entry"]
    assert _stops(held) == 0


def test_a_stop_the_proof_refuses_is_retried_then_given_up_and_told(held, monkeypatch):
    (row,) = _rows()
    held.book.update(status="complete", filled=130)
    monkeypatch.setattr("services.reduce_only_service._positions", lambda *a: [])  # nothing to reduce
    results = [pending.reconcile(row["id"]) for _ in range(5)]
    assert results == ["retry"] * 4 + ["dropped"]
    assert _stops(held) == 0
    assert held.told == ["A held Flow stop was given up"]
    assert _rows() == []


def test_a_stop_is_sent_as_before_when_it_cannot_be_held(monkeypatch):
    """No workflow id (or a failed write): the stop goes with the entry, never silently lost."""
    client = SimpleNamespace(workflow_id=None, api_key="k", analyze=False)
    assert pending.defer_stop(client, ["O1"], (CE, "NFO", "NRML", "SELL"), {"symbol": CE}, 130) is None
