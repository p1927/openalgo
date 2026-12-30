"""Semi-auto: only a proven reduce-only stop-loss exit is sent without approval.

Everything else is queued or refused. No broker and no real order: the venue reads and the send
are fakes.
"""

import importlib
import json
import threading
import time
from types import SimpleNamespace

import pytest

from database.order_mode import OrderMode

import database.auth_db as auth_db
import database.settings_db as settings_db
import services.basket_order_service as basket
import services.order_router_service as router
import services.pending_order_execution_service as execution
import services.positionbook_service as positionbook_service
import services.reduce_only_service as reduce_only
import services.sandbox_service as sandbox_service
from restx_api.schemas import BasketOrderSchema, OrderSchema

CE, PE = "NIFTY30DEC2624000CE", "NIFTY30DEC2624000PE"


def _position(symbol=CE, quantity=75, product="NRML", exchange="NFO"):
    return {"symbol": symbol, "exchange": exchange, "product": product, "quantity": quantity}


def _exit(symbol=CE, quantity=75, action="SELL", **extra):
    return {
        "symbol": symbol,
        "exchange": "NFO",
        "product": "NRML",
        "action": action,
        "quantity": quantity,
        "pricetype": "MARKET",
        **extra,
    }


def _open_order(quantity=75, action="SELL", status="open", orderid="9", **extra):
    return {
        "orderid": orderid,
        "symbol": CE,
        "exchange": "NFO",
        "product": "NRML",
        "action": action,
        "quantity": quantity,
        "order_status": status,
        **extra,
    }


@pytest.fixture
def venue(monkeypatch):
    """A semi-auto user whose orders go to a fake sandbox."""
    reduce_only.reset_recent()
    state = SimpleNamespace(
        positions=[_position()],
        orders=[],
        sent=[],
        queued=[],
        analyze=True,
        positions_ok=True,
        orders_ok=True,
        mode="semi_auto",
    )

    monkeypatch.setattr(router, "verify_api_key", lambda key: "u1")
    monkeypatch.setattr(auth_db, "verify_api_key", lambda key: "u1")
    monkeypatch.setattr(router, "get_order_mode", lambda user: OrderMode.from_stored(state.mode))
    monkeypatch.setattr(
        router,
        "create_pending_order",
        lambda user, api_type, data: state.queued.append(data) or len(state.queued),
    )
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a, **k: None)
    monkeypatch.setattr(router, "get_analyze_mode", lambda: state.analyze)
    # The stored switch too: mode_change_refusal (require_live) reads it through settings_db, and an analyze pin
    # still wins over it, as in the app.
    monkeypatch.setattr(settings_db, "_settings_cache", SimpleNamespace(get=lambda *a: state.analyze))
    monkeypatch.setattr(basket, "get_auth_token_broker", lambda key: ("token", "zerodha"))
    # settings_db too: require_live reads the switch there, not through an imported name
    for module in (settings_db, reduce_only, router, execution):
        monkeypatch.setattr(module, "get_analyze_mode", lambda: state.analyze)

    def process(data, token, broker, original):
        state.sent.append(data["orders"])
        return (
            True,
            {
                "status": "success",
                "results": [
                    {
                        "symbol": o["symbol"],
                        "quantity": o["quantity"],
                        "status": "success",
                        "orderid": f"o{len(state.sent)}{i}",
                    }
                    for i, o in enumerate(data["orders"])
                ],
            },
            200,
        )

    monkeypatch.setattr(basket, "process_basket_order_with_auth", process)
    monkeypatch.setattr(
        sandbox_service,
        "sandbox_get_positions",
        lambda key, data: (state.positions_ok, {"data": state.positions}, 200),
    )
    monkeypatch.setattr(
        sandbox_service,
        "sandbox_get_orderbook",
        lambda key, data: (state.orders_ok, {"data": {"orders": state.orders}}, 200),
    )
    yield state
    reduce_only.reset_recent()


def _send(*orders, **flags):
    return basket.place_basket_order(
        {"strategy": "s", "orders": list(orders), **flags}, api_key="k"
    )


def test_without_the_flag_semi_auto_queues_as_before(venue):
    ok, response, status = _send(_exit())
    assert (ok, status, response["mode"]) == (True, 200, "semi_auto")
    assert venue.sent == [] and len(venue.queued) == 1


@pytest.mark.parametrize("flag", [False, "true", 1])
def test_only_a_real_true_asks_to_skip_approval(venue, flag):
    assert _send(_exit(), stop_loss_exit=flag)[1]["mode"] == "semi_auto"
    assert venue.sent == []


def test_reduce_only_flag_alone_does_not_skip_approval(venue):
    assert _send(_exit(), reduce_only=True)[1]["mode"] == "semi_auto"
    assert venue.sent == [] and venue.queued[0]["reduce_only"] is True


def test_a_proven_stop_loss_exit_is_sent_without_approval(venue):
    ok, response, status = _send(_exit(), stop_loss_exit=True)
    assert (ok, status) == (True, 200), response
    assert len(venue.sent) == 1 and venue.queued == []


def test_a_short_is_closed_by_a_buy(venue):
    venue.positions = [_position(quantity=-75)]
    assert _send(_exit(action="BUY"), stop_loss_exit=True)[0]
    assert len(venue.sent) == 1


