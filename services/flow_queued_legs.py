"""Fork (Trade D851): a Semi-Auto run never leaves a short to approve without its hedge (fork sidecar).

An order held for Semi-Auto approval ends its branch: it is not placed. The entry legs wired
after it are still queued, so Approve All can order them (D714). Nothing else runs: no alert,
stop, exit, close or wait, and nothing past a condition. A leg is sent only while the account
still reads Semi-Auto, so this walk can never place an order.

Every derivative SELL entry is held back (:class:`ShortHold`) and queued only at the end of
the run, and only if every order node that could buy its hedge was queued too. Otherwise
nothing sold is queued, and neither is a sell whose queued hedge was rejected meanwhile (D855). A SELL that the position book shows is a reduce-only exit is not held.
"""

import json
from typing import Any

from services.basket_order_service import _DERIVATIVE_EXCHANGES
from services.flow_protective_stops import (
    _OPPOSITE,
    _SENDS_ORDERS,
    _STOP_NODES,
    _VALUE_NODES,
    _is_stop,
    _is_stop_order,
    _later_nodes,
    _leg_rows,
    _option_as_plain,
    _reach,
    _size,
)
from utils.logging import get_logger

logger = get_logger(__name__)

#: nodes a later leg's fields may be built from; they send nothing
_READ_NODES = _VALUE_NODES | {
    "symbol": "execute_symbol",
    "optionSymbol": "execute_option_symbol",
    "expiry": "execute_expiry",
}


def is_queued(result: dict) -> list[str]:
    """The pending order ids of an answer that waits for approval, [] for any other."""
    rows = [result, *(result.get("results") or [])]
    return [str(r.get("pending_order_id", "?")) for r in rows if r.get("mode") == "semi_auto"]


def _leg(order: dict, common: dict) -> tuple[tuple, str]:
    """``(contract, side)`` of one order, or of one leg of a multi-leg order."""
    contract: tuple
    if order.get("symbol"):
        contract = (order["symbol"], order.get("exchange"))
    else:
        contract = (
            order.get("underlying") or common.get("underlying"),
            order.get("expiry_date") or common.get("expiry_date"),
            order.get("strike") or order.get("offset"),
            order.get("option_type"),
        )
    return tuple(str(part).upper() for part in contract), str(order.get("action", "")).upper()


def _resolved(client: Any, method: str, order: dict) -> list[dict | None]:
    """Each leg of a send with its contract's symbol, None where it cannot be told."""
    if method == "basket_order":
        return list(order["orders"])
    try:
        if method == "options_multi_order":
            rows = _leg_rows(client, order, order["legs"])
        elif method == "options_order":
            rows = [_option_as_plain(client, order)]
        else:
            rows = [order]
    except Exception:
        logger.exception("Could not resolve a queued leg's contract")
        rows = [{}] * len(order.get("legs") or [order])
    return [row if row.get("symbol") else None for row in rows]


def queued_legs(client: Any, method: str, order: dict) -> set[tuple[tuple, str]]:
    """Every ``(contract, side)`` a send asked for, by its leg and by its resolved symbol."""
    rows = order.get("orders") or order.get("legs") or [order]
    found = set()
    for row, resolved in zip(rows, _resolved(client, method, order), strict=False):
        contract, side = _leg(row, order)
        found.add((contract, side))
        if resolved:
            found.add((_leg(resolved, {})[0], side))
        elif method.startswith("options"):
            found.add((("?",), side))  # an unknown contract: any derivative may be it
    return found


def _is_exit(client: Any, row: dict, sold: dict) -> bool:
    """Whether the position book shows this SELL only reduces a long that covers no short."""
    from database.auth_db import get_auth_token_broker, verify_api_key
    from services.reduce_only_service import _held, _positions, _text, hedge_uncovered_by

    try:
        verify_api_key(client.api_key)
        auth_token, broker = get_auth_token_broker(client.api_key)
        symbol, exchange = _text(row["symbol"]), _text(row["exchange"])
        product = _text(row.get("product") or row.get("product_type") or "MIS")
        rows = _positions(client.api_key, auth_token, broker, bool(client.analyze))
        leg = (symbol, exchange, product)
        asked = sold.get(leg, 0.0) + _size(row.get("quantity"))  # with the run's earlier exits
        if not _size(row.get("quantity")) or asked > _held(rows, *leg):
            return False
        if float(row.get("position_size") or 0) < 0:  # a smart order ending short
            return False
        if hedge_uncovered_by(*leg, client.api_key, auth_token, broker, bool(client.analyze)):
            return False
        sold[leg] = asked
        return True
    except Exception:
        logger.exception("Could not prove a sell is an exit")
        return False


