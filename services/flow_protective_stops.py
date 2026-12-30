"""Fork (Trade D816): the stops behind a part-placed Flow order node still run (fork sidecar).

A failed order node stops its branch, which left the accepted legs of a part-placed basket with
none of the stops wired after it. Only the SL and SL-M orders later in that branch run here, and
only against what the failed node's orders are shown to have FILLED: never the requested
quantity, never for an unfilled or unread fill, and only through the reduce-only proof, so a stop
can never open or enlarge a position. No entry is sent again and no other order node runs.

A refused stop node gets the same pass for what the run's entries filled, so the stops wired after
it are not lost with it. A stop node the run can reach without one of the entries wired before it
sends only through the reduce-only proof: that entry may refuse, or not yet have sent, its leg.
"""

import copy
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from database.settings_db import analyze_mode_pinned
from services.flow_openalgo_client import FlowOpenAlgoClient, _may_be_sent
from utils.logging import get_logger
from utils.order_outcome import FILL_WAITS_S

logger = get_logger(__name__)

#: order nodes that send an entry, so a failed one may still have filled something
_SENDS_ORDERS = frozenset(
    {"placeOrder", "smartOrder", "optionsOrder", "optionsMultiOrder", "basketOrder", "splitOrder"}
)
#: nodes a stop may stand in: their orders pass through :class:`_StopsOnly`
_STOP_NODES = {
    "placeOrder": "execute_place_order",
    "basketOrder": "execute_basket_order",
    "splitOrder": "execute_split_order",
}
_ORDER_NODES = _SENDS_ORDERS | {"modifyOrder", "cancelOrder", "cancelAllOrders", "closePositions"}
#: value nodes a stop's price may be built from; they send nothing
_VALUE_NODES = {
    "variable": "execute_variable",
    "mathExpression": "execute_math_expression",
    "getQuote": "execute_get_quote",
}
_TRIGGERS = ("start", "webhookTrigger", "priceAlert", "orderUpdateTrigger")
_OPPOSITE = {"BUY": "SELL", "SELL": "BUY"}
_FINISHED = ("complete", "rejected", "cancelled")


