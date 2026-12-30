"""A part-placed Flow node: the stops wired after it run for what filled, and nothing else (D816)."""

from types import SimpleNamespace

import pytest
from test_flow_partial_legs import CE, PE, _fake_broker

import services.flow_executor_service as flow
import services.place_order_service as place
import services.reduce_only_service as reduce_only
from services.flow_openalgo_client import FlowOpenAlgoClient

LEG = {"exchange": "NFO", "quantity": 130, "product": "NRML"}


def _stop(node_id, symbol, **data):
    return {
        "id": node_id,
        "type": "placeOrder",
        "data": {
            **LEG,
            "symbol": symbol,
            "action": "BUY",
            "priceType": "SL-M",
            "triggerPrice": 150,
            **data,
        },
    }


def _run(
    monkeypatch,
    filled,
    later,
    edges=None,
    status="complete",
    refused=(PE,),
    positions=None,
    bought=False,
    then=None,
    seen=None,
):
    """Basket [SELL CE, SELL PE], PE refused; ``filled`` is what the book shows filled of the CE."""
    sent = _fake_broker(monkeypatch, refused)
    stops = []
    side = "BUY" if bought else "SELL"

    def order_row(self, order_id):
        return {
            "status": "success",
            "data": {
                **LEG,
                "symbol": CE,
                "action": side,
                "order_status": status,
                "filled_quantity": filled,
            },
        }

    real = FlowOpenAlgoClient.place_order

    def place(self, **order):
        stops.append((order["action"], order["symbol"], order["quantity"], order["price_type"]))
        return real(self, **order)

    monkeypatch.setattr(FlowOpenAlgoClient, "get_order_status", order_row)
    monkeypatch.setattr(FlowOpenAlgoClient, "place_order", place)
    held = [{**LEG, "symbol": CE, "quantity": -130}] if positions is None else positions
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: held)
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    monkeypatch.setattr(reduce_only, "_recent", [])
    monkeypatch.setattr("utils.order_outcome.FILL_WAITS_S", (0.0,))
    monkeypatch.setattr("services.flow_protective_stops.FILL_WAITS_S", (0.0,))

    nodes = [
        {
            "id": "a",
            "type": "basketOrder",
            "data": {
                "orders": [
                    {**LEG, "symbol": CE, "action": side},
                    {**LEG, "symbol": PE, "action": "SELL"},
                ]
            },
        },
        *later,
    ]
    wires = edges or [("a", n["id"]) for n in later]
    edge_map: dict[str, list[dict]] = {}
    for source, target in wires:
        edge_map.setdefault(source, []).append({"source": source, "target": target})
    context = flow.WorkflowContext()
    executor = flow.NodeExecutor(FlowOpenAlgoClient("k"), context, [])
    flow.execute_node_chain("a", nodes, edge_map, {}, executor, context, {})
    if then:  # a second entry of the same run
        flow.execute_node_chain(then, nodes, edge_map, {}, executor, context, {})
    if seen is not None:
        seen.update(context.variables, sent=sent)
    assert sent.count((side, CE)) == 1  # no resend
    return stops, executor.errors[0]["message"]


def test_the_accepted_leg_gets_its_stop_and_the_refused_one_none(monkeypatch):
    stops, message = _run(monkeypatch, 130, [_stop("c", CE), _stop("p", PE)])
    assert stops == [("BUY", CE, 130, "SL-M")]
    assert f"BUY stop placed for 130 {CE} (order O1)" in message
    assert f"BUY stop on {PE} not sent: nothing filled" in message


def test_a_chain_of_stops_runs_and_is_sized_to_the_fill(monkeypatch):
    later = [_stop("p", PE), _stop("c", CE), _stop("c2", CE)]
    stops, message = _run(
        monkeypatch, 65, later, edges=[("a", "p"), ("p", "c"), ("c", "c2")], status="open"
    )
    assert stops == [("BUY", CE, 65, "SL-M")]  # never the 130 asked for, never twice
    assert "65 of 130 filled" in message


@pytest.mark.parametrize(
    "filled, status, said",
    [
        (0, "open", "0 of 130 filled"),
        (None, "open", "fill UNKNOWN"),
    ],
)
def test_no_stop_without_a_shown_fill(monkeypatch, filled, status, said):
    stops, message = _run(monkeypatch, filled, [_stop("c", CE)], status=status)
    assert stops == []
    assert said in message


