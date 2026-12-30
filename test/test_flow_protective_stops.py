"""A part-placed Flow node: the stops wired after it run for what filled, and nothing else (D816)."""

from types import SimpleNamespace

import pytest
from test_flow_partial_legs import CE, PE, _fake_broker

import services.flow_executor_service as flow
import services.place_order_service as place
import services.reduce_only_service as reduce_only
import services.split_order_service as split
from services.flow_openalgo_client import FlowOpenAlgoClient
from services.flow_protective_stops import note_entry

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


def _two_entries(monkeypatch, held, fail_first_stop=False):
    """Entries a [CE] and o [CE] share a stop for CE; the broker may refuse the first stop."""
    stops: list = []

    def refused(action, symbol):
        stops.append(action)
        return fail_first_stop and action == "BUY" and stops.count("BUY") == 1

    sent = _book(monkeypatch, refused, held)
    resting: list = []
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: resting)
    fake = place.import_broker_module("zerodha")
    accept = fake.place_order_api

    def rests(data, auth):
        response = accept(data, auth)
        if data["action"] == "BUY" and response[2]:
            resting.append({**LEG, **data, "orderid": response[2], "order_status": "open"})
        return response

    fake.place_order_api = rests
    stop = {"id": "b", "type": "basketOrder", "data": {"orders": [{**LEG, **SL, "symbol": CE}]}}
    stop["data"]["orders"][0].update(action="BUY", pricetype="SL-M")
    message = _flow(
        [_entry("a", CE), _entry("o", CE), stop],
        [("s", "a"), ("s", "o"), ("a", "b"), ("o", "b")],
    )
    return sent, message


def test_a_refusal_behind_an_accepted_entry_is_not_erased_by_a_later_visit(monkeypatch):
    sent, message = _two_entries(
        monkeypatch, [{**LEG, "symbol": CE, "quantity": -260}], fail_first_stop=True
    )
    assert sent.count(("BUY", CE)) == 2
    assert "RMS" in message


def test_one_resting_exit_does_not_pass_for_two_entries(monkeypatch):
    """The position book shows only the first entry at the second visit."""
    sent, message = _two_entries(monkeypatch, _short(CE))
    assert sent.count(("BUY", CE)) == 1
    assert "already exiting" in message


def test_an_entry_that_cannot_be_read_is_not_taken_as_unfilled(monkeypatch):
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE))

    def order_row(self, order_id):
        if order_id != "O1":
            raise OSError("status not read")
        data = {**LEG, "symbol": CE, "action": "SELL", "order_status": "rejected"}
        return {"status": "success", "data": {**data, "filled_quantity": 0}}

    monkeypatch.setattr(FlowOpenAlgoClient, "get_order_status", order_row)
    _flow(
        [_entry("a", CE), _entry("o", CE), _stop("c", CE)],
        [("s", "a"), ("a", "o"), ("o", "c")],
    )
    assert sent.count(("BUY", CE)) == 1


def test_no_second_stop_behind_one_with_no_clear_answer(monkeypatch):
    """No entry in the run: the unanswered stop may rest at the broker, not yet in the book."""
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE))
    fake = place.import_broker_module("zerodha")
    accept = fake.place_order_api

    def first_lost(data, auth):
        response = accept(data, auth)
        if len(sent) == 1:
            return SimpleNamespace(status=500), {"status": "error", "message": "timeout"}, None
        return response

    fake.place_order_api = first_lost
    message = _flow([_stop("c", CE), _stop("p", CE)], [("s", "c"), ("c", "p")])
    assert sent.count(("BUY", CE)) == 1
    assert "check the order book" in message


def _lose_first_stop(monkeypatch, sent, symbol=CE):
    """The first BUY on ``symbol`` reaches the broker, but its answer is lost."""
    fake = place.import_broker_module("zerodha")
    accept, lost = fake.place_order_api, []

    def place_order_api(data, auth):
        response = accept(data, auth)
        if (data["action"], data["symbol"]) == ("BUY", symbol) and not lost:
            lost.append(1)
            raise TimeoutError("timeout")
        return response

    fake.place_order_api = place_order_api


@pytest.mark.parametrize("wires", [[("a", "c"), ("c", "p")], [("a", "c"), ("a", "p")]])
def test_no_second_stop_on_the_fill_of_an_unanswered_one(monkeypatch, wires):
    """In a run with entries, the later stop for the SAME leg cannot see the lost one."""
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE))
    _lose_first_stop(monkeypatch, sent)
    message = _flow([_entry("a", CE), _stop("c", CE), _stop("p", CE)], [("s", "a"), *wires])
    assert sent.count(("BUY", CE)) == 1
    assert "no clear answer" in message and "check the order book" in message