def _size(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if 0 < number < float("inf") else 0.0


def _qty(number: float) -> int | float:
    return int(number) if number == int(number) else number


def _later_nodes(
    node_id: str, nodes: dict, edge_map: dict, branching: tuple[str, ...]
) -> tuple[list, list]:
    """``(reachable, behind_a_condition)``, nearest first. A condition is not evaluated here, so
    nothing past one runs."""
    reachable: list[dict] = []
    behind: list[dict] = []
    seen = {node_id}
    queue = [(node_id, False)]
    while queue:
        current, conditional = queue.pop(0)
        for edge in edge_map.get(current, []):
            node = nodes.get(str(edge.get("target")))
            if node is None or node["id"] in seen:
                continue
            seen.add(node["id"])
            past = conditional or node.get("type") in branching
            (behind if past else reachable).append(node)
            queue.append((node["id"], past))
    return reachable, behind


def _reach(starts: list[str], edge_map: dict, without: str | None = None) -> set[str]:
    seen: set[str] = set()
    queue = [s for s in starts if s != without]
    while queue:
        current = queue.pop()
        if current not in seen:
            seen.add(current)
            queue += [
                t for e in edge_map.get(current, []) if (t := str(e.get("target"))) != without
            ]
    return seen


def _around_an_entry(node_id: str, nodes: list, edge_map: dict) -> bool:
    """Whether the run can reach ``node_id`` without one of the order nodes wired before it."""
    targets = {str(e.get("target")) for edges in edge_map.values() for e in edges}
    roots = [n["id"] for n in nodes if n.get("type") in _TRIGGERS] or [
        n["id"] for n in nodes if n["id"] not in targets
    ]
    run = _reach(roots, edge_map)
    return any(
        n.get("type") in _SENDS_ORDERS
        and n["id"] != node_id
        and n["id"] in run
        and node_id in _reach([n["id"]], edge_map)
        and node_id in _reach(roots, edge_map, without=n["id"])
        for n in nodes
    )


def _is_stop(node: dict, context: Any) -> bool:
    """Whether every order the node asks for is an SL or SL-M."""
    data = node.get("data", {})
    common = data.get("priceType", "MARKET")
    rows = data.get("orders")
    kinds = (
        [r.get("pricetype") or r.get("priceType") or common for r in rows if isinstance(r, dict)]
        if isinstance(rows, list)
        else [common]
    )
    return bool(kinds) and all(
        str(context.resolve_raw(k) if isinstance(k, str) else k).upper() in ("SL", "SL-M")
        for k in kinds
    )


def note_entry(node: dict, result: Any, context: Any) -> None:
    """Keep an accepted entry's order ids: a later stop that is refused reads their fills."""
    if node.get("type") in _SENDS_ORDERS and isinstance(result, dict):
        if not _is_stop(node, context):
            context.entry_orders += _order_ids(result)[0]


def _order_ids(result: dict) -> tuple[list[str], list[str]]:
    """``(order ids, legs sent with no clear answer and no id)`` of a failed send."""
    ids, lost = [], []
    top = result.get("results") or [result]
    for row in [r for leg in top for r in leg.get("split_results") or [leg]]:
        found = row.get("orderids") or ([row["orderid"]] if row.get("orderid") else [])
        ids += [str(i) for i in found if i]
        if row.get("outcome_unknown") and not found:
            size = f" x{row['quantity']}" if row.get("quantity") else ""
            lost.append(f"{row.get('symbol') or result.get('symbol') or 'an order'}{size}")
    return list(dict.fromkeys(ids)), lost


def _read_order(client: FlowOpenAlgoClient, order_id: str) -> dict:
    """The order's book row once finished, else the last one read, {} when never read."""
    row: dict = {}
    for pause in FILL_WAITS_S:
        time.sleep(pause)
        try:
            with analyze_mode_pinned(client.analyze):
                answer = client.get_order_status(order_id=order_id)
            if answer.get("status") == "success":
                row = answer.get("data") or row
        except Exception:
            logger.exception("Order status not read for a protective stop")
        if str(row.get("order_status", "")).lower() in _FINISHED:
            break
    return row


def _fills(client: FlowOpenAlgoClient, ids: list[str]) -> tuple[dict, list[str]]:
    """``({(symbol, exchange, product, entry side): filled}, notes on what is not filled)``."""
    fills: dict = {}
    notes = []
    for order_id in ids:
        row = _read_order(client, order_id)
        status = str(row.get("order_status", "")).lower()
        symbol = str(row.get("symbol") or "").upper()
        asked, done = _size(row.get("quantity")), _size(row.get("filled_quantity"))
        if status == "complete":
            filled = min(done, asked) if done else asked
        else:
            filled = min(done, asked)
        key = (
            symbol,
            str(row.get("exchange") or "").upper(),
            str(row.get("product") or "").upper(),
            str(row.get("action") or "").upper(),
        )
        name = f"order {order_id}" + (f" ({symbol})" if symbol else "")
        if status == "rejected":
            continue
        if not all(key) or not asked or (not filled and row.get("filled_quantity") in (None, "")):
            notes.append(f"{name}: fill UNKNOWN, no stop placed for it; check the position")
            continue
        if filled:
            fills[key] = fills.get(key, 0.0) + filled
        if filled < asked and status != "cancelled":
            notes.append(
                f"{name}: {_qty(filled)} of {_qty(asked)} filled; the unfilled part has no stop, "
                "even if it fills later"
            )
    return fills, notes


class _StopsOnly:
    """Stands in for the run's client while a later node runs: only a stop on a filled leg of the
    failed node goes out, sized to that fill and proven to reduce the position."""

    def __init__(self, client: FlowOpenAlgoClient, fills: dict):
        self.client = client
        self.fills = fills
        self.sent: set[tuple] = set()  # (symbol, exchange, product, action) a stop went for
        self.notes: list[str] = []

    def __getattr__(self, name: str) -> Any:  # value nodes read through the real client
        if name.startswith("get_"):
            return getattr(self.client, name)
        raise AttributeError(name)

    def _refuse(self, note: str) -> dict:
        self.notes.append(note)
        return {"status": "error", "error": note}

    def place_order(self, **asked: Any) -> dict:
        """The client's ``place_order``, keyword arguments as the node methods pass them."""
        from database.auth_db import verify_api_key
        from services.reduce_only_service import hedge_uncovered_by, send_reduce_only

        symbol, action = asked["symbol"], asked["action"]
        exchange, quantity = asked["exchange"], asked["quantity"]
        price_type = asked.get("price_type", "MARKET")
        product_type = asked.get("product_type", "MIS")
        price, trigger_price = asked.get("price", 0), asked.get("trigger_price", 0)
        strategy = asked.get("strategy", "flow_workflow")
        symbol, action = str(symbol).upper(), str(action).upper()
        exchange, product = str(exchange).upper(), str(product_type).upper()
        if str(price_type).upper() not in ("SL", "SL-M"):
            return self._refuse(f"{action} {symbol}: not a stop order, not sent")
        key = (symbol, exchange, product, _OPPOSITE.get(action, ""))
        size = min(_size(quantity), self.fills.get(key, 0.0))
        if not size:
            return self._refuse(f"{action} stop on {symbol} not sent: nothing filled to protect")
        api_key = self.client.api_key
        if action == "SELL":
            held = hedge_uncovered_by(
                symbol, exchange, product, api_key, None, None, bool(self.client.analyze)
            )
            if held:
                return self._refuse(f"SELL stop on {symbol} not sent: it covers a short you hold")
        order = {
            "symbol": symbol,
            "exchange": exchange,
            "action": action,
            "quantity": _qty(size),
            "product": product,
            "pricetype": str(price_type).upper(),
        }
        answer: dict = {}

        def send(_analyze: bool) -> tuple[bool, dict, int]:
            answer.update(
                self.client.place_order(
                    symbol=symbol,
                    exchange=exchange,
                    action=action,
                    quantity=_qty(size),
                    price_type=price_type,
                    product_type=product,
                    price=price,
                    trigger_price=trigger_price,
                    strategy=strategy,
                )
            )
            return answer.get("status") == "success", answer, answer.get("code") or 200

        for pause in FILL_WAITS_S:  # the position book may trail the fill; a refusal sent nothing
            time.sleep(pause)
            try:
                refused, _result = send_reduce_only(
                    [order],
                    verify_api_key(api_key),
                    api_key,
                    "",
                    "",
                    send,
                    market_only=False,
                    expected=self.client.analyze,
                )
            except Exception:
                logger.exception("Protective stop send failed")
                self.sent.add((symbol, exchange, product, action))
                self.fills[key] -= size
                return self._refuse(
                    f"{action} stop {_qty(size)} {symbol}: no clear answer, check the order book"
                )
            if not refused:
                break
        if refused:
            return self._refuse(f"{action} stop on {symbol} not sent: {refused}")
        if _may_be_sent(answer):  # never a second stop for the same fill
            self.sent.add((symbol, exchange, product, action))
            self.fills[key] -= size
        if answer.get("status") != "success":
            why = answer.get("error") or answer.get("message") or "no reason"
            return self._refuse(f"{action} stop {_qty(size)} {symbol} failed ({why})")
        state = (
            f"placed for {_qty(size)} {symbol} (order {answer['orderid']})"
            if answer.get("orderid")
            else f"for {_qty(size)} {symbol} is NOT confirmed at the broker (no order id, it may "
            "be waiting for your approval in the Action Center)"
        )
        self.notes.append(f"{action} stop {state}")
        return answer

    def split_order(self, *, split_size: int = 0, **order: Any) -> dict:
        # one order: the reduce-only proof slices an exit above the freeze quantity itself
        return self.place_order(**order)

    def basket_order(self, orders: list[dict], strategy: str = "flow_workflow") -> dict:
        results = [
            self.place_order(
                symbol=o["symbol"],
                exchange=o["exchange"],
                action=o["action"],
                quantity=o["quantity"],
                price_type=o["pricetype"],
                product_type=o["product"],
                price=o["price"],
                trigger_price=o["triggerprice"],
                strategy=strategy,
            )
            for o in orders
        ]
        ok = all(r.get("status") == "success" for r in results)
        return {"status": "success" if ok else "error", "results": results}


class _NotAgain:
    """The run's client for a stop node shared by entries, or that already stopped some legs after
    a failure: those legs are not sent twice, and its other stops go only through the reduce-only
    proof, since a refused entry's unfilled legs may be in them."""

    def __init__(self, executor: Any, sent: set):
        self.client = executor.client
        self.log = executor.log
        self.sent = sent

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def _send(self, method: str, order: dict) -> dict:
        key = tuple(
            str(v).upper()
            for v in (
                order["symbol"],
                order["exchange"],
                order.get("product_type", "MIS"),
                order["action"],
            )
        )
        if key in self.sent:
            note = (
                f"{key[3]} stop on {key[0]} not sent again: one was placed after a failed order "
                "node; check its size covers the position"
            )
            self.log(note, "error")
            return {"status": "success", "message": note}
        if str(order.get("price_type", "")).upper() not in ("SL", "SL-M"):
            return getattr(self.client, method)(**order)
        proof = _StopsOnly(self.client, {(*key[:3], _OPPOSITE.get(key[3], "")): float("inf")})
        return getattr(proof, method)(**order)

    def place_order(self, **order: Any) -> dict:
        return self._send("place_order", order)

    def split_order(self, **order: Any) -> dict:
        return self._send("split_order", order)

    def basket_order(self, orders: list[dict], strategy: str = "flow_workflow") -> dict:
        if any(o["pricetype"] not in ("SL", "SL-M") for o in orders):
            left = [
                o
                for o in orders
                if (
                    str(o["symbol"]).upper(),
                    str(o["exchange"]).upper(),
                    str(o["product"]).upper(),
                    str(o["action"]).upper(),
                )
                not in self.sent
            ]
            return self.client.basket_order(left, strategy=strategy)
        results = [
            self.place_order(
                symbol=o["symbol"],
                exchange=o["exchange"],
                action=o["action"],
                quantity=o["quantity"],
                price_type=o["pricetype"],
                product_type=o["product"],
                price=o["price"],
                trigger_price=o["triggerprice"],
                strategy=strategy,
            )
            for o in orders
        ]
        why = "; ".join(str(r.get("error")) for r in results if r.get("status") != "success")
        if why:
            return {"status": "error", "error": why, "results": results}
        return {"status": "success", "results": results}


@contextmanager
def no_resend(
    executor: Any, context: Any, node_id: str, nodes: list, edge_map: dict
) -> Iterator[None]:
    """Run one stop-capable order node: legs already stopped are not repeated, and a node the run
    reaches around an entry sends its stops through the reduce-only proof."""
    client = executor.client
    sent = context.sent_stops.get(node_id, set())
    if sent or _around_an_entry(node_id, nodes, edge_map):
        executor.client = _NotAgain(executor, sent)
    try:
        yield
    finally:
        executor.client = client


def _run_node(later: dict, gate: _StopsOnly, executor: Any, context: Any) -> list[str]:
    """Run one later node as a stop or value node; what was not run, in words."""
    kind, data = str(later.get("type")), later.get("data", {})
    name = f"later {kind} node {later['id']}"
    method = _VALUE_NODES.get(kind) or (_STOP_NODES.get(kind) if gate.fills else None)
    if method is None:
        return [f"{name} not run"] if kind in _ORDER_NODES else []
    unresolved = executor.unresolved_order_fields(data) if kind in _STOP_NODES else []
    if unresolved:
        return [f"{name} not run: unresolved {unresolved}"]
    notes = []
    gate.sent = set()
    client, executor.client = executor.client, gate
    try:
        outcome = getattr(executor, method)(data)
        failed = kind in _STOP_NODES and outcome.get("status") == "error"
        if failed and not outcome.get("results"):
            why = outcome.get("message") or outcome.get("error")
            if why not in gate.notes:
                notes.append(f"{name} not run: {why}")
    except Exception as exc:  # noqa: BLE001 - one bad node must not cost the next stop
        logger.exception("Protective node failed")
        notes.append(f"{name} failed: {exc}")
    finally:
        executor.client = client
    if gate.sent:
        context.sent_stops.setdefault(later["id"], set()).update(gate.sent)
    return notes


def run_later_stops(
    node: dict, result: dict, graph: tuple[list, dict, tuple], executor: Any, context: Any
) -> str:
    """Run the stops behind the failed order node ``node``. ``graph`` is ``(nodes, edge_map,
    branching node types)``. Returns what to tell the user, "" when there is nothing to say."""
    if node.get("type") not in _SENDS_ORDERS:
        return ""
    nodes, edge_map, branching = graph
    reachable, behind = _later_nodes(node["id"], {n["id"]: n for n in nodes}, edge_map, branching)
    if not any(n.get("type") in _ORDER_NODES for n in reachable + behind):
        return ""
    ids, lost = _order_ids(result)
    stop_failed = _is_stop(node, context)  # then the entries' fills are what still needs stops
    if stop_failed:
        fills, notes = _fills(executor.client, context.entry_orders)
        for key, filled in _fills(executor.client, ids)[0].items():  # its own stops rest unfilled
            fills[key] = fills.get(key, 0.0) + filled
        if not context.entry_orders and not fills:
            return "No later stop was placed: this run shows no filled entry; check the position."
    elif not ids and not lost:
        if not _may_be_sent(result):
            return ""
        return "No later stop was placed: whether this order filled is unknown; check the position."
    else:
        fills, notes = _fills(executor.client, ids)
        notes += [f"{leg}: no clear answer, fill UNKNOWN, no stop placed for it" for leg in lost]
    gate = _StopsOnly(executor.client, fills)
    before = copy.deepcopy(context.variables)
    counted: set[str] = set()  # what value nodes wrote here; their own branch writes them again
    for later in reachable:
        start = dict(context.variables)
        notes += _run_node(later, gate, executor, context)
        if later.get("type") in _VALUE_NODES:
            counted |= {k for k, v in context.variables.items() if start.get(k, ...) is not v}
    for name in counted:
        if name in before:
            context.variables[name] = before[name]
        else:
            del context.variables[name]
    notes += [
        f"later {n.get('type')} node {n['id']} not run: it is behind a condition"
        for n in behind
        if n.get("type") in _ORDER_NODES
    ]
    notes = gate.notes + notes
    if not stop_failed:  # else earlier stops of the run may cover what is left
        notes += [
            f"{_qty(left)} {symbol} filled ({side}) has NO stop"
            for (symbol, _, _, side), left in gate.fills.items()
            if left > 0
        ]
    return "Protective stops only: " + "; ".join(notes) + "." if notes else ""
