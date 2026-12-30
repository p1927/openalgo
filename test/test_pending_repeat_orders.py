"""Fork (Trade D848): a repeated order in the Semi-Auto queue."""

import json

import pytest
from flask import Flask
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import blueprints.orders as orders_bp_module
import database.action_center_db as db
import extensions
import services.order_router_service as router
import services.pending_order_execution_service as execution

ORDER = {
    "apikey": "k",
    "strategy": "py",
    "symbol": "SBIN",
    "exchange": "NSE",
    "action": "BUY",
    "quantity": "1",
    "product": "MIS",
    "pricetype": "MARKET",
}


@pytest.fixture(autouse=True)
def queue(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    db.Base.metadata.create_all(engine)
    db.db_session.remove()
    original = db.db_session.session_factory.kw["bind"]
    db.db_session.configure(bind=engine)
    monkeypatch.setattr(router, "verify_api_key", lambda key: "alice")
    monkeypatch.setattr(router, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a: None)
    monkeypatch.setattr(router, "_ping_approval", lambda *a, **k: None)
    yield
    db.db_session.remove()
    db.db_session.configure(bind=original)


def _queue(**extra):
    ok, body, status = router.queue_order("k", {**ORDER, **extra}, "placeorder")
    assert ok and status == 200 and body["mode"] == "semi_auto"
    return body["pending_order_id"]


def _count():
    return db.PendingOrder.query.filter_by(status="pending").count()


def test_a_resend_under_the_same_key_is_the_order_already_waiting():
    first = _queue(idempotency_key="a")
    assert _queue(idempotency_key="a") == first
    assert _count() == 1


@pytest.mark.parametrize(
    "second", [{}, {"idempotency_key": "b"}, {"idempotency_key": "a", "quantity": "2"}]
)
def test_an_order_not_named_as_a_resend_is_queued(second):
    first = _queue(idempotency_key="a")
    assert _queue(**second) != first
    assert _count() == 2


def test_the_same_key_after_a_decision_is_a_new_order():
    first = _queue(idempotency_key="a")
    assert db.reject_pending_order(first, "no", "alice", "alice")
    assert _queue(idempotency_key="a") != first


def _approve_all(monkeypatch):
    sent = []

    def _send(order_id):
        sent.append(order_id)
        return True, {"status": "success", "orderid": str(order_id)}, 200

    monkeypatch.setattr(execution, "execute_approved_order", _send)
    monkeypatch.setattr(orders_bp_module, "expire_if_due", lambda *a: None)
    monkeypatch.setattr(extensions.socketio, "emit", lambda *a, **k: None)
    app = Flask(__name__)
    app.secret_key = "t"
    view = orders_bp_module.approve_all_pending_orders
    while hasattr(view, "__wrapped__"):  # the session check and the rate limit
        view = view.__wrapped__
    with app.test_request_context(method="POST"):
        from flask import session

        session["user"] = "alice"
        response = view()
    response = response[0] if isinstance(response, tuple) else response
    return sent, json.loads(response.get_data())


def test_approve_all_sends_stacked_identical_orders_once_and_keeps_the_rest(monkeypatch):
    first, repeat, other = _queue(), _queue(), _queue(symbol="INFY")

    sent, body = _approve_all(monkeypatch)

    assert sent == [first, other]
    assert db.get_pending_order_by_id(repeat).status == "pending"
    assert f"identical to order {first}" in body["message"]
    # pressing it again must not send the repeat either
    assert _approve_all(monkeypatch)[0] == []


def test_an_identical_order_queued_after_the_first_was_decided_is_sent(monkeypatch):
    first = _queue()
    assert _approve_all(monkeypatch)[0] == [first]
    db.PendingOrder.query.filter_by(id=first).update({"approved_at": db.datetime(2000, 1, 1)})
    db.db_session.commit()

    later = _queue()

    assert _approve_all(monkeypatch)[0] == [later]
