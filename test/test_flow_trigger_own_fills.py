"""Fork (Trade): the fill of an order a workflow sent must not run that workflow again."""

import pytest

from events.order_events import OrderUpdateEvent
from services import flow_order_update_monitor_service as monitor_service
from services.flow_openalgo_client import FlowOpenAlgoClient


class _Now:
    def submit(self, fn):
        fn()


@pytest.fixture
def flow(monkeypatch):
    """One every-time SBIN watch whose run sells 10 through the real Flow client."""
    monitor = monitor_service.get_flow_order_update_monitor()
    sent, told = [], []

    def place_order(order_data, api_key=None):
        sent.append(order_data)
        return True, {"status": "success", "orderid": f"own-{len(sent)}"}, 200

    def execute_workflow(workflow_id, webhook_data=None, api_key=None):
        client = FlowOpenAlgoClient(api_key)
        client.workflow_id = workflow_id
        client.place_order("SBIN", "NSE", "SELL", 10)
        return {"status": "success"}

    monkeypatch.setattr("services.place_order_service.place_order", place_order)
    monkeypatch.setattr("services.flow_executor_service.execute_workflow", execute_workflow)
    monkeypatch.setattr(monitor_service, "_WORKFLOW_POOL", _Now())
    monkeypatch.setattr(monitor, "_workflow_is_active", lambda workflow_id: True)
    monkeypatch.setattr("database.flow_db.deactivate_workflow", told.append)
    monkeypatch.setattr(monitor, "_sent", {}, raising=False)
    monitor.add_watch(7, "k", symbol="SBIN", trigger="every_time", user_id="u")

    def fill(orderid):
        monitor._on_order_update(
            OrderUpdateEvent(
                orderid=orderid,
                symbol="SBIN",
                exchange="NSE",
                order_status="complete",
                filled_quantity=10,
                request_data={"user_id": "u"},
            )
        )

    yield fill, sent, told, monitor
    monitor.remove_watch(7)


def test_own_fill_does_not_run_the_workflow_again(flow):
    fill, sent, _, _ = flow
    fill("buy-1")
    for _ in range(5):
        fill(f"own-{len(sent)}")
    assert len(sent) == 1


def test_another_order_still_runs_it(flow):
    fill, sent, _, _ = flow
    fill("buy-1")
    fill("buy-2")
    assert len(sent) == 2


def test_leg_and_slice_ids_are_own(flow):
    fill, sent, _, monitor = flow
    monitor.note_sent(7, {"results": [{"orderid": "leg"}, {"split_results": [{"orderid": 42}]}]})
    fill("leg")
    fill("42")
    assert sent == []


def test_a_watch_that_keeps_firing_is_stopped(flow):
    """Lost replies leave no id to filter: the run cap ends it and deactivates the workflow."""
    fill, sent, told, monitor = flow
    for i in range(monitor_service._MAX_RUNS + 3):
        fill(f"unknown-{i}")
    assert len(sent) == monitor_service._MAX_RUNS
    assert told == [7]
    assert monitor.get_watch(7) is None


def test_an_event_whose_run_never_started_does_not_count_toward_the_cap(flow, monkeypatch):
    """A fill colliding with another run answers 'already running', waits and counts once."""
    fill, sent, told, monitor = flow
    run = []

    def execute_workflow(workflow_id, webhook_data=None, api_key=None):
        run.append(webhook_data["orderid"])
        if run.count(webhook_data["orderid"]) == 1:
            return {"status": "error", "already_running": True}
        return {"status": "success"}

    monkeypatch.setattr("services.flow_executor_service.execute_workflow", execute_workflow)
    monkeypatch.setattr(monitor_service.time, "sleep", lambda _s: None)
    for i in range(monitor_service._MAX_RUNS):
        fill(f"unknown-{i}")
    assert len(run) == 2 * monitor_service._MAX_RUNS
    assert told == []