def _refused(venue, result):
    ok, response, status = result
    assert (ok, status, response["error_code"]) == (False, 409, "stop_loss_not_verified"), response
    assert venue.sent == [] and venue.queued == []
    return response["message"]


@pytest.mark.parametrize(
    "positions, order",
    [
        ([], _exit()),  # nothing held: would open a position
        ([_position(quantity=0)], _exit()),
        ([_position(quantity=75)], _exit(action="BUY")),  # would grow a long
        ([_position(quantity=-75)], _exit(action="SELL")),  # would grow a short
        ([_position(quantity=75)], _exit(quantity=150)),  # would flip
        ([_position(symbol=PE)], _exit()),  # another contract
        ([_position(product="MIS")], _exit()),  # another product
        ([_position(exchange="BFO")], _exit()),  # another exchange
        ([_position()], _exit(pricetype="LIMIT")),  # would rest and fill later
        ([_position()], _exit(pricetype="SL-M")),
        ([_position()], _exit(quantity=0)),
        ([_position()], _exit(quantity=7.5)),
        ([_position(quantity="many")], _exit()),  # unreadable quantity
        ([_position(quantity=None)], _exit()),
    ],
)
def test_refused_unless_it_strictly_reduces(venue, positions, order):
    venue.positions = positions
    _refused(venue, _send(order, stop_loss_exit=True))


def test_one_bad_leg_refuses_the_whole_basket(venue):
    _refused(venue, _send(_exit(), _exit(symbol=PE), stop_loss_exit=True))


def test_two_legs_on_one_contract_add_up(venue):
    _refused(venue, _send(_exit(quantity=50), _exit(quantity=50), stop_loss_exit=True))


@pytest.mark.parametrize("status", ["open", "trigger pending", "validation pending", "", "weird"])
def test_an_exit_already_in_flight_counts(venue, status):
    venue.orders = [_open_order(status=status)]
    assert "already exiting" in _refused(venue, _send(_exit(), stop_loss_exit=True))


def test_a_partly_filled_exit_counts_only_what_is_left(venue):
    venue.positions = [_position(quantity=100)]
    venue.orders = [_open_order(quantity=75, filled_quantity=50)]
    assert _send(_exit(quantity=75), stop_loss_exit=True)[0]
    assert len(venue.sent) == 1


@pytest.mark.parametrize(
    "order",
    [_open_order(status="complete"), _open_order(status="rejected"), _open_order(action="BUY")],
)
def test_finished_or_opposite_orders_are_not_in_flight(venue, order):
    venue.orders = [order]
    assert _send(_exit(), stop_loss_exit=True)[0]


@pytest.mark.parametrize("what", ["positions_ok", "orders_ok"])
def test_an_unreadable_book_never_sends(venue, what):
    setattr(venue, what, False)
    assert "could not be read" in _refused(venue, _send(_exit(), stop_loss_exit=True))


def test_a_database_error_while_checking_never_sends(venue, monkeypatch):
    def boom(*_):
        raise RuntimeError("db down")

    monkeypatch.setattr(sandbox_service, "sandbox_get_positions", boom)
    _refused(venue, _send(_exit(), stop_loss_exit=True))


def test_an_unreadable_order_mode_never_sends(venue):
    venue.mode = None
    ok, response, status = _send(_exit(), stop_loss_exit=True)
    assert (ok, status) == (False, 409) and "nothing was sent" in response["message"]
    assert venue.sent == [] and venue.queued == []


def test_live_mode_reads_the_brokers_book(venue, monkeypatch):
    venue.analyze = False
    seen = []

    def positions(token, broker, original):
        seen.append((token, broker, original))
        return True, {"data": []}, 200

    import services.orderbook_service as orderbook_service

    monkeypatch.setattr(positionbook_service, "get_positionbook_with_auth", positions)
    monkeypatch.setattr(
        orderbook_service,
        "get_orderbook_with_auth",
        lambda *a: (True, {"data": {"orders": []}}, 200),
    )
    _refused(venue, _send(_exit(), stop_loss_exit=True))  # flat at the broker, long in the sandbox
    assert seen == [("token", "zerodha", None)]


def test_an_exit_measured_on_the_sandbox_refuses_the_live_pipe(venue, monkeypatch):
    sent = []
    monkeypatch.setattr(
        basket,
        "process_basket_order_with_auth",
        lambda data, *_: (sent.append(data) or True, {"status": "success"}, 200),
    )
    assert _send(_exit(), stop_loss_exit=True)[0]
    assert sent[0]["require_analyze"] is True
    reduce_only.reset_recent()
    venue.analyze = False
    import services.orderbook_service as orderbook_service

    monkeypatch.setattr(
        positionbook_service,
        "get_positionbook_with_auth",
        lambda *a: (True, {"data": [_position()]}, 200),
    )
    monkeypatch.setattr(
        orderbook_service,
        "get_orderbook_with_auth",
        lambda *a: (True, {"data": {"orders": []}}, 200),
    )
    assert _send(_exit(), stop_loss_exit=True)[0]
    assert "require_analyze" not in sent[1]


def test_a_second_exit_before_the_book_moves_is_refused(venue):
    assert _send(_exit(), stop_loss_exit=True)[0]
    ok, response, status = _send(_exit(), stop_loss_exit=True)  # the fake book still shows 75
    assert (ok, status) == (False, 409), response
    assert len(venue.sent) == 1