def test_no_stop_that_would_open_a_position(monkeypatch):
    stops, message = _run(monkeypatch, 130, [_stop("c", CE)], positions=[])
    assert stops == []
    assert "does not reduce the open position" in message
    assert f"130 {CE} filled (SELL) has NO stop" in message


def test_only_stops_run_and_a_stop_behind_a_condition_is_named(monkeypatch):
    later = [
        _stop("m", CE, priceType="MARKET"),
        {"id": "x", "type": "closePositions", "data": {}},
        {"id": "q", "type": "timeCondition", "data": {}},
        _stop("c", CE),
    ]
    stops, message = _run(
        monkeypatch, 130, later, edges=[("a", "m"), ("a", "x"), ("a", "q"), ("q", "c")]
    )
    assert stops == []
    assert "not a stop order" in message
    assert "closePositions node x not run" in message
    assert "placeOrder node c not run: it is behind a condition" in message


def test_a_basket_of_stops_sends_only_the_filled_leg(monkeypatch):
    rows = [
        {**LEG, "symbol": s, "action": "BUY", "pricetype": "SL-M", "triggerPrice": 150}
        for s in (CE, PE)
    ]
    stops, _ = _run(
        monkeypatch, 130, [{"id": "b", "type": "basketOrder", "data": {"orders": rows}}]
    )
    assert stops == [("BUY", CE, 130, "SL-M")]


def test_a_sell_stop_on_a_long_that_covers_a_short_is_not_sent(monkeypatch):
    short = {**LEG, "symbol": "NIFTY30DEC3025000CE", "quantity": -130}
    stops, message = _run(
        monkeypatch,
        130,
        [_stop("c", CE, action="SELL")],
        positions=[{**LEG, "symbol": CE, "quantity": 130}, short],
        bought=True,
    )
    assert stops == []
    assert "covers a short you hold" in message


def test_a_shared_stop_node_still_stops_the_other_entry(monkeypatch):
    """A second entry wired to the same stop node keeps its stop; the first leg is not resent."""
    far = "NIFTY30DEC3026000CE"
    other = {
        "id": "o",
        "type": "placeOrder",
        "data": {**LEG, "symbol": far, "action": "SELL"},
    }
    rows = [
        {**LEG, "symbol": s, "action": "BUY", "pricetype": "SL-M", "triggerPrice": 150}
        for s in (CE, far, PE)
    ]
    count = {
        "id": "v",
        "type": "variable",
        "data": {"operation": "increment", "variableName": "n"},
    }
    stop = {"id": "b", "type": "basketOrder", "data": {"orders": rows}}
    seen: dict = {}
    _run(
        monkeypatch,
        130,
        [other, count, stop],
        edges=[("a", "v"), ("o", "v"), ("v", "b")],
        then="o",
        seen=seen,
        positions=[{**LEG, "symbol": s, "quantity": -130} for s in (CE, far)],
    )
    assert seen["sent"].count(("BUY", CE)) == 1
    assert seen["sent"].count(("BUY", far)) == 1
    assert ("BUY", PE) not in seen["sent"]  # refused at entry: a stop there would open it
    assert float(seen["n"]) == 1


def _book(monkeypatch, refused, held, resting=False):
    """A broker refusing the orders for which ``refused(action, symbol)`` is true, whose book
    shows every accepted entry filled (``resting``: none) and ``held`` as the position."""
    sent = _fake_broker(monkeypatch, ())
    fake = place.import_broker_module("zerodha")
    accept, orders = fake.place_order_api, {}

    def place_order_api(order, auth):
        accept(order, auth)  # records the send
        if refused(order["action"], order["symbol"]):
            return SimpleNamespace(status=400), {"status": "error", "message": "RMS"}, None
        oid = f"O{len(sent)}"
        orders[oid] = order
        return SimpleNamespace(status=200), {"status": "success"}, oid

    def order_row(self, order_id):
        order = orders[order_id]
        return {
            "status": "success",
            "data": {
                **LEG,
                "symbol": order["symbol"],
                "action": order["action"],
                "order_status": "open" if resting else "complete",
                "filled_quantity": 0 if resting else 130,
            },
        }

    fake.place_order_api = place_order_api
    monkeypatch.setattr(FlowOpenAlgoClient, "get_order_status", order_row)
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: held)
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    monkeypatch.setattr(reduce_only, "_recent", [])
    monkeypatch.setattr("utils.order_outcome.FILL_WAITS_S", (0.0,))
    monkeypatch.setattr("services.flow_protective_stops.FILL_WAITS_S", (0.0,))
    return sent


