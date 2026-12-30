"""A repeat of an ``idempotency_key`` places nothing; no key and a new key behave as before.

The real routes, schemas and store; the order services are fakes, so no broker is reached.
"""

import threading
import uuid

import pytest
from flask import Flask

import blueprints.flow as flow_blueprint
import blueprints.scalping as scalping_blueprint
import utils.session
from database import action_center_db, idempotency_db
from database.order_mode import OrderMode
from limiter import limiter
from restx_api import api_v1_bp, idempotency_key
from restx_api import basket_order as basket_route
from restx_api import options_multiorder as multiorder_route
from restx_api import options_order as options_route
from restx_api import place_order as place_route
from restx_api import place_smart_order as smart_route
from restx_api import split_order as split_route
from services import order_router_service as router

ORDER = {
    "apikey": "k",
    "strategy": "s",
    "exchange": "NSE",
    "symbol": "SBIN",
    "action": "BUY",
    "quantity": 1,
}
LEG = {"symbol": "SBIN", "exchange": "NSE", "action": "BUY", "quantity": 1}
OPTION_LEG = {"offset": "ATM", "option_type": "CE", "action": "BUY", "quantity": 75}
OPTION = {"apikey": "k", "strategy": "s", "underlying": "NIFTY", "exchange": "NSE_INDEX"}

ROUTES = {
    "placeorder": (place_route, "place_order", ORDER),
    "placesmartorder": (smart_route, "place_smart_order", {**ORDER, "position_size": 1}),
    "basketorder": (
        basket_route,
        "place_basket_order",
        {"apikey": "k", "strategy": "s", "orders": [LEG]},
    ),
    "splitorder": (split_route, "split_order", {**ORDER, "quantity": 2, "splitsize": 1}),
    "optionsorder": (
        options_route,
        "place_options_order",
        {**OPTION, **OPTION_LEG, "expiry_date": "28OCT25"},
    ),
    "optionsmultiorder": (
        multiorder_route,
        "place_options_multiorder",
        {**OPTION, "legs": [{**OPTION_LEG, "expiry_date": "28OCT25"}]},
    ),
}

PLACED = (True, {"status": "success", "orderid": "1"}, 200)