def test_a_sent_exit_the_book_shows_rejected_does_not_block_the_retry(venue):
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.orders = [_open_order(status="rejected", orderid="o10")]
    assert _send(_exit(), stop_loss_exit=True)[0]


def test_an_exit_whose_send_raised_still_counts(venue, monkeypatch):
    def boom(*_):
        raise RuntimeError("lost reply")

    monkeypatch.setattr(basket, "process_basket_order_with_auth", boom)
    with pytest.raises(RuntimeError):
        _send(_exit(), stop_loss_exit=True)
    assert reduce_only.refusal([_exit()], "u1", "k", "token", "zerodha", True) is not None


def test_concurrent_exits_send_once(venue, monkeypatch):
    inner = basket.process_basket_order_with_auth

    def slow(*args):
        time.sleep(0.2)
        return inner(*args)

    monkeypatch.setattr(basket, "process_basket_order_with_auth", slow)
    threads = [
        threading.Thread(target=_send, args=(_exit(),), kwargs={"stop_loss_exit": True})
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(venue.sent) == 1


def test_auto_mode_is_unchanged(venue):
    venue.mode, venue.positions = "auto", []
    assert _send(_exit(), stop_loss_exit=True)[0]
    assert len(venue.sent) == 1


def test_flags_are_absent_unless_sent_and_only_the_stop_flag_is_basket_only():
    body = {"apikey": "k", "strategy": "s", "orders": [_exit()]}
    assert not {"stop_loss_exit", "reduce_only"} & set(BasketOrderSchema().load(body))
    for flag in ("stop_loss_exit", "reduce_only"):
        assert flag in BasketOrderSchema().load({**body, flag: True})
    single = {"apikey": "k", "strategy": "s", **_exit()}
    assert "reduce_only" not in OrderSchema().load(single)
    assert OrderSchema().validate({**single, "stop_loss_exit": True})
    assert BasketOrderSchema().validate({**body, "orders": [_exit(stop_loss_exit=True)]})


# --- a queued exit approved later ---------------------------------------------------------------


def _approve(monkeypatch, data, reply=None, api_type="basketorder"):
    pending = SimpleNamespace(
        status="approved", order_data=json.dumps(data), api_type=api_type, user_id="u1"
    )
    updates, placed = [], []
    monkeypatch.setattr(execution, "get_pending_order_by_id", lambda _id: pending)
    monkeypatch.setattr(execution, "claim_pending_order_for_execution", lambda _id: True)
    monkeypatch.setattr(execution, "get_api_key_for_tradingview", lambda _u: "k")
    monkeypatch.setattr(execution, "get_auth_token", lambda _u: "token")
    monkeypatch.setattr(execution, "update_broker_status", lambda *args, **kwargs: updates.append(args))

    class AuthQuery:
        def filter_by(self, **_):
            return self

        def first(self):
            return SimpleNamespace(broker="zerodha")

    monkeypatch.setattr(auth_db, "Auth", SimpleNamespace(query=AuthQuery()))

    def place(**kwargs):
        placed.append(kwargs)
        return reply or (
            True,
            {
                "status": "success",
                "results": [
                    {"symbol": CE, "quantity": 75, "status": "success", "orderid": "77"}
                ],
            },
            200,
        )

    monkeypatch.setattr(basket, "place_basket_order", place)
    monkeypatch.setattr("services.place_order_service.place_order", place)
    return execution.execute_approved_order(5), updates, placed


def test_two_queued_single_closes_cannot_reverse_the_position(venue, monkeypatch):
    """The chart's close queued twice (a reload forgets the first): the second is not sent."""
    close = OrderSchema().load(
        {**_exit(), "apikey": "k", "strategy": "chart", "reduce_only": True}
    )
    reply = (True, {"status": "success", "orderid": "77"}, 200)
    (ok, _, _), _, placed = _approve(monkeypatch, close, reply, "placeorder")
    assert ok and len(placed) == 1 and placed[0]["order_data"]["require_analyze"] is True
    (ok, _, status), updates, placed = _approve(monkeypatch, close, reply, "placeorder")
    assert (ok, status) == (False, 409)
    assert placed == [] and updates == [(5, None, "blocked")]


def test_a_close_refused_while_a_stop_rests_says_which_order_to_cancel(venue, monkeypatch):
    stop = _open_order(status="trigger pending", pricetype="SL-M", trigger_price=90, price=0)
    venue.orders = [stop]
    close = {**_exit(), "strategy": "chart", "reduce_only": True}
    (ok, response, status), _, placed = _approve(monkeypatch, close, api_type="placeorder")
    assert (ok, status, placed) == (False, 409, [])
    assert "order 9 (SELL 75 SL-M, trigger 90)" in response["message"]
    assert "Nothing was cancelled or sent" in response["message"]
    assert "the position has no stop or target" in response["message"]
    # A stop that filled must not be closed over, and a part close leaves the rest bare.
    assert "filled or part filled, check the position" in response["message"]
    assert "stays without one until you place it again" in response["message"]
    # A MARKET close already on its way is not something to cancel, and neither is a stop
    # whose cancelling would still not make the close fit.
    for orders, held in (([{**stop, "pricetype": "MARKET"}], 75), ([stop], 50)):
        venue.orders, venue.positions = orders, [_position(quantity=held)]
        message = _approve(monkeypatch, close, api_type="placeorder")[0][1]["message"]
        assert "already exiting" in message and "cancel" not in message


def test_a_queued_single_order_without_the_flag_is_not_checked(venue, monkeypatch):
    venue.positions = []
    reply = (True, {"status": "success", "orderid": "77"}, 200)
    (ok, _, _), _, placed = _approve(monkeypatch, _exit(), reply, "placeorder")
    assert ok and len(placed) == 1


@pytest.mark.parametrize("quantity", [0.1, 0.2])
def test_a_fractional_crypto_close_can_be_approved(venue, monkeypatch, quantity):
    venue.positions = [_position("BTCUSD", 0.3 - 0.1, "NRML", "CRYPTO")]
    close = {**_exit("BTCUSD", quantity), "exchange": "CRYPTO", "reduce_only": True}
    reply = (True, {"status": "success", "orderid": "77"}, 200)
    (ok, _, _), _, placed = _approve(monkeypatch, close, reply, "placeorder")
    assert ok and len(placed) == 1


def test_a_queued_exit_is_refused_when_the_position_is_gone(venue, monkeypatch):
    venue.positions = []
    (ok, _, status), updates, placed = _approve(
        monkeypatch, {"strategy": "s", "orders": [_exit()], "reduce_only": True}
    )
    assert (ok, status) == (False, 409)
    assert placed == [] and updates == [(5, None, "blocked")]


def test_a_queued_exit_that_still_reduces_is_sent_on_approval(venue, monkeypatch):
    (ok, _, _), updates, placed = _approve(
        monkeypatch, {"strategy": "s", "orders": [_exit()], "reduce_only": True}
    )
    assert ok and len(placed) == 1
    assert updates == [(5, "77", "open")]


def test_a_queued_entry_is_approved_without_any_position_check(venue, monkeypatch):
    venue.positions, venue.positions_ok = [], False
    (ok, _, _), _, placed = _approve(
        monkeypatch, {"strategy": "s", "orders": [_exit(action="BUY")]}
    )
    assert ok and len(placed) == 1


# --- found in review ----------------------------------------------------------------------------


def test_an_exit_filling_between_the_two_reads_is_not_lost(venue, monkeypatch):
    """A resting exit fills while the proof is reading: it must show in the order book or in the
    positions, never in neither."""
    filled = []

    def positions(key, data):
        held = 0 if filled else 75
        filled.append(True)
        return True, {"data": [_position(quantity=held)]}, 200

    def orderbook(key, data):
        status = "complete" if filled else "open"
        filled.append(True)
        return True, {"data": {"orders": [_open_order(status=status)]}}, 200

    monkeypatch.setattr(sandbox_service, "sandbox_get_positions", positions)
    monkeypatch.setattr(sandbox_service, "sandbox_get_orderbook", orderbook)
    _refused(venue, _send(_exit(), stop_loss_exit=True))


def test_a_queued_roll_is_refused_when_its_closing_leg_no_longer_closes(venue, monkeypatch):
    """A stop-loss closed the position while the roll waited: approving it must not open a short."""
    venue.positions = []
    roll = [_exit(reduce_only=True), _exit(symbol=PE, action="BUY")]
    (ok, _, status), updates, placed = _approve(monkeypatch, {"strategy": "s", "orders": roll})
    assert (ok, status) == (False, 409)
    assert placed == [] and updates == [(5, None, "blocked")]


def test_a_queued_roll_that_still_closes_is_sent_whole(venue, monkeypatch):
    roll = [_exit(reduce_only=True), _exit(symbol=PE, action="BUY")]
    (ok, _, _), _, placed = _approve(monkeypatch, {"strategy": "s", "orders": roll})
    assert ok and len(placed[0]["basket_data"]["orders"]) == 2


def test_the_schema_takes_the_per_leg_flag(venue):
    body = {"apikey": "k", "strategy": "s", "orders": [_exit(reduce_only=True)]}
    assert BasketOrderSchema().load(body)["orders"][0]["reduce_only"] is True
    assert "reduce_only" not in BasketOrderSchema().load({**body, "orders": [_exit()]})["orders"][0]


def test_a_per_leg_flag_does_not_skip_approval(venue):
    assert _send(_exit(reduce_only=True))[1]["mode"] == "semi_auto"
    assert venue.sent == []


def test_an_approved_limit_close_is_not_blocked_for_being_a_limit_order(venue, monkeypatch):
    """A person approved it knowing it rests; only the no-approval path needs MARKET."""
    close = _exit(pricetype="LIMIT", price=10)
    (ok, _, _), _, placed = _approve(
        monkeypatch, {"strategy": "s", "orders": [close], "reduce_only": True}
    )
    assert ok and len(placed) == 1


@pytest.mark.parametrize("results", [[{"symbol": CE, "status": "error", "message": "margin"}], []])
def test_a_basket_the_broker_took_nothing_of_is_told_apart_from_a_failed_send(
    venue, monkeypatch, results
):
    """A caller that books from the position book on an unknown outcome must not do so here."""
    reply = (True, {"status": "success", "results": results}, 200)
    (ok, _, status), updates, _ = _approve(
        monkeypatch, {"strategy": "s", "orders": [_exit(action="BUY")]}, reply=reply
    )
    assert (ok, status) == (False, 502)
    assert updates == [(5, None, "no_orders")]


# --- a filled exit is not counted twice ----------------------------------------------------------


def _done(orderid, quantity=75, **extra):
    return _open_order(quantity, status="complete", orderid=orderid, pricetype="MARKET", **extra)


def test_a_second_stop_after_the_first_has_filled_is_sent(venue):
    venue.positions = [_position(quantity=150)]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions, venue.orders = [_position()], [_done("o10")]

    ok, response, _ = _send(_exit(), stop_loss_exit=True)

    assert ok, response
    assert len(venue.sent) == 2


def test_a_third_exit_counts_only_the_fill_the_position_does_not_show(venue):
    venue.positions = [_position(quantity=225)]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions, venue.orders = [_position(quantity=150)], [_done("o10")]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.orders = [_done("o10"), _done("o20")]  # the second is not in the positions yet

    assert not _send(_exit(quantity=150), stop_loss_exit=True)[0]
    assert _send(_exit(), stop_loss_exit=True)[0]


@pytest.mark.parametrize(
    "status, extra",
    [("complete", {}), ("cancelled", {}), ("cancelled", {"filled_quantity": 75})],
)
def test_somebody_elses_exit_does_not_prove_ours_has_landed(venue, status, extra):
    venue.positions = [_position(quantity=225)]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions = [_position(quantity=150)]  # only the other exit has landed
    venue.orders = [_done("o10"), _open_order(status=status, pricetype="MARKET", **extra)]

    assert "already exiting" in _send(_exit(quantity=150), stop_loss_exit=True)[1]["message"]


def test_a_resting_exit_filling_later_does_not_prove_ours_has_landed(venue):
    venue.positions = [_position(quantity=225)]
    venue.orders = [_open_order(pricetype="LIMIT")]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions = [_position(quantity=150)]
    venue.orders = [_done("9"), _done("o10")]

    assert not _send(_exit(quantity=150), stop_loss_exit=True)[0]


def test_a_resting_exit_is_not_subtracted_twice(venue):
    resting = _open_order(pricetype="LIMIT")
    venue.positions, venue.orders = [_position(quantity=225)], [resting]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions = [_position(quantity=150)]
    venue.orders = [resting, _done("o10")]

    ok, response, _ = _send(_exit(), stop_loss_exit=True)

    assert ok, response


def test_an_exit_landing_between_the_two_reads_does_not_prove_ours_has(venue, monkeypatch):
    venue.positions = [_position(quantity=225)]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions, venue.orders = [_position(quantity=150)], [_done("o10")]

    def positions(key, data):
        venue.orders = [_done("o10"), _done("9")]  # somebody else's, after the first book read
        return True, {"data": venue.positions}, 200

    monkeypatch.setattr(sandbox_service, "sandbox_get_positions", positions)

    assert not _send(_exit(quantity=150), stop_loss_exit=True)[0]


# --- part-filled exits ---------------------------------------------------------------------------


def test_the_filled_part_of_our_resting_exit_counts_while_the_position_lags(venue):
    assert _send(_exit(quantity=50), stop_loss_exit=True)[0]
    venue.orders = [_open_order(50, orderid="o10", filled_quantity=40)]  # positions still show 75

    assert "already exiting" in _send(_exit(quantity=65), stop_loss_exit=True)[1]["message"]
    assert _send(_exit(quantity=25), stop_loss_exit=True)[0]


@pytest.mark.parametrize("extra", [{"filled_quantity": 40}, {}])
def test_the_filled_part_of_our_cancelled_exit_counts_while_the_position_lags(venue, extra):
    assert _send(_exit(quantity=50), stop_loss_exit=True)[0]
    venue.orders = [_open_order(50, status="cancelled", orderid="o10", **extra)]

    assert not _send(_exit(), stop_loss_exit=True)[0]


def test_a_part_filled_exit_the_position_shows_is_not_counted_twice(venue):
    venue.positions = [_position(quantity=150)]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.positions = [_position(quantity=110)]
    venue.orders = [_open_order(orderid="o10", filled_quantity=40)]

    assert _send(_exit(), stop_loss_exit=True)[0]


def test_a_part_fill_by_somebody_else_between_the_reads_does_not_prove_ours_has_landed(
    venue, monkeypatch
):
    """A broker book with no fill fields: an order placed after the first read is still "open",
    so any part of it may be what the position fell by."""
    venue.positions = [_position(quantity=150)]
    assert _send(_exit(), stop_loss_exit=True)[0]
    venue.orders = [_done("o10")]  # ours is complete, the position does not show it yet

    def positions(key, data):
        venue.orders = [_done("o10"), _open_order()]  # 50 of these 75 have traded
        return True, {"data": [_position(quantity=100)]}, 200

    monkeypatch.setattr(sandbox_service, "sandbox_get_positions", positions)

    assert not _send(_exit(), stop_loss_exit=True)[0]  # only 25 are really left
    assert len(venue.sent) == 1


def test_an_unfinished_order_reporting_no_pending_quantity_still_counts(venue):
    venue.orders = [_open_order(pending_quantity=0, filled_quantity=0)]
    assert "already exiting" in _refused(venue, _send(_exit(), stop_loss_exit=True))


def test_a_display_warning_is_accepted_and_kept_on_the_queued_row(venue):
    """The warning is text for the Action Center row: it changes neither queueing nor the send."""
    payload = {"apikey": "k", "strategy": "s", "orders": [_exit()], "warning": "another agent holds the other side"}
    assert BasketOrderSchema().load(payload)["warning"] == payload["warning"]


# --- exits the books do not show yet -------------------------------------------------------------


def test_a_leg_whose_reply_was_lost_still_counts(venue, monkeypatch):
    """A broker timeout answers as an error leg, though the order may be at the broker."""
    reply = {"symbol": CE, "status": "error", "message": "Failed to place order"}
    monkeypatch.setattr(
        basket,
        "process_basket_order_with_auth",
        lambda *a: (True, {"status": "success", "results": [reply]}, 200),
    )
    assert _send(_exit(), stop_loss_exit=True)[0]

    assert "already exiting" in _send(_exit(), stop_loss_exit=True)[1]["message"]


@pytest.mark.parametrize(
    "filled", [{"order_status": "complete"}, {"order_status": "open", "filled_quantity": 40}]
)
@pytest.mark.parametrize("seen_resting", [True, False])
def test_a_resting_close_filling_late_counts_until_the_position_shows_it(
    venue, monkeypatch, filled, seen_resting
):
    clock = [1000.0]
    monkeypatch.setattr(reduce_only.time, "monotonic", lambda: clock[0])
    venue.positions = [_position(quantity=150)]
    close = _exit(pricetype="LIMIT", price=10)
    with monkeypatch.context() as patch:  # it stubs the basket send
        assert _approve(patch, {"strategy": "s", "orders": [close], "reduce_only": True})[0][0]
    resting = _open_order(orderid="77", pricetype="LIMIT")
    if seen_resting:
        venue.orders = [resting]
        clock[0] += 60
        assert not _send(_exit(quantity=150), stop_loss_exit=True)[0]

    clock[0] += 600
    venue.orders = [{**resting, **filled}]  # the position book still shows 150

    assert not _send(_exit(quantity=100), stop_loss_exit=True)[0]  # only 75 are left to exit
    assert venue.sent == []

    clock[0] += reduce_only.RECENT_SEND_SECONDS + 1
    venue.positions, venue.orders = [_position()], [_done("77")]
    assert _send(_exit(), stop_loss_exit=True)[0]  # the position shows it: not counted again


@pytest.mark.parametrize(
    "broker, key, raw, expected",
    [
        ("zerodha", "status", "OPEN PENDING", "open"),
        ("zerodha", "status", "CANCELLED AMO", "cancelled"),
        ("paytm", "display_status", "Modify Pending", "modify pending"),
    ],
)
def test_an_unmapped_status_is_not_the_previous_rows(broker, key, raw, expected):
    mapping = importlib.import_module(f"broker.{broker}.mapping.order_data")
    done = "COMPLETE" if broker == "zerodha" else "Successful"

    rows = mapping.transform_order_data([{key: done}, {key: raw}])

    assert [row["order_status"] for row in rows] == ["complete", expected]
    assert mapping.transform_order_data([{key: raw}])[0]["order_status"] == expected


@pytest.mark.parametrize("filled, left", [(0, 75), (40, 35)])
def test_a_cancelled_zerodha_close_counts_only_what_it_filled(venue, monkeypatch, filled, left):
    """A stop after cancelling a resting close must not wait for approval."""
    clock = [1000.0]
    monkeypatch.setattr(reduce_only.time, "monotonic", lambda: clock[0])
    close = _exit(pricetype="LIMIT", price=10)
    with monkeypatch.context() as patch:  # it stubs the basket send
        assert _approve(patch, {"strategy": "s", "orders": [close], "reduce_only": True})[0][0]
    clock[0] += 600
    mapping = importlib.import_module("broker.zerodha.mapping.order_data")
    venue.orders = mapping.transform_order_data(
        [
            {
                "order_id": "77",
                "tradingsymbol": CE,
                "exchange": "NFO",
                "product": "NRML",
                "transaction_type": "SELL",
                "order_type": "LIMIT",
                "status": "CANCELLED",
                "quantity": 75,
                "filled_quantity": filled,
                "pending_quantity": 0,
            }
        ]
    )  # the position book still shows 75

    if filled:
        assert not _send(_exit(quantity=left + 1), stop_loss_exit=True)[0]
    ok, response, _ = _send(_exit(quantity=left), stop_loss_exit=True)

    assert ok, response


def test_a_lost_slice_is_counted_at_its_own_size(venue, monkeypatch):
    """A freeze-sliced exit: the 1800 reply is lost, the 600 one answers."""
    venue.positions = [_position(quantity=2400)]
    reply = [
        {"symbol": CE, "status": "error", "message": "Failed to place order"},
        {"symbol": CE, "quantity": 600, "status": "success", "orderid": "small"},
    ]
    monkeypatch.setattr(
        basket,
        "process_basket_order_with_auth",
        lambda *a: (True, {"status": "success", "results": reply}, 200),
    )
    assert _send(_exit(quantity=1800), _exit(quantity=600), stop_loss_exit=True)[0]
    venue.orders = [_done("small", 600), _done("lost", 1800)]  # positions still show 2400

    assert not _send(_exit(quantity=1200), stop_loss_exit=True)[0]


@pytest.mark.parametrize("analyze", [True, False])
def test_a_basket_result_says_which_size_its_order_id_is(monkeypatch, analyze):
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: analyze)
    monkeypatch.setattr(basket.bus, "publish", lambda _event: None)
    monkeypatch.setattr(
        sandbox_service, "sandbox_place_order", lambda *a, **k: (True, {"orderid": "1"}, 200)
    )
    import services.quotes_service as quotes_service

    monkeypatch.setattr(quotes_service, "get_multiquotes", lambda **_: (False, {}, 500))
    broker = SimpleNamespace(place_order_api=lambda data, token: (SimpleNamespace(status=200), {}, "1"))
    monkeypatch.setattr(basket, "import_broker_module", lambda _name: broker)
    order = _exit(quantity=600)

    _, response, _ = basket.process_basket_order_with_auth(
        {"strategy": "s", "apikey": "k", "orders": [order]}, "token", "zerodha", {}
    )

    assert response["results"][0]["quantity"] == 600