def _flow(nodes, wires):
    edge_map: dict[str, list[dict]] = {}
    for source, target in wires:
        edge_map.setdefault(source, []).append({"source": source, "target": target})
    context = flow.WorkflowContext()
    executor = flow.NodeExecutor(FlowOpenAlgoClient("k"), context, [])
    nodes = [{"id": "s", "type": "start", "data": {}}, *nodes]
    flow.execute_node_chain("s", nodes, edge_map, {}, executor, context, {})
    return " ".join(e["message"] for e in executor.errors)


def _entry(node_id, *symbols):
    rows = [{**LEG, "symbol": s, "action": "SELL"} for s in symbols]
    return {"id": node_id, "type": "basketOrder", "data": {"orders": rows}}


def _short(*symbols):
    return [{**LEG, "symbol": s, "quantity": -130} for s in symbols]


@pytest.mark.parametrize("resting", [False, True])
def test_a_refused_stop_does_not_cost_the_next_stop(monkeypatch, resting):
    """entry -> stop CE (refused) -> stop PE: the PE stop goes out only for a shown fill."""
    sent = _book(
        monkeypatch, lambda action, symbol: (action, symbol) == ("BUY", CE), _short(CE, PE), resting
    )
    message = _flow(
        [_entry("a", CE, PE), _stop("c", CE), _stop("p", PE)],
        [("s", "a"), ("a", "c"), ("c", "p")],
    )
    assert sent.count(("BUY", PE)) == (0 if resting else 1)
    assert sent.count(("SELL", CE)) == sent.count(("SELL", PE)) == 1  # no entry resent
    assert "RMS" in message


@pytest.mark.parametrize(
    "order, resting", [(("a", "o"), False), (("o", "a"), False), (("a", "o"), True)]
)
def test_a_shared_stop_never_goes_for_a_leg_the_other_entry_had_refused(
    monkeypatch, order, resting
):
    """Entries a [CE, PE refused] and o [FAR] share the stops; either may run first."""
    far = "NIFTY30DEC3026000CE"
    sent = _book(monkeypatch, lambda action, symbol: symbol == PE, _short(CE, far), resting)
    rows = [
        {**LEG, "symbol": s, "action": "BUY", "pricetype": "SL-M", "triggerPrice": 150}
        for s in (CE, far, PE)
    ]
    _flow(
        [
            _entry("a", CE, PE),
            _entry("o", far),
            {"id": "b", "type": "basketOrder", "data": {"orders": rows}},
        ],
        [("s", order[0]), ("s", order[1]), ("a", "b"), ("o", "b")],
    )
    assert ("BUY", PE) not in sent  # nothing held there: a stop would open it
    assert sent.count(("BUY", CE)) == 1
    assert sent.count(("BUY", far)) >= 1


def test_a_stop_behind_one_entry_still_rests_before_the_fill(monkeypatch):
    """Not shared, so no proof: the stop of a resting entry is sent with it, as before."""
    sent = _book(monkeypatch, lambda action, symbol: False, [], resting=True)
    _flow([_entry("a", CE), _stop("c", CE)], [("s", "a"), ("a", "c")])
    assert sent.count(("BUY", CE)) == 1


def test_a_failed_entry_still_stops_what_an_earlier_entry_filled(monkeypatch):
    """a accepted -> b refused -> stop for a's leg."""
    sent = _book(monkeypatch, lambda action, symbol: symbol == PE, _short(CE))
    _flow([_entry("a", CE), _entry("b", PE), _stop("c", CE)], [("s", "a"), ("a", "b"), ("b", "c")])
    assert sent.count(("BUY", CE)) == 1
    assert ("BUY", PE) not in sent