class ShortHold:
    """The run's client: a derivative SELL entry of a Semi-Auto account waits for
    :func:`queue_held_shorts`; everything else goes straight through."""

    def __init__(self, client: Any, context: Any):
        self.client = client
        self.context = context

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def _sells_short(self, method: str, order: dict) -> bool:
        rows = order.get("orders") or order.get("legs") or [order]
        sells = [
            (row, resolved)
            for row, resolved in zip(rows, _resolved(self.client, method, order), strict=False)
            if str(row.get("action", "")).upper() == "SELL"
            and not _is_stop_order(row)
            and str(row.get("position_size", "")) != "0"  # flatten
        ]
        return any(
            resolved is None
            or (
                str(resolved.get("exchange", "")).upper() in _DERIVATIVE_EXCHANGES
                and not _is_exit(self.client, {**row, **resolved}, self.context.exit_sold)
            )
            for row, resolved in sells
        )

    def _send(self, method: str, order: dict) -> dict:
        from database.order_mode import OrderMode
        from services.order_router_service import order_mode_for_api_key

        node = self.context.current_node
        rows = order.get("orders") or order.get("legs") or [order]
        if (
            any(str(row.get("action", "")).upper() == "SELL" for row in rows)
            and order_mode_for_api_key(self.client.api_key) is OrderMode.SEMI_AUTO
            and self._sells_short(method, order)
        ):
            self.context.held_shorts.append((node, method, order))
            self.client.last_send = (method, order)
            return {"status": "success", "mode": "semi_auto", "pending_order_id": "held"}
        result = getattr(self.client, method)(**order)
        if is_queued(result):
            self.context.settled_nodes.add(node)
        return result

    def place_order(self, **order: Any) -> dict:
        return self._send("place_order", order)

    def place_smart_order(self, **order: Any) -> dict:
        return self._send("place_smart_order", order)

    def options_order(self, **order: Any) -> dict:
        return self._send("options_order", order)

    def options_multi_order(self, **order: Any) -> dict:
        return self._send("options_multi_order", order)

    def basket_order(self, orders: list, strategy: str = "flow_workflow") -> dict:
        return self._send("basket_order", {"orders": orders, "strategy": strategy})

    def split_order(self, **order: Any) -> dict:
        return self._send("split_order", order)


def _decisions(nodes: list, edge_map: dict, run: set, branching: tuple) -> dict[str, set]:
    """The ``(condition, side)`` choices every path to each node takes."""
    kinds = {n["id"]: n.get("type") for n in nodes}
    into: dict[str, list] = {}
    for source in run:
        for edge in edge_map.get(source, []):
            handle = str(edge.get("sourceHandle") or "")
            side = {"yes": True, "true": True, "no": False, "false": False}.get(handle)
            choice = {(source, side)} if side is not None and kinds[source] in branching else set()
            into.setdefault(str(edge.get("target")), []).append((source, choice))
    found: dict[str, set] = {node_id: set() for node_id in run if node_id not in into}
    for _ in run:  # ponytail: fixpoint by passes, workflows are a handful of nodes
        for target, sources in into.items():
            paths = [found[s] | choice for s, choice in sources if s in found]
            if paths:
                found[target] = set.intersection(*paths)
    return found


def _may_buy_derivative(node: dict) -> bool:
    """Whether an order node could buy a derivative. A ``{{...}}`` field could be anything."""
    kind, data = node.get("type"), node.get("data", {})

    def buys(row: dict) -> bool:
        action = str(row.get("action") or data.get("action") or "BUY").upper()
        return action == "BUY" or "{{" in action

    def derivative(row: dict) -> bool:
        exchange = str(row.get("exchange") or data.get("exchange") or "NSE").upper()
        return exchange in _DERIVATIVE_EXCHANGES or "{{" in exchange

    if kind == "optionsOrder":
        return buys(data)
    if kind == "optionsMultiOrder":
        shape = str(data.get("strategy") or data.get("strategyType") or "custom").lower()
        if shape in ("straddle", "strangle"):
            return str(data.get("action") or "SELL").upper() != "SELL"
        if shape != "custom":
            return True
        legs = data.get("legs") or data.get("orderLegs")
        if not isinstance(legs, list):
            return True
        return any(
            str(leg.get("action") or data.get("action") or "SELL").upper() != "SELL" for leg in legs
        )
    if kind == "basketOrder":
        rows = data.get("orders")
        if isinstance(rows, list):
            return any(buys(row) and derivative(row) for row in rows if isinstance(row, dict))
        text = str(rows).upper()
        return "{{" in text or ("BUY" in text and any(x in text for x in _DERIVATIVE_EXCHANGES))
    return buys(data) and derivative(data)


