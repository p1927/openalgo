"""Fork (Trade D849): a repeated order in the Semi-Auto queue.

A resend under one idempotency key is covered in ``test_order_idempotency.py``.
"""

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


def _approvable(monkeypatch):
    """``execute_approved_order`` for real, the broker's order entry faked; returns what reached it."""
    import database.auth_db as auth_db
    import services.place_order_service as place

    sent = []
    monkeypatch.setattr(execution, "get_api_key_for_tradingview", lambda user: "k")
    monkeypatch.setattr(execution, "get_auth_token", lambda user: "token")
    monkeypatch.setattr(execution, "get_analyze_mode", lambda: True)

    class _Query:
        def filter_by(self, **_):
            return self

        def first(self):
            return type("Auth", (), {"broker": "zerodha"})()

    monkeypatch.setattr(auth_db, "Auth", type("Stub", (), {"query": _Query()}))

    def send(order_data, **_):
        sent.append(order_data["quantity"])
        return True, {"status": "success", "orderid": "77"}, 200

    monkeypatch.setattr(place, "place_order", send)

    def approve(order_id):
        assert db.approve_pending_order(order_id, "alice", "alice")
        return execution.execute_approved_order(order_id)

    return approve, sent


@pytest.mark.parametrize("second_first", [False, True], ids=["oldest-first", "newest-first"])
def test_an_agents_repeat_cannot_be_approved_once_its_twin_was_sent(monkeypatch, second_first):
    """A kill while an agent's close was being queued, then the same close queued again (Trade D860): the close
    is not reduce-only when another agent holds the other side, so only this stops the second send."""
    approve, sent = _approvable(monkeypatch)
    first, repeat = _queue(strategy="aa_1", action="SELL"), _queue(strategy="aa_1", action="SELL")
    one, other = (repeat, first) if second_first else (first, repeat)

    assert approve(one)[0]
    ok, body, status = approve(other)

    assert (ok, status) == (False, 409) and f"order {one}" in body["message"], body
    assert sent == ["1"]
    assert db.get_pending_order_by_id(other).broker_status == "blocked"


def test_a_persons_own_repeat_is_still_approvable_by_itself(monkeypatch):
    approve, sent = _approvable(monkeypatch)
    first, repeat = _queue(), _queue()
    assert approve(first)[0] and approve(repeat)[0]
    assert sent == ["1", "1"]


def test_an_agents_repeated_basket_close_is_refused_too(monkeypatch):
    """What Trade's bridge sends is a basket."""
    import services.basket_order_service as basket

    approve, _ = _approvable(monkeypatch)
    sent = []
    monkeypatch.setattr(
        basket, "place_basket_order",
        lambda basket_data, **_: sent.append(1) or (True, {"status": "success", "results": [{"symbol": "SBIN", "status": "success", "orderid": "9"}]}, 200),
    )
    data = {"apikey": "k", "strategy": "aa_1", "orders": [{k: ORDER[k] for k in ("symbol", "exchange", "product")}
                                                          | {"action": "SELL", "quantity": "1", "pricetype": "MARKET"}]}
    first, repeat = (router.queue_order("k", dict(data), "basketorder")[1]["pending_order_id"] for _ in range(2))

    ok, body, _ = approve(first)
    assert ok, body
    assert approve(repeat)[2] == 409 and sent == [1]


def test_orders_that_may_still_be_sent_are_the_waiting_and_the_just_approved():
    """What an exit sender asks before it sends the same quantity again."""
    waiting, sending, sent = _queue(), _queue(symbol="INFY"), _queue(symbol="TCS")
    db.approve_pending_order(sending, "alice", "alice")
    db.approve_pending_order(sent, "alice", "alice")
    db.update_broker_status(sent, "1", "open")

    assert waiting
    assert sorted(o["symbol"] for o in db.get_unsent_orders("alice")) == ["INFY", "SBIN"]
    assert db.get_unsent_orders("bob") == []