@pytest.mark.parametrize(
    "status, filled, stopped",
    [("rejected", 0, []), ("cancelled", 0, []), ("cancelled", 65, [65]), ("open", 0, [130])],
)
def test_a_stop_is_not_sent_behind_an_entry_that_is_over_unfilled(
    monkeypatch, status, filled, stopped
):
    """A dead entry gets no stop (a part fill: that much); one that may still fill keeps it."""
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE))
    stops, real = [], FlowOpenAlgoClient.place_order

    def place(self, **order):
        if order["action"] == "BUY":
            stops.append(order["quantity"])
        return real(self, **order)

    def order_row(self, order_id):
        data = {**LEG, "symbol": CE, "action": "SELL", "order_status": status}
        return {"status": "success", "data": {**data, "filled_quantity": filled}}

    monkeypatch.setattr(FlowOpenAlgoClient, "place_order", place)
    monkeypatch.setattr(FlowOpenAlgoClient, "get_order_status", order_row)
    entry = {"id": "a", "type": "placeOrder", "data": {**LEG, "symbol": CE, "action": "SELL"}}
    _flow([entry, _stop("c", CE)], [("s", "a"), ("a", "c")])
    assert stops == stopped
    assert sent.count(("BUY", CE)) == len(stopped)


FAR = "NIFTY30DEC3026000CE"
SL = {"priceType": "SL-M", "triggerPrice": 150}


def _shared(monkeypatch, stop, refused=(PE,), held=(CE, FAR), order=("a", "o")):
    """Entries a [CE, PE] and o [FAR] both wired to ``stop``; ``refused`` symbols are not taken."""
    sent = _book(monkeypatch, lambda action, symbol: symbol in refused, _short(*held))
    for module in ("option_symbol_service", "options_multiorder_service"):
        monkeypatch.setattr(
            f"services.{module}.get_option_symbol",
            lambda **k: (True, {"status": "success", "symbol": PE, "exchange": "NFO"}, 200),
        )
    message = _flow(
        [_entry("a", CE, PE), _entry("o", FAR), {"id": "b", **stop}],
        [("s", order[0]), ("s", order[1]), ("a", "b"), ("o", "b")],
    )
    return sent, message


@pytest.mark.parametrize(
    "stop",
    [
        {"type": "smartOrder", "data": {**LEG, **SL, "symbol": PE, "action": "BUY"}},
        {
            "type": "optionsOrder",
            "data": {
                **SL,
                "underlying": "NIFTY",
                "expiryDate": "30DEC30",
                "offset": "ATM",
                "optionType": "PE",
                "action": "BUY",
                "quantity": 1,
            },
        },
        {
            "type": "basketOrder",
            "data": {
                "orders": [
                    {**LEG, "symbol": FAR, "action": "SELL"},
                    {**LEG, "symbol": PE, "action": "BUY", "pricetype": "SL-M", "triggerPrice": 9},
                ]
            },
        },
        {
            "type": "optionsMultiOrder",
            "data": {
                "strategy": "custom",
                "underlying": "NIFTY",
                "expiryDate": "30DEC30",
                "legs": [
                    {**SL, "offset": "ATM", "optionType": "PE", "action": "BUY", "quantity": 1}
                ],
            },
        },
    ],
    ids=["smart", "options", "mixed basket", "multi"],
)
def test_no_shared_stop_shape_goes_for_a_refused_leg(monkeypatch, stop):
    monkeypatch.setattr(flow.NodeExecutor, "_resolve_lot_size", lambda *a: 65)
    sent, message = _shared(monkeypatch, stop)
    assert ("BUY", PE) not in sent
    assert f"BUY stop on {PE} not sent" in message


def test_a_chain_of_stops_with_no_entry_goes_on_after_a_refused_one(monkeypatch):
    sent = _book(monkeypatch, lambda action, symbol: symbol == CE, _short(CE, PE))
    _flow([_stop("c", CE), _stop("p", PE)], [("s", "c"), ("c", "p")])
    assert sent.count(("BUY", PE)) == 1


