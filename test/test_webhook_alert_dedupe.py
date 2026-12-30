"""A resent Chartink or Flow webhook alert places no second order, when the sender opts in.

Opt-in only: a ``dedupe_id`` the sender writes into the alert, or ``?dedupe=triggered_at``
on the address (Chartink's own stamp, whose body a trader cannot edit). Without either,
every delivery runs as before. The orders and the workflow run are fakes.
"""

import threading
from types import SimpleNamespace

import pytest
from flask import Flask

import blueprints.chartink as chartink
import blueprints.flow as flow
import database.flow_db as flow_db
import restx_api  # noqa: F401 - imported first, as the app does, to settle its import cycle
import services.flow_executor_service as executor
from database.engine_factory import create_db_engine
from limiter import limiter
from utils.lazy import LazyInit


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Both webhooks over fake strategies, a fake order queue and a fake workflow run."""
    world = SimpleNamespace(orders=[], runs=[], result={"status": "success"}, now=1000.0)
    try:
        import services.webhook_alert_dedupe as dedupe
    except ImportError:  # before the fix there is nothing to isolate
        dedupe = None
    if dedupe:
        url = f"sqlite:///{tmp_path / 'dedupe.db'}"
        monkeypatch.setattr(dedupe, "_engine", LazyInit(lambda: create_db_engine(url), "test"))
        monkeypatch.setattr(dedupe, "_pending", set())
        monkeypatch.setattr(dedupe.time, "time", lambda: world.now)
    world.dedupe = dedupe

    strategy = SimpleNamespace(
        id=7, user_id="u", name="chartink_scan", is_active=True, is_intraday=False
    )
    mapping = SimpleNamespace(
        chartink_symbol="SBIN", exchange="NSE", product_type="MIS", quantity=10
    )
    monkeypatch.setattr(chartink, "get_strategy_by_webhook_id", lambda _id: strategy)
    monkeypatch.setattr(chartink, "get_symbol_mappings", lambda _id: [mapping])
    monkeypatch.setattr(chartink, "get_api_key_for_tradingview", lambda _user: "key")
    monkeypatch.setattr(chartink, "queue_order", lambda end, payload: world.orders.append(payload))

    workflow = SimpleNamespace(
        id=3,
        name="wf",
        nodes=[],
        webhook_enabled=True,
        is_active=True,
        webhook_auth_type="payload",
        webhook_secret="s",
    )

    def run(workflow_id, webhook_data=None, api_key=None):
        world.runs.append(webhook_data)
        return world.result

    monkeypatch.setattr(flow_db, "get_workflow_by_webhook_token", lambda _token: workflow)
    monkeypatch.setattr(flow_db, "get_workflow_api_key", lambda _workflow: "key")
    monkeypatch.setattr(flow, "_execution_blocked", lambda _workflow: None)
    monkeypatch.setattr(executor, "execute_workflow", run)

    app = Flask(__name__)
    app.config["RATELIMIT_ENABLED"] = False
    limiter.init_app(app)
    app.register_blueprint(chartink.chartink_bp)
    app.register_blueprint(flow.flow_bp)
    world.client = app.test_client()
    return world


def scan(name="BUY scan", **extra):
    return {"scan_name": name, "stocks": "SBIN", "triggered_at": "2:34 pm", **extra}


def alert(**extra):
    return {"secret": "s", "action": "BUY", **extra}


CHARTINK = "/chartink/webhook/w"
FLOW = "/flow/webhook/t"
OPTED_IN = [
    pytest.param(CHARTINK + "?dedupe=triggered_at", scan(), id="chartink-stamp"),
    pytest.param(CHARTINK, scan(dedupe_id="a1"), id="chartink-id"),
    pytest.param(FLOW, alert(dedupe_id="a1"), id="flow-id"),
    pytest.param(FLOW + "?dedupe=triggered_at", alert(triggered_at="2:34 pm"), id="flow-stamp"),
]


def placed(world):
    return len(world.orders) + len(world.runs)


@pytest.mark.parametrize("url,body", OPTED_IN)
def test_a_resent_alert_is_answered_and_places_nothing(world, url, body):
    first = world.client.post(url, json=body)
    again = world.client.post(url, json=body)

    assert placed(world) == 1
    assert first.status_code == again.status_code == 200
    assert again.get_json()["duplicate"] is True
    assert "nothing was placed" in again.get_json()["message"]


@pytest.mark.parametrize(
    "url,body",
    [
        pytest.param(CHARTINK, scan(), id="chartink-plain"),
        pytest.param(FLOW, alert(), id="flow-plain"),
        pytest.param(FLOW, alert(triggered_at="2:34 pm"), id="flow-stamp-not-asked"),
        pytest.param(FLOW, alert(id="Long", time="t"), id="flow-other-fields"),
        pytest.param(FLOW, alert(dedupe_id=" "), id="flow-blank-id"),
        pytest.param(CHARTINK + "?dedupe=triggered_at", scan(triggered_at=""), id="no-stamp"),
    ],
)
def test_without_an_id_every_delivery_runs_as_before(world, url, body):
    world.client.post(url, json=body)
    world.client.post(url, json=body)

    assert placed(world) == 2


@pytest.mark.parametrize("url,body", OPTED_IN)
def test_a_different_signal_is_never_suppressed(world, url, body):
    world.client.post(url, json=body)
    changed = {"stocks": "SBIN,TCS"} if "stocks" in body else {"action": "SELL"}
    world.client.post(url, json={**body, **changed})

    assert placed(world) == 2


@pytest.mark.parametrize("name", ["SELL scan", "COVER scan"])
def test_a_chartink_exit_is_never_suppressed(world, name):
    world.client.post(CHARTINK, json=scan(name, dedupe_id="x"))
    world.client.post(CHARTINK, json=scan(name, dedupe_id="x"))

    assert len(world.orders) == 2


def test_the_window_is_bounded(world):
    world.client.post(FLOW, json=alert(dedupe_id="a1"))
    world.now += 301
    world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert len(world.runs) == 2


def test_it_is_remembered_across_a_restart(world):
    world.client.post(FLOW, json=alert(dedupe_id="a1"))
    world.dedupe._pending.clear()  # a new process keeps only what is on disk
    again = world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert len(world.runs) == 1
    assert again.get_json()["duplicate"] is True


@pytest.mark.parametrize("failure", [{"status": "error"}, {"status": "error", "busy": True}])
def test_a_run_that_failed_can_be_sent_again(world, failure):
    world.result = failure
    world.client.post(FLOW, json=alert(dedupe_id="a1"))
    world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert len(world.runs) == 2


def test_a_copy_arriving_mid_run_is_told_to_try_again(world, monkeypatch):
    answers = []

    def run(workflow_id, webhook_data=None, api_key=None):
        world.runs.append(webhook_data)
        answers.append(world.client.post(FLOW, json=alert(dedupe_id="a1")))
        return {"status": "success"}

    monkeypatch.setattr(executor, "execute_workflow", run)
    world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert len(world.runs) == 1
    assert answers[0].status_code == 409


@pytest.mark.parametrize("status,runs", [("success", 1), ("error", 2)])
def test_a_background_run_is_remembered_only_once_it_succeeds(world, monkeypatch, status, runs):
    import utils.runtime
    import utils.shared_executors

    def locked(workflow_id, webhook_data=None, api_key=None):
        world.runs.append(webhook_data)
        return {"status": status}

    inline = SimpleNamespace(submit=lambda function, *args: function(*args))
    monkeypatch.setattr(utils.runtime, "gthread_active", lambda: True)
    monkeypatch.setattr(utils.shared_executors, "get_executor", lambda *_: inline)
    monkeypatch.setattr(executor, "workflow_runs_in_background", lambda _nodes: True)
    monkeypatch.setattr(executor, "_execute_workflow_locked", locked)

    world.client.post(FLOW, json=alert(dedupe_id="a1"))
    world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert len(world.runs) == runs


def test_an_unreadable_store_never_drops_an_alert(world, monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path / 'no' / 'dir.db'}"
    monkeypatch.setattr(world.dedupe, "_engine", LazyInit(lambda: create_db_engine(url), "test"))

    world.client.post(FLOW, json=alert(dedupe_id="a1"))
    world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert len(world.runs) == 2


def test_a_failed_run_that_sent_an_order_is_not_run_again(world):
    """A resend would send the accepted orders a second time."""
    world.result = {"status": "error", "errors": [{"message": "leg 2"}], "orders_sent": True}
    first = world.client.post(FLOW, json=alert(dedupe_id="a1"))
    again = world.client.post(FLOW, json=alert(dedupe_id="a1"))

    assert first.status_code == 502
    assert again.get_json()["duplicate"] is True
    assert len(world.runs) == 1


def test_two_threads_build_the_store_engine_once(monkeypatch):
    """The second caller lands while the first is still building it."""
    import services.webhook_alert_dedupe as dedupe

    built, got, others = [], [], []

    def build(*_args):
        engine = object()
        built.append(engine)
        if len(built) == 1:
            others.append(threading.Thread(target=lambda: got.append(dedupe._db())))
            others[0].start()
            others[0].join(2)  # ends early only if it did not wait for this build
        return engine

    monkeypatch.setattr(dedupe, "create_db_engine", build)
    monkeypatch.setattr(dedupe, "_seen", SimpleNamespace(create=lambda *a, **k: None))
    dedupe._engine.reset()  # the module's own instance, forgotten again below

    mine = dedupe._db()
    others[0].join(30)

    dedupe._engine.reset()

    assert len(built) == 1
    assert got == [mine]
