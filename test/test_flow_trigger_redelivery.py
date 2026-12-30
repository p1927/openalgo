"""Fork (Trade): order-placing Flow triggers must neither drop a fill, run twice for one, nor re-send after a restart."""

import threading
import time
from types import SimpleNamespace

import pytest

import database.flow_db as flow_db
import services.flow_executor_service as executor
import services.flow_openalgo_client as client_mod
from services import flow_order_update_monitor_service as orders
from services import flow_price_monitor_service as prices


def _event(orderid, status="complete", filled=1):
    return SimpleNamespace(
        orderid=orderid,
        order_status=status,
        symbol="SBIN",
        exchange="NSE",
        average_price=800.0,
        rejection_reason="",
        request_data={"user_id": "u"},
        stated_fill=lambda: {"filled_quantity": filled},
    )


def _wait(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not condition():
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def monitor(monkeypatch):
    mon = orders.flow_order_update_monitor
    monkeypatch.setattr(mon, "_workflow_is_active", lambda _id: True)
    yield mon
    mon.remove_watch(901)


def _watch(mon, trigger="every_time"):
    mon.add_watch(901, "k", symbol="SBIN", trigger=trigger, user_id="u")
    return mon.get_watch(901)


def _fake_runs(monkeypatch, gate=None, placed=()):
    runs = []

    def fake(workflow_id, webhook_data=None, api_key=None, **kwargs):
        runs.append(webhook_data["orderid"])
        if gate and len(runs) == 1:
            gate.wait(5)
        return {"status": "success", "orderids": list(placed)}

    monkeypatch.setattr(executor, "execute_workflow", fake)
    return runs


def test_a_fill_arriving_during_a_run_is_run_after_it(monitor, monkeypatch):
    gate = threading.Event()
    runs = _fake_runs(monkeypatch, gate)
    watch = _watch(monitor)
    monitor._on_order_update(_event("2001"))
    _wait(lambda: runs == ["2001"])
    monitor._on_order_update(_event("2002"))
    gate.set()
    _wait(lambda: runs == ["2001", "2002"] and not watch.triggered)


def test_the_same_fill_delivered_twice_runs_once(monitor, monkeypatch):
    runs = _fake_runs(monkeypatch)
    watch = _watch(monitor)
    monitor._on_order_update(_event("1001"))
    _wait(lambda: not watch.triggered)
    monitor._on_order_update(_event("1001", filled=None))  # the postback's copy of a finished order
    monitor._on_order_update(_event("1002"))
    _wait(lambda: runs == ["1001", "1002"] and not watch.triggered)


def test_the_runs_own_order_does_not_trigger_it_again(monitor, monkeypatch):
    gate = threading.Event()
    runs = _fake_runs(monkeypatch, gate, placed=["3002"])
    watch = _watch(monitor)
    monitor._on_order_update(_event("3001"))
    _wait(lambda: runs == ["3001"])
    monitor._on_order_update(_event("3002"))  # the run's own order fills before the run ends
    gate.set()
    _wait(lambda: not watch.triggered)
    assert runs == ["3001"]


def test_a_fill_colliding_with_a_manual_run_waits_for_it(monitor, monkeypatch):
    answers = [{"status": "error", "already_running": True}, {"status": "success"}]
    runs = []

    def fake(workflow_id, webhook_data=None, api_key=None, **kwargs):
        runs.append(webhook_data["orderid"])
        return answers.pop(0)

    monkeypatch.setattr(executor, "execute_workflow", fake)
    watch = _watch(monitor)
    monitor._on_order_update(_event("4001"))
    _wait(lambda: runs == ["4001", "4001"] and not watch.triggered)


def test_the_client_reports_before_its_first_send_and_keeps_the_order_ids():
    calls = []

    @client_mod._notes_a_send
    def send(self, result):
        calls.append("send")
        return result

    client = SimpleNamespace(
        sent_orders=False, placed_orderids=set(), before_first_send=lambda: calls.append("retire"),
        _note_own_orders=lambda result: None,
    )
    send(client, {"status": "success", "orderid": "1"})
    send(client, {"status": "success", "results": [{"orderid": "2", "split_results": [{"orderid": 3}]}]})
    send(client, {"status": "success", "orderids": ["4"]})
    assert calls == ["retire", "send", "send", "send"]
    assert client.placed_orderids == {"1", "2", "3", "4"}


@pytest.mark.parametrize("kind", ["price", "order"])
def test_a_one_shot_trigger_is_spent_before_its_first_order_leaves(monkeypatch, kind):
    """A restart while the run is still waiting must not re-arm it and send the order again."""
    spent = []
    monkeypatch.setattr(flow_db, "deactivate_workflow", lambda wid: spent.append(wid))
    seen_mid_run = []

    def fake(workflow_id, webhook_data=None, api_key=None, on_first_send=None):
        on_first_send()
        seen_mid_run.append(list(spent))  # the process could die from here on
        return {"status": "success"}

    monkeypatch.setattr(executor, "execute_workflow", fake)
    if kind == "price":
        mon = prices.flow_price_monitor
        monkeypatch.setattr(mon, "_workflow_is_active", lambda _id: True)
        alert = prices.PriceAlert(
            workflow_id=902, symbol="SBIN", exchange="NSE", condition="greater_than",
            target_price=1.0, price_lower=None, price_upper=None, percentage=None, api_key="k",
        )
        monkeypatch.setitem(mon._alerts, 902, alert)
        mon._trigger_workflow(alert, 2.0)
    else:
        mon = orders.flow_order_update_monitor
        monkeypatch.setattr(mon, "_workflow_is_active", lambda _id: True)
        mon.add_watch(902, "k", symbol="SBIN", user_id="u")
        mon._on_order_update(_event("5001"))
    _wait(lambda: seen_mid_run == [[902]])


def test_fills_queued_behind_a_run_count_toward_the_runaway_cap(monitor, monkeypatch):
    """One claim drains the whole queue, so the cap counts queued fills, not claims."""
    gate = threading.Event()
    runs = _fake_runs(monkeypatch, gate)
    stopped = []
    monkeypatch.setattr(monitor, "_stop_runaway", lambda watch, event: stopped.append(event.orderid))
    watch = _watch(monitor)
    for i in range(orders._MAX_RUNS + 1):
        monitor._on_order_update(_event(f"6{i:03}"))
    gate.set()
    _wait(lambda: not watch.triggered)
    assert stopped == [f"6{orders._MAX_RUNS:03}"]
    assert len(runs) == orders._MAX_RUNS