def _same_contract(node: dict, held: list[tuple[str, str, dict]], nodes: dict) -> bool:
    """Whether ``node`` only buys back a contract the run is selling."""
    data = node.get("data", {})
    if node.get("type") == "optionsOrder":
        keys = ("underlying", "offset", "optionType", "expiryType", "expiryDate")
        return any(
            method == "options_order"
            and all(nodes[seller].get("data", {}).get(k) == data.get(k) for k in keys)
            for seller, method, _ in held
        )
    sold = {
        str(order.get("symbol", "")).upper()
        for _, method, order in held
        if method in ("place_order", "place_smart_order", "split_order")
    }
    return str(data.get("symbol", "")).upper() in sold - {""}


def _rejected_hedge(client: Any, context: Any, method: str, order: dict) -> str | None:
    """Trade D855: D854's rule for a sell not queued yet, counting buys lost since the run began."""
    from database.action_center_db import PendingOrder
    from services.order_router_service import verify_api_key
    from services.pending_order_hedge import lost_hedge

    raw = order.get("orders") or order.get("legs") or [order]
    legs = []
    for row, found in zip(raw, _resolved(client, method, order), strict=False):
        leg = {**row, **(found or {})}
        leg["product"] = leg.get("product") or leg.get("product_type")
        legs.append(leg)
    data = {
        "orders": legs,
        "underlying": order.get("underlying"),
        "queued_analyze": bool(client.analyze),
    }
    api_type = (
        "optionsmultiorder"  # an unresolved option has an index exchange, or none
        if method.startswith("options")
        else "smartorder"
        if method == "place_smart_order"
        else "basketorder"
    )
    # Never added to the session: id 0 is no row's.
    row = PendingOrder(id=0, api_type=api_type, created_at=context.started_at)
    row.order_data = json.dumps(data, default=str)
    return lost_hedge(row, verify_api_key(client.api_key))  # the id queue_order stores


def queue_held_shorts(
    executor: Any, context: Any, nodes: list, edge_map: dict, branching: tuple, start_id: str
) -> None:
    """Queue the held short entries, or none of them when a hedge of one is not queued."""
    from database.order_mode import OrderMode
    from services.order_router_service import order_mode_for_api_key

    held = context.held_shorts
    if not held:
        return
    by_id = {n["id"]: n for n in nodes}
    run = _reach([start_id], edge_map) & set(by_id)
    taken = _decisions(nodes, edge_map, run, branching)
    sellers = {node_id for node_id, _, _ in held}
    missing = [
        node_id
        for node_id in run
        if by_id[node_id].get("type") in _SENDS_ORDERS
        and node_id not in sellers | (context.settled_nodes - context.unsure_nodes)
        and not _is_stop(by_id[node_id], context)
        and _may_buy_derivative(by_id[node_id])
        and not _same_contract(by_id[node_id], held, by_id)
        and not all(
            any((c, not side) in taken.get(node_id, ()) for c, side in taken.get(s, ()))
            for s in sellers
        )
    ]

    def report(node_id: str, message: str) -> None:
        kind = by_id[node_id].get("type")
        executor.log(message, "error")
        executor.errors.append({"node": node_id, "type": kind, "message": message})

    client = executor.client.client
    for index, (node_id, method, order) in enumerate(held):
        why = ""
        if missing:
            why = (
                f"order node(s) {', '.join(sorted(map(str, missing)))} could be its hedge and "
                "were NOT queued"
            )
        elif order_mode_for_api_key(client.api_key) is not OrderMode.SEMI_AUTO:
            why = "the account is no longer shown in Semi-Auto"
        else:
            # ponytail: a rejection in the milliseconds between this and the insert is missed
            why = _rejected_hedge(client, context, method, order) or ""
        if not why:
            result = getattr(client, method)(**order)
            ids = is_queued(result)
            if ids:
                report(node_id, f"The sell is queued for approval now (#{', #'.join(ids)}).")
                continue
            why = str(result.get("message") or result.get("error"))
        for later, _, _ in held[index:]:
            report(
                later,
                f"Sell order NOT queued: {why}. Nothing sold by it is waiting for approval; "
                "place the whole structure together.",
            )
        return