class Broker:
    """Stands in for an order service: counts sends and answers what the test set."""

    def __init__(self, *answers):
        self.sent = 0
        self.answers = list(answers) or [PLACED]
        self.entered = threading.Event()
        self.release = None

    def __call__(self, *args, **kwargs):
        self.sent += 1
        self.entered.set()
        if self.release is not None:
            assert self.release.wait(10)
        answer = self.answers[min(self.sent, len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def app(monkeypatch):
    idempotency_db.init_db()
    monkeypatch.setattr(idempotency_key, "verify_api_key", lambda key: "user")
    monkeypatch.setattr(basket_route, "get_analyze_mode", lambda: False)  # its crash handler
    app = Flask(__name__)
    app.config.update(SECRET_KEY="t", RATELIMIT_ENABLED=False, TESTING=True)
    limiter.init_app(app)
    app.register_blueprint(api_v1_bp)
    app.register_blueprint(flow_blueprint.flow_bp)
    app.register_blueprint(scalping_blueprint.scalping_bp)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def fake(monkeypatch, name, *answers):
    module, function, body = ROUTES[name]
    broker = Broker(*answers)
    monkeypatch.setattr(module, function, broker)
    return broker, body


def send(client, name, body, key=None):
    sent = body if key is None else {**body, "idempotency_key": key}
    return client.post(f"/api/v1/{name}", json=sent)


def new_key():
    return uuid.uuid4().hex


@pytest.mark.parametrize("name", list(ROUTES))
def test_lost_reply_retry_returns_the_first_result_and_places_nothing(client, monkeypatch, name):
    broker, body = fake(monkeypatch, name)
    key = new_key()
    first = send(client, name, body, key)
    again = send(client, name, body, key)
    assert broker.sent == 1
    assert first.status_code == again.status_code == 200
    assert again.get_json() == {**first.get_json(), "replayed": True}


@pytest.mark.parametrize("name", list(ROUTES))
def test_no_key_and_a_different_key_place_each_time(client, monkeypatch, name):
    broker, body = fake(monkeypatch, name)
    keys = (None, None, new_key(), new_key())
    for key in keys:
        response = send(client, name, body, key)
        assert response.status_code == 200
        assert "replayed" not in response.get_json()
    assert broker.sent == 4
    send(client, name, body, keys[-1])  # the control: the same key again is not an order
    assert broker.sent == 4


def test_a_repeat_while_the_first_is_running_places_nothing(app, monkeypatch):
    broker, body = fake(monkeypatch, "placeorder")
    broker.release = threading.Event()
    key = new_key()
    first: dict = {}
    thread = threading.Thread(
        target=lambda: first.update(r=send(app.test_client(), "placeorder", body, key))
    )
    thread.start()
    assert broker.entered.wait(10)
    during = send(app.test_client(), "placeorder", body, key)
    broker.release.set()
    thread.join(10)
    assert broker.sent == 1
    assert during.status_code == 503
    assert during.get_json()["outcome_unknown"] is True
    after = send(app.test_client(), "placeorder", body, key)
    assert after.get_json() == {**first["r"].get_json(), "replayed": True}


def test_only_one_of_many_simultaneous_claims_wins(app):
    key, barrier, won = new_key(), threading.Barrier(8), []

    def claim():
        barrier.wait()
        won.append(idempotency_db.claim("u:x", key, "f") is None)

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert sorted(won) == [False] * 7 + [True]


@pytest.mark.parametrize(
    "refusal",
    [
        (False, {"status": "error", "message": "no funds"}, 400),
        (True, {"status": "success", "results": [{"status": "error"}]}, 200),
    ],
    ids=["refused", "every-leg-refused"],
)
def test_a_definite_failure_may_be_retried(client, monkeypatch, refusal):
    broker, body = fake(monkeypatch, "basketorder", refusal, PLACED)
    key = new_key()
    send(client, "basketorder", body, key)
    retry = send(client, "basketorder", body, key)
    assert broker.sent == 2
    assert retry.get_json()["orderid"] == "1"
    send(client, "basketorder", body, key)
    assert broker.sent == 2


@pytest.mark.parametrize(
    "unknown",
    [
        (False, {"status": "error", "message": "no reply"}, 502),
        (
            True,
            {"status": "success", "results": [{"status": "error", "outcome_unknown": True}]},
            200,
        ),
        RuntimeError("died after the send"),
        # A sliced exit the broker took in part, then refused: an error, but not "nothing".
        (False, {"status": "error", "message": "refused", "closed_quantity": 1800}, 400),
        (
            True,
            {
                "status": "success",
                "results": [{"status": "error", "split_results": [{"orderid": "7"}]}],
            },
            200,
        ),
    ],
    ids=["no-broker-reply", "unclear-leg", "crash", "partly-sent-exit", "partly-sent-leg"],
)
def test_an_unknown_outcome_is_never_placed_again(client, monkeypatch, unknown):
    broker, body = fake(monkeypatch, "basketorder", unknown, PLACED)
    key = new_key()
    send(client, "basketorder", body, key)
    retry = send(client, "basketorder", body, key)
    assert broker.sent == 1
    assert retry.get_json().get("orderid") is None


def test_a_key_reused_for_another_order_sends_nothing(client, monkeypatch):
    broker, body = fake(monkeypatch, "placeorder")
    key = new_key()
    send(client, "placeorder", body, key)
    other = send(client, "placeorder", {**body, "quantity": 2}, key)
    assert (other.status_code, broker.sent) == (409, 1)


def test_nothing_is_sent_when_the_key_cannot_be_recorded(client, monkeypatch):
    broker, body = fake(monkeypatch, "placeorder")

    def broken(*args):
        raise OSError("disk full")

    monkeypatch.setattr(idempotency_db, "claim", broken)
    response = send(client, "placeorder", body, new_key())
    assert (response.status_code, broker.sent) == (409, 0)


def test_a_key_expires(client, monkeypatch):
    broker, body = fake(monkeypatch, "placeorder")
    key = new_key()
    send(client, "placeorder", body, key)
    send(client, "placeorder", body, key)
    assert broker.sent == 1
    monkeypatch.setattr(idempotency_db, "TTL_SECONDS", -1)
    send(client, "placeorder", body, key)
    assert broker.sent == 2


def test_a_key_is_remembered_in_the_database_file(client, monkeypatch):
    """What a restarted process reads: a second engine on the same file."""
    from sqlalchemy import text

    from database.engine_factory import create_db_engine

    _, body = fake(monkeypatch, "placeorder")
    key = new_key()
    send(client, "placeorder", body, key)
    with create_db_engine(str(idempotency_db.engine.url)).connect() as connection:
        status = connection.execute(
            text("SELECT status_code FROM order_idempotency_keys WHERE key = :k"), {"k": key}
        ).scalar()
    assert status == 200


def test_flow_run_now_runs_once_per_key(client, monkeypatch):
    runs = []

    def run(workflow, **kwargs):
        runs.append(1)
        return {"status": "success", "execution_id": len(runs)}

    monkeypatch.setattr(utils.session, "is_session_valid", lambda: True)
    monkeypatch.setattr("database.flow_db.get_workflow", lambda workflow_id: object())
    monkeypatch.setattr(flow_blueprint, "get_current_api_key", lambda: "k")
    monkeypatch.setattr(flow_blueprint, "_execution_blocked", lambda workflow: None)
    monkeypatch.setattr(flow_blueprint, "_run_or_start", run)
    with client.session_transaction() as session:
        session["user"] = "user"

    def execute(workflow_id, key=None):
        body = None if key is None else {"idempotency_key": key}
        return client.post(f"/flow/api/workflows/{workflow_id}/execute", json=body).get_json()

    key = new_key()
    assert execute(1, key) == {"status": "success", "execution_id": 1}
    assert execute(1, key) == {"status": "success", "execution_id": 1, "replayed": True}
    assert execute(2, key)["execution_id"] == 2  # another workflow's key is its own
    assert execute(1)["execution_id"] == 3
    assert execute(1, new_key())["execution_id"] == 4


def test_a_scalping_order_repeated_with_a_new_price_is_still_one_order(client, monkeypatch):
    sent = []

    def place(**kwargs):
        sent.append(1)
        return True, {"status": "success", "orderid": "1"}, 200

    monkeypatch.setattr(utils.session, "is_session_valid", lambda: True)
    monkeypatch.setattr("services.place_order_service.place_order", place)
    monkeypatch.setattr(scalping_blueprint, "get_api_key_for_tradingview", lambda user: "k")
    monkeypatch.setattr("database.scalping_db.track_symbol", lambda *a, **k: None)
    with client.session_transaction() as session:
        session["user"] = "user"

    order = {"symbol": "SBIN", "exchange": "NSE", "action": "BUY", "quantity": 1, "ltp": 800}
    key = new_key()
    first = client.post("/scalping/api/order", json={**order, "idempotency_key": key})
    again = client.post("/scalping/api/order", json={**order, "ltp": 801, "idempotency_key": key})
    assert first.status_code == 200, first.get_json()
    assert again.get_json()["replayed"] is True
    assert len(sent) == 1


@pytest.fixture
def semi_auto(app, monkeypatch):
    """The real route, service and Action Center queue for an account that approves each order."""
    action_center_db.init_db()
    monkeypatch.setattr(router, "verify_api_key", lambda key: "user")
    monkeypatch.setattr(router, "get_order_mode", lambda user: OrderMode.SEMI_AUTO)
    monkeypatch.setattr(router, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a: None)
    monkeypatch.setattr(router, "_ping_approval", lambda *a, **k: None)
    return app.test_client()


def queued(client, key=None, **change):
    response = send(client, "placeorder", {**ORDER, **change}, key)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["mode"] == "semi_auto"
    return response.get_json()["pending_order_id"]


def test_a_resend_while_the_order_waits_for_approval_is_that_order(semi_auto):
    """Trade D849, through the route: the key never reaches the queue itself."""
    key = new_key()
    first = queued(semi_auto, key)
    assert queued(semi_auto, key) == first
    assert queued(semi_auto, new_key()) != first
    assert queued(semi_auto) != first


def test_the_same_key_after_a_rejection_queues_a_new_order(semi_auto):
    key = new_key()
    first = queued(semi_auto, key)
    assert queued(semi_auto, key) == first
    assert action_center_db.reject_pending_order(first, "no", "user", "user")
    second = queued(semi_auto, key)
    assert second != first
    assert queued(semi_auto, key) == second


def test_the_same_key_after_an_approval_answers_the_approved_order(semi_auto):
    """It may be at the broker, so a resend must not queue a second one."""
    key = new_key()
    first = queued(semi_auto, key)
    assert action_center_db.approve_pending_order(first, "user", "user")
    assert queued(semi_auto, key) == first