def test_an_unanswered_stop_does_not_cost_another_leg_or_the_unstopped_rest(monkeypatch):
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE, PE))
    _lose_first_stop(monkeypatch, sent)
    stops, real = [], FlowOpenAlgoClient.place_order

    def record(self, **order):
        if order["action"] == "BUY":
            stops.append((order["symbol"], order["quantity"]))
        return real(self, **order)

    monkeypatch.setattr(FlowOpenAlgoClient, "place_order", record)
    _flow(
        [_entry("a", CE, PE), _stop("c", CE, quantity=65), _stop("c2", CE), _stop("p", PE)],
        [("s", "a"), ("a", "c"), ("c", "c2"), ("c2", "p")],
    )
    assert stops == [(CE, 65), (CE, 65), (PE, 130)]


@pytest.mark.parametrize("kind", ["basketOrder", "smartOrder"])
def test_every_stop_shape_counts_as_unanswered(monkeypatch, kind):
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE))
    _lose_first_stop(monkeypatch, sent)
    monkeypatch.setattr(
        FlowOpenAlgoClient,
        "place_smart_order",
        lambda self, position_size=0, **order: self.place_order(**order),
    )
    order = {**LEG, **SL, "symbol": CE, "action": "BUY"}
    data = {"orders": [{**order, "pricetype": "SL-M"}]} if kind == "basketOrder" else order
    _flow(
        [_entry("a", CE), {"id": "c", "type": kind, "data": data}, _stop("p", CE)],
        [("s", "a"), ("a", "c"), ("a", "p")],
    )
    assert sent.count(("BUY", CE)) == 1


@pytest.mark.parametrize("kind", ["optionsMultiOrder", "optionsOrder"])
def test_a_guarded_stop_keeps_its_split_size(monkeypatch, kind):
    """The guard is on only because another entry was rejected: CE's stop still goes in slices,
    or a size above the exchange freeze quantity would be refused and leave it unstopped."""
    _book(monkeypatch, lambda action, symbol: False, _short(CE))
    fake = place.import_broker_module("zerodha")
    accept, stops = fake.place_order_api, []

    def place_order_api(data, auth):
        if data["action"] == "BUY":
            stops.append((data["symbol"], int(data["quantity"])))
        return accept(data, auth)

    fake.place_order_api = place_order_api
    for name in ("import_broker_module", "get_auth_token_broker"):
        monkeypatch.setattr(split, name, getattr(place, name))
    real = FlowOpenAlgoClient.get_order_status

    def order_row(self, order_id):
        answer = real(self, order_id)
        if answer["data"]["symbol"] == PE:
            answer["data"].update(order_status="rejected", filled_quantity=0)
        return answer

    monkeypatch.setattr(FlowOpenAlgoClient, "get_order_status", order_row)
    found = (True, {"status": "success", "symbol": CE, "exchange": "NFO"}, 200)
    for module in (
        "option_symbol_service",
        "options_multiorder_service",
        "place_options_order_service",
    ):
        monkeypatch.setattr(f"services.{module}.get_option_symbol", lambda **k: found)
    monkeypatch.setattr(flow.NodeExecutor, "_resolve_lot_size", lambda *a: 65)
    leg = {**SL, "offset": "ATM", "optionType": "CE", "action": "BUY", "quantity": 2}
    contract = {"underlying": "NIFTY", "expiryDate": "30DEC30", "splitSize": 65}
    data = (
        {**contract, "strategy": "custom", "legs": [{**leg, "splitSize": 65}]}
        if kind == "optionsMultiOrder"
        else {**contract, **leg}
    )
    _flow(
        [_entry("a", CE), _entry("o", PE), {"id": "b", "type": kind, "data": data}],
        [("s", "a"), ("a", "o"), ("o", "b")],
    )
    assert stops == [(CE, 65), (CE, 65)]


def test_no_second_stop_later_in_a_chain_with_no_entry(monkeypatch):
    """The stops run after a refused one must not repeat an unanswered one of the run."""
    sent = _book(monkeypatch, lambda action, symbol: False, _short(CE))
    _lose_first_stop(monkeypatch, sent)
    _flow(
        [_stop("c", CE), _stop("b", CE), _stop("p", CE)],
        [("s", "c"), ("s", "b"), ("b", "p")],
    )
    assert sent.count(("BUY", CE)) == 1


