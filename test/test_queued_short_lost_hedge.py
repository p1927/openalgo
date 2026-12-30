"""Fork (Trade D854): Approve All leaves a queued short pending once its queued hedge is lost.

Approving the short by itself stays the owner's choice (D714(4)), with a warning.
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
import services.reduce_only_service as reduce_only

SHORT = "NIFTY30DEC2624000CE"
HEDGE = "NIFTY30DEC2624500CE"


@pytest.fixture(autouse=True)
def books(monkeypatch):
    """An empty queue, order book and position book that each test fills in."""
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
    state = {"positions": [], "orders": {}}
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: state["positions"])
    monkeypatch.setattr(orders_bp_module, "_order_book_by_id", lambda user: state["orders"])
    monkeypatch.setattr(orders_bp_module, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(orders_bp_module, "expire_if_due", lambda *a: None)
    monkeypatch.setattr(extensions.socketio, "emit", lambda *a, **k: None)
    try:
        import services.pending_order_hedge as hedge
    except ImportError:
        pass
    else:
        monkeypatch.setattr(hedge, "_venue", lambda data, user: ("k", "t", "b", True))
    yield state
    db.db_session.remove()
    db.db_session.configure(bind=original)


def _queue(symbol, action, **extra):
    order = {
        "apikey": "k",
        "strategy": "py",
        "symbol": symbol,
        "exchange": "NFO",
        "action": action,
        "quantity": "75",
        "product": "NRML",
        "pricetype": "MARKET",
        **extra,
    }
    ok, body, _ = router.queue_order("k", order, "placeorder")
    assert ok
    return body["pending_order_id"]


def _pair():
    return _queue(HEDGE, "BUY"), _queue(SHORT, "SELL")


def _view(monkeypatch, view, *args, method="POST", reply=None):
    sent = []

    def _send(order_id):
        sent.append(order_id)
        return reply or (True, {"status": "success", "orderid": str(order_id)}, 200)

    monkeypatch.setattr(execution, "execute_approved_order", _send)
    app = Flask(__name__)
    app.secret_key = "t"
    while hasattr(view, "__wrapped__"):  # the session check and the rate limit
        view = view.__wrapped__
    with app.test_request_context(method=method):
        from flask import session

        session["user"] = "alice"
        response = view(*args)
    response = response[0] if isinstance(response, tuple) else response
    return sent, json.loads(response.get_data())


def _approve_all(monkeypatch):
    return _view(monkeypatch, orders_bp_module.approve_all_pending_orders)


def _status(order_id):
    db.db_session.remove()
    return db.get_pending_order_by_id(order_id).status


def _approved(order_id, broker_status, broker_order_id="B1", **changes):
    assert db.approve_pending_order(order_id, "alice", "alice")
    db.update_broker_status(order_id, broker_order_id, broker_status)
    if changes:
        db.PendingOrder.query.filter_by(id=order_id).update(changes)
        db.db_session.commit()


def _held(monkeypatch, short):
    sent, body = _approve_all(monkeypatch)
    assert sent == []
    assert _status(short) == "pending"
    assert "uncovered short" in body["message"]
    return body["message"]


def test_a_rejected_hedge_holds_the_short(monkeypatch):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "no", "alice", "alice")

    assert "rejected or expired" in _held(monkeypatch, short)


def test_an_expired_hedge_holds_the_short(monkeypatch):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "Expired: old", "expiry", "alice")

    assert "rejected or expired" in _held(monkeypatch, short)


def test_an_unfilled_hedge_holds_the_short(monkeypatch, books):
    buy, short = _pair()
    _approved(buy, "open")
    books["orders"] = {"B1": {"symbol": HEDGE, "action": "BUY", "order_status": "open"}}

    assert f"order {buy}) is not shown filled" in _held(monkeypatch, short)


def test_an_unknown_hedge_holds_the_short(monkeypatch):
    buy, short = _pair()
    _approved(buy, "open")  # the order book answers nothing

    _held(monkeypatch, short)


def test_a_hedge_left_unfilled_on_an_earlier_day_holds_the_short(monkeypatch):
    buy, short = _pair()
    _approved(buy, "open", approved_at_ist="2000-01-01 10:00:00 IST")

    assert "earlier day" in _held(monkeypatch, short)


def test_an_unreadable_position_book_holds_the_short(monkeypatch):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "no", "alice", "alice")

    def _unread(*a):
        raise RuntimeError("unread")

    monkeypatch.setattr(reduce_only, "_positions", _unread)

    assert "positions could not be read" in _held(monkeypatch, short)


@pytest.mark.parametrize(
    "position",
    [{"symbol": SHORT, "quantity": 75}, {"symbol": HEDGE, "quantity": 75}],
    ids=["sale-of-a-long", "hedge-already-held"],
)
def test_a_sell_the_positions_cover_is_sent(monkeypatch, books, position):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "no", "alice", "alice")
    books["positions"] = [{"exchange": "NFO", "product": "NRML", **position}]

    assert _approve_all(monkeypatch)[0] == [short]


def test_a_short_queued_again_after_the_hedge_was_rejected_is_sent(monkeypatch):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "no", "alice", "alice")
    assert db.reject_pending_order(short, "no", "alice", "alice")

    again = _queue(SHORT, "SELL")

    assert _approve_all(monkeypatch)[0] == [again]


def test_a_rejected_buy_on_another_underlying_holds_nothing(monkeypatch):
    buy = _queue("BANKNIFTY30DEC2652000CE", "BUY")
    short = _queue(SHORT, "SELL")
    assert db.reject_pending_order(buy, "no", "alice", "alice")

    assert _approve_all(monkeypatch)[0] == [short]


def test_approving_the_short_by_itself_sends_it_with_a_warning(monkeypatch):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "no", "alice", "alice")

    sent, body = _view(monkeypatch, orders_bp_module.approve_pending_order_route, short)

    assert sent == [short]
    assert body["status"] == "warning"
    assert f"order {buy}) was rejected or expired" in body["message"]


def test_the_lost_hedge_cannot_be_deleted_while_its_short_waits(monkeypatch):
    buy, short = _pair()
    assert db.reject_pending_order(buy, "no", "alice", "alice")
    delete = orders_bp_module.delete_pending_order_route

    _, body = _view(monkeypatch, delete, buy, method="DELETE")

    assert body["status"] == "error" and "sell is still waiting" in body["message"]
    assert _status(buy) == "rejected"
    assert db.reject_pending_order(short, "no", "alice", "alice")
    assert _view(monkeypatch, delete, buy, method="DELETE")[1]["status"] == "success"


def test_approve_all_does_not_count_a_returned_order_as_approved(monkeypatch):
    _queue(HEDGE, "BUY")
    reply = (False, {"message": "Back in the pending list.", execution.RETURNED_TO_PENDING: True}, 403)

    _sent, body = _view(monkeypatch, orders_bp_module.approve_all_pending_orders, reply=reply)

    assert body["approved_count"] == 0 and body["executed_count"] == 0
    assert body["message"].startswith("No order was sent")
    assert "Back in the pending list" in body["message"]
