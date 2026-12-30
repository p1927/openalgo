"""Fork (Trade D851): the later entry legs of a queued chain (fork sidecar).

An order held for Semi-Auto approval ends its branch: it is not placed. The entry legs wired
after it are still queued, so a short never waits in the Action Center without its hedge and
Approve All can order them (D714). Nothing else runs: no alert, stop, exit, close or wait, and
nothing past a condition. A leg is sent only while the account still reads Semi-Auto, so this
walk can never place an order.
"""

from typing import Any

from services.flow_protective_stops import (
    _OPPOSITE,
    _SENDS_ORDERS,
    _STOP_NODES,
    _VALUE_NODES,
    _is_stop_order,
    _later_nodes,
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


def queued_legs(order: dict) -> list[tuple[tuple, str]]:
    """Every ``(contract, side)`` a client send asked for."""
    rows = order.get("orders") or order.get("legs") or [order]
    return [_leg(row, order) for row in rows]


class _EntriesOnly:
    """Stands in for the run's client while a later leg is queued: entry orders only."""

    def __init__(self, client: Any, queued: set):
        self.client = client
        self.queued = queued  # (contract, side) already waiting from this run
        self.notes: list[str] = []
        self.ids: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("get_") or name in ("symbol", "optionsymbol", "api_key", "analyze"):
            return getattr(self.client, name)
        raise AttributeError(name)

    def _entry(self, row: dict, common: dict) -> bool:
        contract, side = _leg(row, common)
        exits = (contract, _OPPOSITE.get(side)) in self.queued
        closes = side == "SELL" and str(row.get("position_size", "")) == "0"  # flatten
        if _is_stop_order(row) or exits or closes:
            self.notes.append(
                f"{side} {row.get('symbol') or row.get('offset') or ''}: a stop or exit, not queued"
            )
            return False
        return True

    def _send(self, method: str, order: dict) -> dict:
        from database.order_mode import OrderMode
        from services.order_router_service import order_mode_for_api_key

        for many in ("orders", "legs"):
            if many in order:
                kept = [row for row in order[many] if self._entry(row, order)]
                order = {**order, many: kept}
                if not kept:
                    return {"status": "error", "message": "no entry leg"}
                break
        else:
            if not self._entry(order, order):
                return {"status": "error", "message": "no entry leg"}
        if order_mode_for_api_key(self.client.api_key) is not OrderMode.SEMI_AUTO:
            self.notes.append("the account is no longer shown in Semi-Auto: a leg was NOT queued")
            return {"status": "error", "message": "not in Semi-Auto"}
        result = getattr(self.client, method)(**order)
        ids = is_queued(result)
        if ids:
            self.ids += ids
            self.queued.update(queued_legs(order))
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
    gate = _EntriesOnly(executor.client, context.queued_legs)
    gate.queued.update(queued_legs(executor.client.last_order))
    for later in reachable:
        kind, data = str(later.get("type")), later.get("data", {})
        method = _READ_NODES.get(kind) or _STOP_NODES.get(kind)
        if method is None:
            continue
        name = f"later {kind} node {later['id']}"
        client, executor.client = executor.client, gate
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
    if gate.ids:
        gate.notes.insert(
            0, f"Later entry order(s) #{', #'.join(gate.ids)} queued for approval too."
        )
    return " ".join(gate.notes)