def test_stops_after_an_unanswered_one_never_add_up_past_the_entry(monkeypatch):
    _book(monkeypatch, lambda action, symbol: False, _short(CE))
    resting: list = []
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: resting)
    fake = place.import_broker_module("zerodha")
    accept, stops = fake.place_order_api, []

    def rests(data, auth):
        response = accept(data, auth)
        if data["action"] != "BUY":
            return response
        stops.append(int(data["quantity"]))
        if len(stops) == 1:  # at the broker, in no book, its answer lost
            raise TimeoutError("timeout")
        resting.append({**LEG, **data, "orderid": response[2], "order_status": "open"})
        return response

    fake.place_order_api = rests
    _flow(
        [_entry("a", CE), *(_stop(n, CE, quantity=65) for n in ("c", "d", "p"))],
        [("s", "a"), ("a", "c"), ("a", "d"), ("a", "p")],
    )
    assert stops == [65, 65]


def test_an_unanswered_multi_stop_blocks_only_its_own_side(monkeypatch):
    far_long = [{**LEG, "symbol": FAR, "quantity": 130}]
    sent = _book(monkeypatch, lambda action, symbol: False, far_long)
    monkeypatch.setattr(
        FlowOpenAlgoClient,
        "options_multi_order",
        lambda self, **order: {"status": "error", "error": "timeout", "code": 500},
    )
    leg = {**SL, "offset": "ATM", "optionType": "CE", "action": "BUY", "quantity": 2}
    data = {"underlying": "NIFTY", "expiryDate": "30DEC30", "strategy": "custom", "legs": [leg]}
    monkeypatch.setattr(flow.NodeExecutor, "_resolve_lot_size", lambda *a: 65)
    _flow(
        [{"id": "m", "type": "optionsMultiOrder", "data": data}, _stop("p", FAR, action="SELL")],
        [("s", "m"), ("s", "p")],
    )
    assert sent.count(("SELL", FAR)) == 1


def test_stale_legs_do_not_make_a_generated_strategy_a_stop():
    node = {
        "id": "m",
        "type": "optionsMultiOrder",
        "data": {"strategy": "straddle", "legs": [{"priceType": "SL-M"}]},
    }
    context = flow.WorkflowContext()
    note_entry(node, {"status": "success", "results": [{"orderid": "7"}]}, context)
    assert context.entry_orders == ["7"]


def _alerts(monkeypatch):
    from services import flow_protective_stops as stops
    from services import unprotected_alert as alert

    sent = []
    monkeypatch.setattr(alert.bus, "publish", sent.append)
    monkeypatch.setattr(stops, "verify_api_key", lambda key: "trader")
    monkeypatch.setattr(alert, "_told", set())
    return sent


def test_a_refused_stop_is_told_to_the_trader(monkeypatch):
    from services import flow_protective_stops as stops

    sent = _alerts(monkeypatch)
    errors = [{"node": "c", "message": f"BUY stop on {CE} not sent: unread", "unprotected": True}]
    for _ in range(2):  # the same failure is said once a day
        stops.tell_owner_unprotected(FlowOpenAlgoClient("k"), 7, "Strangle", errors)
    (event,) = sent
    assert event.username == "trader" and event.bot == "Strangle" and event.kind == "failed"
    assert CE in event.text


def test_another_failure_rings_nobody(monkeypatch):
    from services import flow_protective_stops as stops

    sent = _alerts(monkeypatch)
    stops.tell_owner_unprotected(None, 7, "Strangle", [{"node": "a", "message": "entry refused"}])
    assert sent == []


@pytest.mark.parametrize("kind", ["stop", "close", "entry_with_stop"])
def test_a_failed_stop_or_close_node_is_marked_for_the_alert(monkeypatch, kind):
    _book(monkeypatch, lambda action, symbol: action == "BUY", _short(CE))
    monkeypatch.setattr(
        FlowOpenAlgoClient,
        "close_all_positions",
        lambda self: {"status": "error", "message": "positions unread"},
    )
    nodes, wires = {
        "stop": ([_stop("c", CE)], [("s", "c")]),
        "close": ([{"id": "c", "type": "closePositions", "data": {}}], [("s", "c")]),
        "entry_with_stop": ([_entry("a", CE), _stop("c", CE)], [("s", "a"), ("a", "c")]),
    }[kind]
    edge_map: dict[str, list[dict]] = {}
    for source, target in wires:
        edge_map.setdefault(source, []).append({"source": source, "target": target})
    executor = flow.NodeExecutor(FlowOpenAlgoClient("k"), flow.WorkflowContext(), [])
    nodes = [{"id": "s", "type": "start", "data": {}}, *nodes]
    flow.execute_node_chain("s", nodes, edge_map, {}, executor, executor.context, {})
    assert any(e.get("unprotected") for e in executor.errors), executor.errors
