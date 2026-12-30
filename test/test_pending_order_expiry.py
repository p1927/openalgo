"""A queued entry past its ``expires_at`` is withdrawn; anything that may close or protect stays."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

import database.action_center_db as db
import services.pending_order_expiry as expiry

USER = "expiry-user"
CE = "NIFTY30DEC2624000CE"
WING = "NIFTY30DEC2624500CE"


class _Book(list):
    """Positions, and the SELL orders still working at the broker."""

    def __init__(self):
        super().__init__()
        self.orders = []


@pytest.fixture
def book():
    """An empty queue and a position book the test fills in."""
    db.init_db()
    db.PendingOrder.query.filter_by(user_id=USER).delete()
    db.db_session.commit()
    positions = _Book()
    with (
        patch.object(expiry, "_positions_of", lambda data, user: list(positions)),
        patch.object(expiry, "_working_sells", lambda data, user: list(positions.orders)),
        patch.object(expiry, "emit_from_any_thread"),
    ):
        yield positions


def _leg(symbol, action, **extra):
    return {"symbol": symbol, "exchange": "NFO", "action": action, "quantity": 75, **extra}


def _queue(*legs, age=1, **data):
    """Queue a basket whose expiry passed ``age`` minutes ago (negative: still open)."""
    expires = (datetime.now(UTC) - timedelta(minutes=age)).isoformat()
    order = {"strategy": "s", "orders": list(legs), "expires_at": expires, **data}
    return db.create_pending_order(USER, "basketorder", order)


def _status(order_id):
    db.db_session.remove()
    return db.get_pending_order_by_id(order_id).status


def test_a_stale_entry_is_withdrawn_and_cannot_be_approved(book):
    pid = _queue(_leg(CE, "SELL"), _leg(WING, "BUY"))
    reason = expiry.expire_if_due(pid, USER)
    assert reason.startswith("Expired:") and "nothing was sent" in reason
    assert _status(pid) == "rejected"
    assert not db.approve_pending_order(pid, USER, USER)
    assert expiry.expire_if_due(pid, USER) == reason  # a later click is told the same


@pytest.mark.parametrize(
    ("age", "data"),
    [
        (-5, {}),
        (1, {"reduce_only": True}),
        (1, {"stop_loss_exit": True}),
        (1, {"require_reduce_only": True}),
        (1, {"expires_at": "garbage"}),
        (1, {"expires_at": None}),
    ],
)
def test_an_open_window_an_exit_or_no_stamp_keeps_it(book, age, data):
    pid = _queue(_leg(CE, "BUY"), age=age, **data)
    assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


@pytest.mark.parametrize(
    "leg",
    [
        _leg(CE, "BUY", reduce_only=True),
        _leg(CE, "SELL", pricetype="SL-M"),
        _leg(CE, "BUY", pricetype="SL"),
        {"symbol": "SBIN", "exchange": "NSE", "action": "SELL", "product": "CNC", "quantity": 1},
    ],
)
def test_a_closing_or_stop_leg_keeps_the_whole_basket(book, leg):
    pid = _queue(_leg(WING, "SELL"), leg)
    assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


@pytest.mark.parametrize(
    ("held", "leg"),
    [((CE, -75), _leg(CE, "BUY")), ((CE, 75), _leg(CE, "SELL")), ((CE, -75), _leg(WING, "BUY"))],
)
def test_a_buy_back_a_sale_of_a_long_or_a_hedge_of_a_held_short_stays(book, held, leg):
    book.append((held[0], "NFO", held[1]))
    pid = _queue(leg)
    assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


def test_a_mixed_roll_stays_whole(book):
    book.append((CE, "NFO", -75))
    pid = _queue(_leg(CE, "BUY"), _leg(WING, "SELL"))
    assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


def test_an_unread_position_book_keeps_it(book):
    pid = _queue(_leg(CE, "SELL"))
    with patch.object(expiry, "_positions_of", side_effect=RuntimeError("unread")):
        assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


def test_a_hedge_stays_while_a_queued_short_needs_it(book):
    hedge = _queue(_leg(WING, "BUY"))
    short = _queue(_leg(CE, "SELL"), age=-5)
    assert expiry.expire_if_due(hedge, USER) is None
    assert _status(hedge) == "pending"
    db.reject_pending_order(short, "no", USER, USER)
    assert expiry.expire_if_due(hedge, USER)


@pytest.mark.parametrize("first", [0, 1])
def test_a_stale_hedge_and_its_stale_short_both_go_in_either_order(book, first):
    ids = [_queue(_leg(WING, "BUY")), _queue(_leg(CE, "SELL"))]
    assert expiry.expire_if_due(ids[first], USER)
    assert expiry.expire_if_due(ids[1 - first], USER)


def test_asking_the_status_withdraws_it(book):
    import services.pending_order_status_service as status

    pid = _queue(_leg(CE, "BUY"))
    with patch.object(status, "verify_api_key", return_value=USER):
        ok, reply, _ = status.get_pending_order_status("key", pid)
    assert ok
    assert reply["data"]["order_status"] == "rejected"
    assert reply["data"]["rejected_reason"].startswith("Expired:")


def test_the_approve_routes_send_nothing(book):
    from flask import Flask

    from blueprints import orders
    from limiter import limiter

    app = Flask(__name__)
    app.secret_key = "test"
    pid = _queue(_leg(CE, "BUY"))
    other = _queue(_leg(CE, "BUY"))
    send = "services.pending_order_execution_service.execute_approved_order"
    with (
        patch.object(limiter, "enabled", False),
        patch(send) as execute,
        patch("extensions.socketio"),
    ):
        for view, args, order_id in (
            (orders.approve_pending_order_route, (pid,), pid),
            (orders.approve_all_pending_orders, (), other),
        ):
            with app.test_request_context(method="POST"):
                from flask import session

                session["user"] = USER
                reply = app.make_response(view.__wrapped__.__wrapped__(*args))
            assert "Expired:" in json.dumps(reply.get_json())
            assert _status(order_id) in ("rejected",)
    execute.assert_not_called()


def test_a_hedge_never_expires_while_its_stale_sell_is_still_pending(book):
    """The sell is withdrawn first: judged later (positions unread) it would be kept, approved and naked."""
    hedge = _queue(_leg(WING, "BUY"))
    short = _queue(_leg(CE, "SELL"))
    assert expiry.expire_if_due(hedge, USER)
    assert _status(short) == "rejected"


def test_a_hedge_stays_when_its_stale_sell_cannot_be_withdrawn(book):
    hedge = _queue(_leg(WING, "BUY"))
    short = _queue(_leg(CE, "SELL"))
    real = expiry.reject_pending_order
    with patch.object(
        expiry, "reject_pending_order", lambda oid, *a: oid != short and real(oid, *a)
    ):
        assert expiry.expire_if_due(hedge, USER) is None
    assert _status(hedge) == _status(short) == "pending"


@pytest.mark.parametrize("working", ["open", "trigger pending"])
def test_a_hedge_stays_while_a_sent_sell_still_works_at_the_broker(book, working):
    book.orders.append({"symbol": CE, "action": "SELL", "order_status": working})
    pid = _queue(_leg(WING, "BUY"))
    assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


def test_a_hedge_stays_while_an_approved_sell_is_not_sent_yet(book):
    hedge = _queue(_leg(WING, "BUY"))
    short = _queue(_leg(CE, "SELL"), age=-5)
    assert db.approve_pending_order(short, USER, USER)
    assert expiry.expire_if_due(hedge, USER) is None


def test_a_hedge_stays_when_the_queue_cannot_be_read(book):
    hedge = _queue(_leg(WING, "BUY"))
    with patch.object(expiry, "_queued_sellers", side_effect=RuntimeError("db")):
        assert expiry.expire_if_due(hedge, USER) is None
    assert _status(hedge) == "pending"


def test_a_long_offset_by_a_short_in_another_product_still_keeps_its_sale(book):
    book.extend([(CE, "NFO", 75), (CE, "NFO", -75)])
    pid = _queue(_leg(CE, "SELL", product="NRML"))
    assert expiry.expire_if_due(pid, USER) is None
    assert _status(pid) == "pending"


@pytest.mark.parametrize(
    ("status", "positions", "shown"),
    [
        ("open", [], True),
        ("complete", [], True),  # filled, the position book has not caught up
        ("rejected", [], False),
    ],
)
def test_a_filled_sell_counts_until_the_position_book_shows_it(status, positions, shown):
    row = {"symbol": CE, "exchange": "NFO", "action": "SELL", "order_status": status}
    with (
        patch.object(expiry, "_positions_of", return_value=positions),
        patch.object(expiry, "_venue", return_value=("k", "t", "b", True)),
        patch("services.reduce_only_service._orders", return_value=[row]),
    ):
        assert expiry._working_sells({}, USER) == ([row] if shown else [])


def _row(action, status="complete", qty=75, **extra):
    return {
        "symbol": CE,
        "exchange": "NFO",
        "action": action,
        "order_status": status,
        "quantity": qty,
        **extra,
    }


@pytest.mark.parametrize(
    ("orders", "counted"),
    [
        ([_row("SELL")], True),  # a new short: the flat row is from before the fill
        ([_row("BUY"), _row("SELL")], False),  # a long bought and sold again
        ([_row("BUY"), _row("SELL"), _row("SELL")], True),  # and then shorted
        ([_row("SELL", "cancelled", filled_quantity=25)], True),  # filled in part, then cancelled
        ([_row("SELL", "cancelled", filled_quantity=0)], False),
    ],
)
def test_a_new_short_on_a_flat_row_counts(orders, counted):
    with (
        patch.object(expiry, "_positions_of", return_value=[(CE, "NFO", 0.0)]),
        patch.object(expiry, "_venue", return_value=("k", "t", "b", True)),
        patch("services.reduce_only_service._orders", return_value=orders),
    ):
        assert bool(expiry._working_sells({}, USER)) is counted


def test_a_sell_reaching_the_broker_mid_check_keeps_its_hedge(book):
    hedge = _queue(_leg(WING, "BUY"))
    short = _queue(_leg(CE, "SELL"), age=-5)
    assert db.approve_pending_order(short, USER, USER)  # sending: no broker status yet

    def order_book(data, user):
        # read just before the broker has it; the send is recorded right after
        db.update_broker_status(short, "1", "open")
        return []

    with patch.object(expiry, "_working_sells", order_book):
        assert expiry.expire_if_due(hedge, USER) is None
    assert _status(hedge) == "pending"


def test_a_sell_filling_mid_check_keeps_its_hedge(book):
    hedge = _queue(_leg(WING, "BUY"))

    def order_book(data, user):
        # the sell filled before this read, so it no longer works; only positions read now show it
        book.append((CE, "NFO", -75))
        return []

    with patch.object(expiry, "_working_sells", order_book):
        assert expiry.expire_if_due(hedge, USER) is None
    assert _status(hedge) == "pending"


def _approved(*legs, **data):
    pid = _queue(*legs, age=-5, **data)
    assert db.approve_pending_order(pid, USER, USER)
    return pid


def _execute(order_id):
    """Send an approved row; returns (reply, whether anything went to the broker)."""
    from services import pending_order_execution_service as execution

    with (
        patch.object(execution, "get_api_key_for_tradingview", return_value="k"),
        patch.object(execution, "get_auth_token", return_value=None),
        patch("services.place_order_service.place_order") as place,
        patch("services.basket_order_service.place_basket_order") as basket,
    ):
        basket.return_value = place.return_value = (False, {"message": "not under test"}, 500)
        reply = execution.execute_approved_order(order_id)
    return reply, bool(place.called or basket.called)


def test_an_entry_approved_while_the_stop_withdraw_is_on_its_way_is_not_sent(book):
    pid = _approved(_leg(CE, "SELL"), _leg(WING, "BUY"))  # the click beat Trade's withdraw
    with patch.object(expiry, "_agent_refusal", return_value="the agent is stopped") as asked:
        (ok, reply, code), _sent = _execute(pid)
    assert asked.called and not ok and code == 409
    assert reply["message"] == "Not sent: the agent is stopped"
    assert not _sent
    db.db_session.remove()
    assert db.get_pending_order_by_id(pid).broker_status == "blocked"


@pytest.mark.parametrize(
    ("held", "legs", "data"),
    [
        (None, [_leg(CE, "BUY")], {"reduce_only": True}),
        (None, [_leg(CE, "SELL", pricetype="SL-M")], {}),
        (None, [_leg(CE, "BUY")], {"expires_at": None}),  # an exit carries no stamp
        ((CE, -75), [_leg(CE, "BUY"), _leg(WING, "SELL")], {}),  # a roll buys the short back
        ((CE, -75), [_leg(WING, "BUY")], {}),  # a hedge for a held short
    ],
)
def test_a_stopped_agent_never_blocks_a_close_or_a_hedge(book, held, legs, data):
    if held:
        book.append((held[0], "NFO", held[1]))
    pid = _approved(*legs, **data)
    with patch.object(expiry, "_agent_refusal", return_value="the agent is stopped"):
        data = json.loads(db.get_pending_order_by_id(pid).order_data)
        assert expiry.refuse_if_barred(pid, data, USER) is None


@pytest.mark.parametrize("failing", ["_agent_refusal", "_positions_of"])
@pytest.mark.parametrize(
    ("held", "legs", "sent"),
    [
        (None, [_leg(CE, "SELL"), _leg(WING, "BUY")], False),
        (None, [_leg(CE, "BUY")], False),
        ((CE, -75), [_leg(CE, "BUY")], True),  # buys the held short back
        ((CE, 75), [_leg(CE, "SELL")], True),  # sells the held long
    ],
)
def test_an_unreadable_state_sends_only_a_proven_close(book, failing, held, legs, sent):
    """Trade's reading or the position book raising must not send an order that may add risk."""
    if held:
        book.append((held[0], "NFO", held[1]))
    pid = _approved(*legs)
    data = json.loads(db.get_pending_order_by_id(pid).order_data)
    broken = RuntimeError("unreadable")
    with patch.object(expiry, "_agent_refusal", return_value="the agent is stopped"):
        with patch.object(expiry, failing, side_effect=broken):
            reason = expiry.refuse_if_barred(pid, data, USER)
    sent = sent and failing != "_positions_of"  # without the position book nothing is proven a close
    assert (reason is None) is sent, reason