def test_a_full_close_names_the_gtt_stop_it_leaves_resting(venue, monkeypatch):
    """A GTT is not in the order book, so the reduce-only check does not count it."""
    gtt = {
        "trigger_id": "g1",
        "status": "active",
        "symbol": CE,
        "exchange": "NFO",
        "legs": [{"action": "SELL", "quantity": 75, "product": "NRML"}],
    }
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": [gtt]}, 200),
    )
    close = {**_exit(), "strategy": "chart", "reduce_only": True}
    (ok, response, _), _, _ = _approve(monkeypatch, close, api_type="placeorder")
    assert ok and "GTT g1 (SELL 75)" in response["warning"]
    assert "Nothing was cancelled" in response["warning"]

    venue.positions = [_position(quantity=150)]  # a part close: the stop still protects the rest
    reduce_only.reset_recent()
    (ok, response, _), _, _ = _approve(monkeypatch, close, api_type="placeorder")
    assert ok and "warning" not in response

    venue.positions = [_position(quantity=100)]  # 25 left: the stop for 75 is now too large
    reduce_only.reset_recent()
    (ok, response, _), _, _ = _approve(monkeypatch, close, api_type="placeorder")
    assert ok and "GTT g1 (SELL 75)" in response["warning"]
    assert "more than the 25 left open" in response["warning"]