class _EntriesOnly:
    """Stands in for the run's client while a later leg is queued: entry orders only."""

    def __init__(self, client: Any, context: Any):
        self.client = client
        self.context = context
        self.queued = context.queued_legs  # (contract, side) already waiting from this run
        self.settled = context.settled_nodes
        self.notes: list[str] = []
        self.ids: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("get_") or name in ("symbol", "optionsymbol", "api_key", "analyze"):
            return getattr(self.client, name)
        raise AttributeError(name)

    def _entry(self, row: dict, common: dict, resolved: dict | None) -> bool:
        contract, side = _leg(row, common)
        contracts = {contract, _leg(resolved, {})[0]} if resolved else {contract}
        if resolved and str(resolved.get("exchange", "")).upper() in _DERIVATIVE_EXCHANGES:
            contracts.add(("?",))
        exits = any((c, _OPPOSITE.get(side)) in self.queued for c in contracts - {("?",)})
        closes = side == "SELL" and str(row.get("position_size", "")) == "0"  # flatten
        unsure = not exits and any((c, _OPPOSITE.get(side)) in self.queued for c in contracts)
        if unsure:  # it may be the hedge: the sells are held for it
            self.context.unsure_nodes.add(self.context.current_node)
        if _is_stop_order(row) or exits or closes or unsure:
            self.notes.append(
                f"{side} {row.get('symbol') or row.get('offset') or ''}: a stop or exit, not queued"
            )
            return False
        return True

    def _send(self, method: str, order: dict) -> dict:
        from database.order_mode import OrderMode
        from services.order_router_service import order_mode_for_api_key

        resolved = _resolved(self.client, method, order)
        for many in ("orders", "legs"):
            if many in order:
                kept = [
                    row
                    for row, found in zip(order[many], resolved, strict=False)
                    if self._entry(row, order, found)
                ]
                order = {**order, many: kept}
                if not kept:
                    self.settled.add(self.context.current_node)  # only stops and exits
                    return {"status": "error", "message": "no entry leg"}
                break
        else:
            if not self._entry(order, order, resolved[0]):
                self.settled.add(self.context.current_node)
                return {"status": "error", "message": "no entry leg"}
        if order_mode_for_api_key(self.client.api_key) is not OrderMode.SEMI_AUTO:
            self.notes.append("the account is no longer shown in Semi-Auto: a leg was NOT queued")
            return {"status": "error", "message": "not in Semi-Auto"}
        result = getattr(self.client, method)(**order)
        ids = is_queued(result)
        if ids:
            self.ids += ids
            self.queued.update(queued_legs(self.client, method, order))
        else:
            why = result.get("message") or result.get("error")
            self.notes.append(f"a leg was NOT queued: {why}")
        return result

    def place_order(self, **order: Any) -> dict:
        return self._send("place_order", order)

    def place_smart_order(self, **order: Any) -> dict:
        return self._send("place_smart_order", order)

    def options_order(self, **order: Any) -> dict:
        return self._send("options_order", order)

    def options_multi_order(self, **order: Any) -> dict:
        return self._send("options_multi_order", order)

    def basket_order(self, **order: Any) -> dict:
        return self._send("basket_order", order)

    def split_order(self, **order: Any) -> dict:
        return self._send("split_order", order)


def queue_later_entries(
    node: dict, graph: tuple[list, dict, tuple], executor: Any, context: Any, settle: Any
) -> str:
    """Queue the entry legs behind the queued order node ``node``. ``graph`` is ``(nodes,
    edge_map, branching node types)``; ``settle`` marks a queued answer as not placed. Returns
    what to tell the user, "" when there is no later leg."""
    nodes, edge_map, branching = graph
    reachable, behind = _later_nodes(node["id"], {n["id"]: n for n in nodes}, edge_map, branching)
    if not any(n.get("type") in _SENDS_ORDERS for n in reachable + behind):
        return ""
    gate = _EntriesOnly(executor.client, context)
    gate.queued.update(queued_legs(executor.client, *executor.client.last_send))
    for later in reachable:
        kind, data = str(later.get("type")), later.get("data", {})
        method = _READ_NODES.get(kind) or _STOP_NODES.get(kind)
        if method is None:
            continue
        name = f"later {kind} node {later['id']}"
        client, executor.client = executor.client, gate
        context.current_node = later["id"]
        try:
            refused = None
            if kind in _SENDS_ORDERS:
                blocked = executor.unresolved_order_fields(data)
                refused = (
                    executor.unresolved_error(kind, blocked)
                    if blocked
                    else executor.option_expiry_error(kind, data)
                    if kind in ("optionsOrder", "optionsMultiOrder")
                    else None
                )
            sent, told = len(gate.ids), len(gate.notes)
            outcome = refused or getattr(executor, method)(data)
            if kind in _SENDS_ORDERS:
                if len(gate.ids) == sent and len(gate.notes) == told:
                    why = outcome.get("message") or outcome.get("error")
                    gate.notes.append(f"{name} NOT queued: {why}")
                settle(outcome)  # the node's output variable is this same answer
        except Exception as exc:  # noqa: BLE001 - one bad node must not cost the next leg
            logger.exception("Later leg not queued")
            gate.notes.append(f"{name} NOT queued: {exc}")
        finally:
            executor.client = client
    skipped = [str(n["id"]) for n in behind if n.get("type") in _SENDS_ORDERS]
    if skipped:
        gate.notes.append(
            f"order node(s) {', '.join(skipped)} behind a condition NOT queued: check the hedge "
            "before approving"
        )
    ids = [i for i in gate.ids if i != "held"]
    if ids:
        gate.notes.insert(0, f"Later entry order(s) #{', #'.join(ids)} queued for approval too.")
    return " ".join(gate.notes)
