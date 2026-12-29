"""A short never goes out ahead of its hedge, and a hedge is never sold ahead of the buy-back
(Trade D714): acceptance is not a fill, and a lost reply is not a refusal."""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (the app's import order; a service imported first hits a cycle)
import services.basket_order_service as basket
import services.options_multiorder_service as multi
import services.strategy_module.engine as engine
from services.strategy_module import order_dispatch, state
from utils import order_outcome

BUY = {"symbol": "NIFTY30DEC3024500CE", "exchange": "NFO", "action": "BUY", "quantity": "65"}
SELL = {"symbol": "NIFTY30DEC3024000CE", "exchange": "NFO", "action": "SELL", "quantity": "65"}


@pytest.fixture(autouse=True)
def _no_waiting(module_sleep):
    for module in (order_outcome, basket, multi, engine):
        module_sleep(module, lambda s: None)


@pytest.mark.parametrize("status,sent_sell", [("complete", True), ("open", False),
                                              ("rejected", False), ("", False)])
def test_basket_sell_waits_for_the_buy_to_fill(monkeypatch, status, sent_sell):
    sent = []

    def place(order, auth):
        sent.append(order["action"])
        return SimpleNamespace(status=200), {"status": "success"}, "OID1"

    monkeypatch.setattr(basket, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(basket, "import_broker_module", lambda n: SimpleNamespace(place_order_api=place))
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)
    monkeypatch.setattr(
        "services.orderstatus_service.get_order_status",
        lambda data, **kw: (bool(status), {"data": {"order_status": status}}, 200),
    )

    basket.process_basket_order_with_auth(
        {"orders": [SELL, BUY], "strategy": "s", "apikey": "k"}, "token", "indmoney", {}
    )

    assert sent == (["BUY", "SELL"] if sent_sell else ["BUY"])


def test_options_multiorder_sell_waits_for_the_buy_to_fill(monkeypatch):
    sent = []

    def place(leg, common, api_key, index, *args, **kwargs):
        sent.append(leg["action"])
        return {"leg": index + 1, "status": "success", "exchange": "NFO", "orderid": "1"}

    monkeypatch.setattr(multi, "resolve_and_place_leg", place)
    monkeypatch.setattr(multi, "get_underlying_ltp", lambda *a: (True, 24000.0, ""))
    monkeypatch.setattr(multi, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(multi.bus, "publish", lambda event: None)
    monkeypatch.setattr(multi, "hedge_filled", lambda ids, *a: False)

    multi.process_multiorder_with_auth(
        {"underlying": "NIFTY", "exchange": "NSE_INDEX", "legs": [{"action": "SELL"}, {"action": "BUY"}]},
        "t", "indmoney", "k", {},
    )

    assert sent == ["BUY"]


def test_a_lost_live_reply_is_unknown_and_a_refusal_is_not(monkeypatch):
    monkeypatch.setattr(order_dispatch, "resolve_bound_auth", lambda *a: ("t", "b", None))
    for code, unknown in ((502, True), (500, True), (400, False), (429, False)):
        monkeypatch.setattr(
            "services.place_order_service.place_order_with_auth",
            lambda *a, code=code, **k: (False, {"message": "x"}, code),
        )
        result = order_dispatch._dispatch_live("k", dict(BUY), None)
        assert (result.ok, result.unknown) == (False, unknown), code


def test_a_long_is_not_confirmed_until_it_fills(monkeypatch):
    legs = [{"leg_id": 1, "position": "B", "exchange": "NFO"}]
    accepted = [{"leg_id": 1, "ok": True, "broker_order_id": "A"}]
    answer = {"order_status": "open"}
    monkeypatch.setattr(
        order_dispatch, "fetch_order_status",
        lambda **kw: order_dispatch.OrderStatusResult(ok=True, order=answer),
    )
    assert not engine._longs_filled(legs, accepted, "live", "k", None)
    answer["order_status"] = "complete"
    assert engine._longs_filled(legs, accepted, "live", "k", None)
    assert not engine._longs_filled(legs, [{**accepted[0], "ok": False}], "live", "k", None)


def test_a_stopping_run_keeps_the_hedge_while_the_short_is_held(monkeypatch):
    run_id = 987654
    legs = [
        {"leg_id": 1, "position": "B", "symbol": "LONG", "exchange": "NFO", "quantity": 65},
        {"leg_id": 2, "position": "S", "symbol": "SHORT", "exchange": "NFO", "quantity": 65},
    ]
    state.init_run_state(run_id, 1, legs)
    with state.run_state(run_id) as run:
        for leg in run["legs"].values():
            leg.update(status="open", entry_status="complete")
        run["stopping"] = True
    sent = []

    def refuse(**kwargs):
        sent.append(kwargs["order"]["symbol"])
        return order_dispatch.DispatchResult(ok=False, error="margin")

    monkeypatch.setattr(order_dispatch, "dispatch_order", refuse)
    monkeypatch.setattr(engine, "_binding_for", lambda *a: None)
    monkeypatch.setattr(engine, "_reconcile_working_exits", lambda *a: None)
    monkeypatch.setattr(engine, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_record_acknowledgement", lambda *a: True)
    monkeypatch.setattr(engine.store, "record_order", lambda *a: None)

    exits = engine._exit_legs(run_id, {"id": 1}, [1, 2], "exit_close_all", "live", "k", "u")

    assert sent == ["SHORT"]
    assert [o.get("held_back", False) for o in exits] == [False, True]
    assert state.get_run_state(run_id)["legs"]["1"].get("exit_claim_token") is None
    state.clear_run_state(run_id)


def _spread(monkeypatch, run_id, legs):
    state.init_run_state(run_id, 1, legs)
    with state.run_state(run_id) as run:
        for leg in run["legs"].values():
            leg.update(status="open", entry_status="complete")
    sent, events = [], []

    def send(**kwargs):
        sent.append(kwargs["order"]["symbol"])
        return order_dispatch.DispatchResult(ok=False, error="margin")

    book = [{"symbol": leg["symbol"], "exchange": "NFO", "product": "NRML",
             "quantity": leg["quantity"] if leg["position"] == "B" else -leg["quantity"]} for leg in legs]
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, {"data": book}))
    monkeypatch.setattr(order_dispatch, "dispatch_order", send)
    monkeypatch.setattr(engine, "_binding_for", lambda *a: None)
    monkeypatch.setattr(engine, "_reconcile_working_exits", lambda *a: None)
    monkeypatch.setattr(engine, "_emit", lambda *a, **k: events.append(a))
    monkeypatch.setattr(engine, "_record_acknowledgement", lambda *a: True)
    monkeypatch.setattr(engine.store, "record_order", lambda *a: None)
    return sent, events


def _leg(leg_id, position, symbol, quantity=65):
    return {"leg_id": leg_id, "position": position, "symbol": symbol, "exchange": "NFO", "quantity": quantity}


def test_a_long_legs_own_stop_does_not_leave_its_short_uncovered(monkeypatch):
    run_id = 987655
    sent, events = _spread(monkeypatch, run_id, [
        _leg(1, "B", "NIFTY30DEC3024500CE"), _leg(2, "S", "NIFTY30DEC3024000CE")])
    for _ in range(3):  # the stop fires again on every tick
        [out] = engine._exit_legs(run_id, {"id": 1}, [1], "exit_sl", "live", "k", "u")
    assert sent == [] and out["held_back"] is True and len(events) == 1
    assert state.get_run_state(run_id)["legs"]["1"].get("exit_claim_token") is None
    state.clear_run_state(run_id)


@pytest.mark.parametrize("others", [
    [_leg(2, "S", "NIFTY30DEC3024000PE")],                                   # the other side of a condor
    [_leg(2, "S", "BANKNIFTY30DEC3052000CE")],                               # another underlying
    [_leg(2, "S", "NIFTY30DEC3024000CE"), _leg(3, "B", "NIFTY30DEC3024600CE")],  # still covered without it
])
def test_a_long_that_covers_nothing_still_exits_on_its_stop(monkeypatch, others):
    run_id = 987656
    sent, _ = _spread(monkeypatch, run_id, [_leg(1, "B", "NIFTY30DEC3024500CE"), *others])
    engine._exit_legs(run_id, {"id": 1}, [1], "exit_sl", "live", "k", "u")
    assert sent == ["NIFTY30DEC3024500CE"]
    state.clear_run_state(run_id)