def test_leftover_stops_names_resting_orders_and_says_when_a_book_is_unread(venue, monkeypatch):
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (False, {"message": "down"}, 500),
    )
    venue.orders = [_open_order(status="trigger pending", pricetype="SL-M")]
    text = reduce_only.leftover_stops("k", "token", "zerodha", True, CE, "NFO", "NRML")
    assert "order 9 (SELL 75 SL-M)" in text and "GTT book could not be read" in text


@pytest.mark.parametrize("analyze", [True, False])
def test_close_all_names_everything_left_resting(venue, monkeypatch, analyze):
    """Close All and /closeposition flatten the account, so every resting stop and GTT is left."""
    import services.close_position_service as closer

    gtt = {
        "trigger_id": "g1",
        "status": "active",
        "symbol": "OTHER",
        "exchange": "NFO",
        "legs": [{"action": "SELL", "quantity": 75, "product": "NRML"}],
    }
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": [gtt]}, 200),
    )
    monkeypatch.setattr(closer, "get_analyze_mode", lambda: analyze)
    monkeypatch.setattr(closer.bus, "publish", lambda _event: None)
    monkeypatch.setattr(
        sandbox_service,
        "sandbox_close_position",
        lambda *a, **k: (True, {"status": "success", "message": "closed"}, 200),
    )
    broker = SimpleNamespace(close_all_positions=lambda *a: ({"status": "success"}, 200))
    monkeypatch.setattr(closer, "import_broker_module", lambda _name: broker)
    venue.orders = [_open_order(status="trigger pending", pricetype="SL-M")]
    import services.orderbook_service as orderbook_service

    monkeypatch.setattr(
        orderbook_service,
        "get_orderbook_with_auth",
        lambda *a, **k: (True, {"data": {"orders": venue.orders}}, 200),
    )

    ok, response, _ = closer.close_position_with_auth({}, "token", "zerodha", {"apikey": "k"})

    assert ok
    assert f"order 9 ({CE} SELL 75 SL-M)" in response["warning"]
    assert "GTT g1 (OTHER SELL 75)" in response["warning"]
    assert "Nothing was cancelled" in response["warning"]