@pytest.mark.parametrize("order", [("a", "o"), ("o", "a")])
def test_a_shared_stop_that_places_every_leg_in_the_end_records_no_failure(monkeypatch, order):
    rows = [{**LEG, **SL, "symbol": s, "action": "BUY", "pricetype": "SL-M"} for s in (CE, FAR)]
    stop = {"type": "basketOrder", "data": {"orders": rows}}
    held: list = []
    real = flow.NodeExecutor.execute_basket_order

    def entry_shows(self, data):  # a position shows once its entry has run
        result = real(self, data)
        held.extend(_short(*(o["symbol"] for o in data["orders"] if o["action"] == "SELL")))
        return result

    sent = _book(monkeypatch, lambda action, symbol: False, held)
    monkeypatch.setattr(flow.NodeExecutor, "execute_basket_order", entry_shows)
    resting: list = []
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: resting)
    fake = place.import_broker_module("zerodha")
    accept = fake.place_order_api

    def rests(data, auth):
        response = accept(data, auth)
        if data["action"] == "BUY":
            resting.append({**LEG, **data, "orderid": response[2], "order_status": "open"})
        return response

    fake.place_order_api = rests
    message = _flow(
        [_entry("a", CE), _entry("o", FAR), {"id": "b", **stop}],
        [("s", order[0]), ("s", order[1]), ("a", "b"), ("o", "b")],
    )
    assert sent.count(("BUY", CE)) == sent.count(("BUY", FAR)) == 1
    assert message == ""


_OPT = {
    "priceType": "SL-M",
    "triggerPrice": 150,
    "underlying": "NIFTY",
    "expiryDate": "30DEC30",
    "offset": "ATM",
    "optionType": "CE",
    "action": "BUY",
}


def _option_stops(symbol):
    """The smart and option node shapes of one stop on ``symbol`` (options resolve to it)."""
    return {
        "smart": {"type": "smartOrder", "data": {**LEG, **SL, "symbol": symbol, "action": "BUY"}},
        "options": {"type": "optionsOrder", "data": {**_OPT, "quantity": 2}},
        "multi": {
            "type": "optionsMultiOrder",
            "data": {
                "strategy": "custom",
                "underlying": "NIFTY",
                "expiryDate": "30DEC30",
                "legs": [{**_OPT, "quantity": 2}],
            },
        },
    }


def _resolves_to(monkeypatch, symbol):
    monkeypatch.setattr(flow.NodeExecutor, "_resolve_lot_size", lambda *a: 65)
    for module in ("option_symbol_service", "options_multiorder_service"):
        monkeypatch.setattr(
            f"services.{module}.get_option_symbol",
            lambda **k: (True, {"status": "success", "symbol": symbol, "exchange": "NFO"}, 200),
        )


@pytest.mark.parametrize("shape", ["smart", "options", "multi"])
def test_a_smart_or_option_stop_behind_a_failed_node_runs_for_the_fill(monkeypatch, shape):
    _resolves_to(monkeypatch, CE)
    stops, message = _run(monkeypatch, 130, [{"id": "c", **_option_stops(CE)[shape]}])
    assert stops == [("BUY", CE, 130, "SL-M")]
    assert f"BUY stop placed for 130 {CE}" in message
    assert "not run" not in message


@pytest.mark.parametrize("shape", ["smart", "options", "multi"])
@pytest.mark.parametrize(
    "symbol, held", [(PE, None), (CE, [])], ids=["refused leg", "nothing open"]
)
def test_a_smart_or_option_stop_never_opens_a_position(monkeypatch, shape, symbol, held):
    _resolves_to(monkeypatch, symbol)
    later = [{"id": "c", **_option_stops(symbol)[shape]}]
    stops, message = _run(monkeypatch, 130, later, positions=held)
    assert stops == []
    assert f"stop on {symbol} not sent" in message


def test_an_option_stop_with_an_unknown_contract_is_not_sent(monkeypatch):
    _resolves_to(monkeypatch, CE)
    monkeypatch.setattr(
        "services.option_symbol_service.get_option_symbol",
        lambda **k: (False, {"status": "error", "message": "no quote"}, 500),
    )
    stops, message = _run(monkeypatch, 130, [{"id": "c", **_option_stops(CE)["options"]}])
    assert stops == []
    assert "contract is unknown (no quote)" in message


def test_a_smart_stop_with_no_quantity_is_named_and_not_sent(monkeypatch):
    node = {"id": "c", **_option_stops(CE)["smart"]}
    node["data"] = {**node["data"], "quantity": 0, "positionSize": 130}
    stops, message = _run(monkeypatch, 130, [node])
    assert stops == []
    assert f"BUY stop on {CE} not sent: it asks for no quantity" in message
