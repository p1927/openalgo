"""`/api/v1/pendingorderstatus`: the asking key's own queued order (and withdrawing it)."""

from unittest.mock import patch

import pytest
from flask import Flask
from flask_restx import Api

import database.action_center_db as db
import services.pending_order_status_service as service
from limiter import limiter
from restx_api.pending_order_status import api as namespace
from restx_api.pending_order_status import withdraw_api

ORDERS = [{"symbol": "NIFTY30DEC2624000CE", "exchange": "NFO", "action": "BUY", "quantity": 75}]
USERS = {"key-a": "alice", "key-b": "bob"}


@pytest.fixture(scope="module")
def client():
    db.init_db()
    app = Flask(__name__)
    app.config["RATELIMIT_ENABLED"] = False
    api = Api(app, doc=False)
    api.add_namespace(namespace, path="/api/v1/pendingorderstatus")
    api.add_namespace(withdraw_api, path="/api/v1/withdrawpendingorder")
    # The limiter is process-global: any earlier test that attached it to an app leaves it on, and this
    # file asks more than 10 times a second.
    with (
        patch.object(service, "verify_api_key", USERS.get),
        patch.object(service, "socketio"),
        patch.object(limiter, "enabled", False),
    ):
        yield app.test_client()


def _queue(user="alice"):
    return db.create_pending_order(user, "basketorder", {"strategy": "s", "orders": ORDERS})


def _ask(client, pending_order_id, key="key-a"):
    reply = client.post(
        "/api/v1/pendingorderstatus", json={"apikey": key, "pending_order_id": pending_order_id}
    )
    return reply.status_code, reply.get_json()


def test_waiting_then_approved_then_executed(client):
    pid = _queue()
    status, body = _ask(client, pid)
    assert status == 200
    assert body["data"]["order_status"] == "pending" and body["data"]["broker_order_ids"] == []
    assert body["data"]["orders"] == ORDERS and body["data"]["strategy"] == "s"

    assert db.approve_pending_order(pid, "alice", "alice")
    assert _ask(client, pid)[1]["data"]["broker_status"] is None  # still being sent

    db.update_broker_status(pid, "101,102", "open")
    data = _ask(client, pid)[1]["data"]
    assert (data["order_status"], data["broker_status"], data["broker_order_ids"]) == (
        "approved",
        "open",
        ["101", "102"],
    )


def test_rejected(client):
    pid = _queue()
    assert db.reject_pending_order(pid, "too big", "alice", "alice")
    data = _ask(client, pid)[1]["data"]
    assert (data["order_status"], data["rejected_reason"]) == ("rejected", "too big")


def test_an_incomplete_id_summary_says_so(client):
    pid = _queue()
    db.update_broker_status(pid, "101 (+30 more)", "open")
    data = _ask(client, pid)[1]["data"]
    assert data["broker_order_ids_truncated"] is True and data["broker_order_ids"] == []


def test_another_users_order_is_not_found(client):
    pid = _queue("alice")
    status, body = _ask(client, pid, key="key-b")
    assert status == 404 and "data" not in body
    assert _ask(client, 10**9)[0] == 404


def test_bad_key_and_bad_id(client):
    pid = _queue()
    assert _ask(client, pid, key="nope")[0] == 403
    assert _ask(client, 0)[0] == 400
    assert _ask(client, "x")[0] == 400


def test_a_database_error_is_not_reported_as_no_such_order(client):
    with patch.object(service, "get_user_pending_order", side_effect=RuntimeError("db down")):
        status, body = _ask(client, 1)
    assert status == 500 and "db down" not in body["message"]


def test_it_cannot_change_the_order(client):
    pid = _queue()
    for extra in ({"status": "approved"}, {"action": "approve"}):
        client.post(
            "/api/v1/pendingorderstatus", json={"apikey": "key-a", "pending_order_id": pid, **extra}
        )
    for method in (client.put, client.delete, client.patch):
        assert method(
            "/api/v1/pendingorderstatus", json={"apikey": "key-a", "pending_order_id": pid}
        ).status_code in (404, 405)
    db.db_session.remove()
    assert db.get_user_pending_order(pid, "alice").status == "pending"


def _withdraw(client, pid, key="key-a", strategy="s"):
    return client.post(
        "/api/v1/withdrawpendingorder",
        json={"apikey": key, "pending_order_id": pid, "strategy": strategy, "reason": "closed"},
    ).status_code


def test_withdraw_rejects_only_the_keys_own_pending_order_of_that_strategy(client):
    pid = _queue()
    assert _withdraw(client, pid, key="nope") == 403
    assert _withdraw(client, pid, key="key-b") == 404
    assert _withdraw(client, pid, strategy="other") == 404
    assert _ask(client, pid)[1]["data"]["order_status"] == "pending"
    assert _withdraw(client, pid) == 200
    data = _ask(client, pid)[1]["data"]
    assert (data["order_status"], data["rejected_reason"]) == ("rejected", "closed")
    assert not db.approve_pending_order(pid, "alice", "alice")


def test_an_approved_order_cannot_be_withdrawn(client):
    pid = _queue()
    assert db.approve_pending_order(pid, "alice", "alice")
    assert _withdraw(client, pid) == 409