@pytest.mark.parametrize("raises", [False, True])
def test_failed_close_all_names_the_stops_left_resting(venue, monkeypatch, raises):
    """A close all can flatten some positions and then fail: their stops are still resting."""
    import services.close_position_service as closer
    import services.orderbook_service as orderbook_service

    def close_all(*_args):
        if raises:
            raise RuntimeError("socket dropped after the first exit")
        return {"status": "error", "message": "1 position(s) could not be squared off"}, 500

    monkeypatch.setattr(closer, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(closer.bus, "publish", lambda _event: None)
    broker = SimpleNamespace(close_all_positions=close_all)
    monkeypatch.setattr(closer, "import_broker_module", lambda _name: broker)
    venue.orders = [_open_order(status="trigger pending", pricetype="SL-M")]
    monkeypatch.setattr(
        orderbook_service,
        "get_orderbook_with_auth",
        lambda *a, **k: (True, {"data": {"orders": venue.orders}}, 200),
    )
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": []}, 200),
    )

    ok, response, status = closer.close_position_with_auth({}, "token", "zerodha", {"apikey": "k"})

    assert not ok and status == 500
    assert response["message"].startswith("Failed to" if raises else "1 position(s)")
    assert f"order 9 ({CE} SELL 75 SL-M)" in response["message"]


def test_leftover_stops_stays_short_enough_to_send(venue, monkeypatch):
    """Telegram refuses over 4096 characters, which would lose the whole warning."""
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": []}, 200),
    )
    venue.orders = [_open_order(orderid=str(n), pricetype="LIMIT") for n in range(200)]
    text = reduce_only.leftover_stops("k", "token", "zerodha", True, "", "", "")
    assert len(text) < 4096 and "and 180 more" in text


# --- a direct close that must prove it closes (the app's manual close, Trade D717) -----------------


def test_a_direct_close_that_asks_for_proof_is_refused_the_second_time(venue):
    """Auto mode: the fake book still shows 75 after the first close filled, so a repeat would open a short."""
    venue.mode = "auto"
    assert _send(_exit(reduce_only=True), require_reduce_only=True)[0]
    ok, response, status = _send(_exit(reduce_only=True), require_reduce_only=True)
    assert (ok, status, response["error_code"]) == (False, 409, "close_not_verified")
    assert len(venue.sent) == 1


def test_a_direct_order_that_does_not_ask_for_proof_is_sent_as_before(venue):
    venue.mode, venue.positions = "auto", []
    assert _send(_exit(reduce_only=True))[0]
    assert BasketOrderSchema().load({"apikey": "k", "strategy": "s", "orders": [_exit()], "require_reduce_only": True})


# --- a basket confirmed as live is never sent to the sandbox (require_live, Trade D729) --------------


@pytest.mark.parametrize("mode", ["auto", "semi_auto"])
@pytest.mark.parametrize("flags", [{}, {"require_reduce_only": True}])
def test_a_basket_confirmed_live_is_refused_once_analyze_is_on(venue, mode, flags):
    venue.mode = mode  # venue.analyze is True: switched after the caller checked
    order = _exit(reduce_only=True) if flags else _exit()
    ok, response, status = _send(order, require_live=True, **flags)
    assert (ok, status) == (False, 409) and "now in Sandbox mode" in response["message"], response
    assert venue.sent == [] and venue.queued == []


def test_the_basket_schema_takes_require_live():
    assert BasketOrderSchema().load({"apikey": "k", "strategy": "s", "orders": [_exit()], "require_live": True})


# A long option can be the cover of a short: selling it alone without approval would leave the
# short uncovered (2026-12-29-stop-loss-bypass-can-sell-a-hedge).
SHORT, HEDGE = "NIFTY30DEC2624000CE", "NIFTY30DEC2624200CE"


@pytest.mark.parametrize(
    "positions, orders",
    [
        # the hedge of a spread sold on its own
        ([_position(SHORT, -75), _position(HEDGE, 75)], [_exit(HEDGE)]),
        # more hedge sold than short bought back
        (
            [_position(SHORT, -150), _position(HEDGE, 150)],
            [_exit(SHORT, 75, "BUY"), _exit(HEDGE, 150)],
        ),
        # the hedge of a later expiry's short, held in another product
        (
            [_position("NIFTY06JAN2724000CE", -75, "MIS"), _position(HEDGE, 75)],
            [_exit(HEDGE)],
        ),
    ],
)
def test_a_stop_that_would_uncover_a_short_needs_approval(venue, positions, orders):
    venue.positions = positions
    assert "uncovered" in _refused(venue, _send(*orders, stop_loss_exit=True))


@pytest.mark.parametrize(
    "positions, orders",
    [
        # the whole spread closed together
        (
            [_position(SHORT, -75), _position(HEDGE, 75)],
            [_exit(SHORT, 75, "BUY"), _exit(HEDGE)],
        ),
        # only the long in excess of the shorts
        ([_position(SHORT, -75), _position(HEDGE, 150)], [_exit(HEDGE)]),
        # the short bought back, the long kept
        ([_position(SHORT, -75), _position(HEDGE, 75)], [_exit(SHORT, 75, "BUY")]),
        # a short of the other option type or another underlying is not covered by it
        ([_position(PE, -75), _position(HEDGE, 75)], [_exit(HEDGE)]),
        ([_position("BANKNIFTY30DEC2650000CE", -30), _position(HEDGE, 75)], [_exit(HEDGE)]),
        # a short already uncovered beside an unrelated stop on a long future
        (
            [_position(SHORT, -75), _position("NIFTY30DEC26FUT", 75)],
            [_exit("NIFTY30DEC26FUT")],
        ),
    ],
)
def test_a_stop_that_uncovers_nothing_still_skips_approval(venue, positions, orders):
    venue.positions = positions
    ok, response, status = _send(*orders, stop_loss_exit=True)
    assert (ok, status) == (True, 200), response
    assert len(venue.sent) == 1 and venue.queued == []
