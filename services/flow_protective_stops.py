"""Fork (Trade D816, D828): the one rule for the stops a Flow run sends (fork sidecar).

Every order node runs through :func:`stop_guard`, which looks only at its SL and SL-M orders. A
stop goes out as asked behind entries that filled or may still fill. It goes through the
reduce-only proof, so it can never open or enlarge a position, when the run can reach its node
without one of the entries wired before it (that entry may refuse, or not yet have sent, its
leg), when the node already had a leg stopped after a failure, or when the run's entry on that
contract is over unfilled (rejected or cancelled: the stop is then no larger than what filled).

A stop behind an entry that is still resting is held (services/flow_pending_stops_service.py, D832)
and placed for what fills; it is sent with the entry only when it cannot be held.

A failed order node stops its branch, so the SL and SL-M orders later in it run from here, only
against what the failed node's and the run's earlier entries are shown to have FILLED, and only
through the same proof. A run with no entry at all sizes them by the proof alone. No entry is
sent again and no other order node runs.

A stop with no clear answer (or waiting for approval) is in no book, so the proof cannot count
it. From then on a later stop for that leg goes only for what the entries hold beyond every stop
the run has sent there; with no entry, none goes.
"""

import copy
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from database.auth_db import verify_api_key
from database.settings_db import analyze_mode_pinned
from services.flow_openalgo_client import FlowOpenAlgoClient, _may_be_sent
from services.flow_pending_stops_service import defer_stop
from services.unprotected_alert import tell_once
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
    "smartOrder": "execute_smart_order",
    "optionsOrder": "execute_options_order",
    "optionsMultiOrder": "execute_options_multi_order",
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
_STOP_TYPES = ("SL", "SL-M")
#: "... is more than the 130 open less 130 already exiting": the whole position has its exit
_EXITING = re.compile(r"more than the (\S+) open less (\S+) already exiting")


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
    if node.get("type") == "optionsMultiOrder":  # a generated strategy ignores its stale legs
        shape = str(data.get("strategy") or data.get("strategyType") or "custom").lower()
        rows = (data.get("legs") or data.get("orderLegs")) if shape == "custom" else None
    kinds = (
        [r.get("pricetype") or r.get("priceType") or common for r in rows if isinstance(r, dict)]
        if isinstance(rows, list)
        else [common]
    )
    return bool(kinds) and all(
        str(context.resolve_raw(k) if isinstance(k, str) else k).upper() in _STOP_TYPES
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


def _note_unanswered(context: Any, order: dict, result: dict) -> None:
    """Keep what a stop send put, or may have put, at the broker. ``unclear`` is one under no
    order id (a lost reply, or waiting in the Action Center): no book lists it."""
    legs = result.get("results") or [result]
    rows = [{**leg, **row} for leg in legs for row in leg.get("split_results") or [leg]]
    for row in rows:
        accepted = bool(row.get("orderid") or row.get("orderids"))
        if result.get("results"):
            unclear = bool(row.get("outcome_unknown"))
        else:  # one order: an answer without a code or success is our own refusal
            sent = result.get("status") == "success" or "code" in result
            unclear = not accepted and sent and _may_be_sent(result)
        symbol = row.get("symbol") or order.get("symbol")
        if not (unclear or (accepted and symbol)):
            continue
        action = row.get("action") or order.get("action")
        size = _size(row.get("quantity") or order.get("quantity"))
        context.unanswered_stops.append(
            (
                str(symbol).upper() if symbol else None,  # unknown contract: any of them
                str(action or "").upper(),
                size if symbol else float("inf"),
                unclear,
            )
        )


def _unanswered(context: Any, symbol: str, action: str) -> float:
    """0, or with a stop of no clear answer on ``symbol``, the size of every stop sent there:
    the proof counts only those in the book, so it cannot add them up itself."""
    mine = [
        (size, unclear)
        for name, side, size, unclear in context.unanswered_stops
        if name in (symbol, None) and side in (action, "")
    ]
    return sum(size for size, _ in mine) if any(unclear for _, unclear in mine) else 0


def _read_orders(client: FlowOpenAlgoClient, ids: list[str]) -> dict[str, dict]:
    """Each order's book row once finished, else the last one read, {} when never read. The
    orders share the waits, so many resting slices cost no more than one."""
    rows: dict[str, dict] = {order_id: {} for order_id in ids}
    pending = list(rows)
    for pause in FILL_WAITS_S:
        if not pending:
            break
        time.sleep(pause)
        for order_id in list(pending):
            try:
                with analyze_mode_pinned(client.analyze):
                    answer = client.get_order_status(order_id=order_id)
                if answer.get("status") == "success":
                    rows[order_id] = answer.get("data") or rows[order_id]
            except Exception:
                logger.exception("Order status not read for a protective stop")
            if str(rows[order_id].get("order_status", "")).lower() in _FINISHED:
                pending.remove(order_id)
    return rows


def _fills(client: FlowOpenAlgoClient, ids: list[str]) -> tuple[dict, list[str]]:
    """``({(symbol, exchange, product, entry side): filled}, notes on what is not filled)``."""
    fills: dict = {}
    notes = []
    for order_id, row in _read_orders(client, ids).items():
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


def _is_stop_order(order: dict) -> bool:
    return str(order.get("price_type") or order.get("pricetype") or "").upper() in _STOP_TYPES


def _smart_as_plain(order: dict) -> dict:
    """A smart stop as a plain one: the position target is dropped, the proof bounds the size."""
    return {k: v for k, v in order.items() if k != "position_size"}


def _option_as_plain(client: FlowOpenAlgoClient, order: dict) -> dict:
    """An options node's stop as a plain order on its contract (resolved now, so an ``ATM`` that
    has moved since the entry names a contract the proof then refuses), or an error answer."""
    found = client.optionsymbol(
        order["underlying"],
        order["exchange"],
        order["expiry_date"],
        order["offset"],
        order["option_type"],
    )
    if found.get("status") != "success":
        why = found.get("error") or found.get("message")
        return {"status": "error", "error": f"stop not sent: its contract is unknown ({why})"}
    keys = ("action", "quantity", "price_type", "price", "trigger_price", "strategy")
    plain = {k: order[k] for k in keys}
    plain.update(symbol=found["symbol"], exchange=found["exchange"], product_type=order["product"])
    return plain


def _leg_rows(client: FlowOpenAlgoClient, order: dict, legs: list[dict]) -> list[dict]:
    """Stop legs of a multi-leg node as basket rows; an unknown contract gives an error row."""
    from services.options_multiorder_service import resolve_leg_symbol

    rows = []
    for leg in legs:
        ok, found, _ = resolve_leg_symbol(leg, order, client.api_key)
        if not ok:
            why = found.get("message")
            rows.append({"status": "error", "error": f"stop not sent: contract ({why})"})
            continue
        rows.append(
            {
                "symbol": found["symbol"],
                "exchange": found["exchange"],
                "action": leg["action"],
                "quantity": leg["quantity"],
                "product": leg["product"],
                "pricetype": leg["pricetype"],
                "price": leg["price"],
                "triggerprice": leg["trigger_price"],
                "splitsize": leg.get("splitsize"),
            }
        )
    return rows


def _send_rows(send: Any, sent: list[dict], stops: list[dict], strategy: str) -> dict:
    """One answer for a node's other orders (``sent``) and its stop rows, sent one by one with
    ``send(order, split_size)``."""
    results = [row for r in sent for row in r.get("results") or [r]]
    answers = list(sent)
    for o in stops:
        if "symbol" not in o:  # a leg whose contract could not be resolved
            answers.append(o)
            results.append(o)
            continue
        answer = send(
            {
                "symbol": o["symbol"],
                "exchange": o["exchange"],
                "action": o["action"],
                "quantity": o["quantity"],
                "price_type": o["pricetype"],
                "product_type": o["product"],
                "price": o["price"],
                "trigger_price": o["triggerprice"],
                "strategy": strategy,
            },
            o.get("splitsize"),
        )
        answers.append(answer)
        rows = answer.get("results")  # a split: one leg, its slices' order ids under it
        results.append({"symbol": o["symbol"], **answer, "split_results": rows} if rows else answer)
    why = "; ".join(
        str(a.get("error") or a.get("message")) for a in answers if a.get("status") != "success"
    )
    if why:
        return {"status": "error", "error": why, "results": results}
    return {"status": "success", "results": results}


class _StopsOnly:
    """Stands in for the run's client while a later node runs: only a stop on a filled leg of the
    failed node goes out, sized to that fill and proven to reduce the position. ``fills`` None
    (a run with no entry) leaves the size to the proof."""

    def __init__(self, client: FlowOpenAlgoClient, fills: dict | None, context: Any):
        self.client = client
        self.context = context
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
        from services.reduce_only_service import hedge_uncovered_by, send_reduce_only

        symbol, action = asked["symbol"], asked["action"]
        exchange, quantity = asked["exchange"], asked["quantity"]
        price_type = asked.get("price_type", "MARKET")
        product_type = asked.get("product_type", "MIS")
        price, trigger_price = asked.get("price", 0), asked.get("trigger_price", 0)
        strategy = asked.get("strategy", "flow_workflow")
        symbol, action = str(symbol).upper(), str(action).upper()
        exchange, product = str(exchange).upper(), str(product_type).upper()
        if str(price_type).upper() not in _STOP_TYPES:
            return self._refuse(f"{action} {symbol}: not a stop order, not sent")
        key = (symbol, exchange, product, _OPPOSITE.get(action, ""))
        filled = float("inf") if self.fills is None else self.fills.get(key, 0.0)
        size = min(_size(quantity), filled)
        if self.fills is None and _unanswered(self.context, symbol, action):
            return self._refuse(
                f"{action} stop on {symbol} not sent: an earlier one had no clear answer and may "
                "cover it, check the order book"
            )
        if not size:
            why = "nothing filled to protect" if not filled else "it asks for no quantity"
            return self._refuse(f"{action} stop on {symbol} not sent: {why}")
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
                self._spend((symbol, exchange, product, action), key, size)
                self.context.unanswered_stops.append((symbol, action, size, True))
                return self._refuse(
                    f"{action} stop {_qty(size)} {symbol}: no clear answer, check the order book"
                )
            if not refused:
                break
        if refused:
            return self._refuse(f"{action} stop on {symbol} not sent: {refused}")
        _note_unanswered(self.context, order, answer)
        if _may_be_sent(answer):  # never a second stop for the same fill
            self._spend((symbol, exchange, product, action), key, size)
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

    def _spend(self, leg: tuple, key: tuple, size: float) -> None:
        self.sent.add(leg)
        if self.fills is not None:
            self.fills[key] -= size

    def split_order(self, *, split_size: int = 0, **order: Any) -> dict:
        # one order: the reduce-only proof slices an exit above the freeze quantity itself
        return self.place_order(**order)

    def _send_one(self, order: dict, split_size: Any) -> dict:
        return self.place_order(**order)  # the proof slices above the freeze quantity itself

    def basket_order(self, orders: list[dict], strategy: str = "flow_workflow") -> dict:
        return _send_rows(self._send_one, [], orders, strategy)

    def place_smart_order(self, **order: Any) -> dict:
        return self.place_order(**_smart_as_plain(order))

    def options_order(self, **order: Any) -> dict:
        plain = _option_as_plain(self.client, order)
        if "error" in plain:
            return self._refuse(plain["error"])
        return self.place_order(**plain)

    def options_multi_order(self, **order: Any) -> dict:
        stops = [leg for leg in order["legs"] if _is_stop_order(leg)]
        rows = _leg_rows(self.client, order, stops)
        self.notes += [row["error"] for row in rows if "error" in row]
        if len(stops) < len(order["legs"]):
            self._refuse("the legs that are not stop orders were not sent")
        return _send_rows(self._send_one, [], rows, order.get("strategy", "flow_workflow"))


def _entry_states(client: FlowOpenAlgoClient, ids: list[str]) -> tuple[dict, dict, dict]:
    """``(over, waiting, entered)`` by (symbol, exchange, product, entry side): ``over`` holds what filled
    of the entries that were rejected or cancelled and have no other entry still live there;
    ``waiting`` maps each leg to the ids of those not yet shown complete; ``entered`` is what the entries may hold.
    While any order is unread (it may have filled anywhere) ``over`` caps nothing: the proof
    alone sizes the stop."""
    filled: dict = {}
    live: set = set()
    waiting: dict = {}
    entered: dict = {}
    rows = _read_orders(client, ids)
    for order_id, row in rows.items():
        key = tuple(
            str(row.get(f) or "").upper() for f in ("symbol", "exchange", "product", "action")
        )
        if not all(key):
            continue
        status = str(row.get("order_status", "")).lower()
        done = row.get("filled_quantity")
        if status == "rejected" or (status == "cancelled" and done not in (None, "")):
            filled[key] = filled.get(key, 0.0) + _size(done)
            entered[key] = entered.get(key, 0.0) + _size(done)
        else:
            live.add(key)
            entered[key] = entered.get(key, 0.0) + _size(row.get("quantity"))
            if status != "complete":
                waiting.setdefault(key, []).append(order_id)
    over = {k: v for k, v in filled.items() if k not in live}
    if not all(rows.values()):
        over = dict.fromkeys(over, float("inf"))
    return over, waiting, entered


class _StopGuard:
    """Stands in for the run's client while an order node runs: everything but a stop passes
    through, and each stop takes the one rule in the module's docstring."""

    def __init__(self, executor: Any, context: Any, node_id: str, around: bool):
        self.client = executor.client
        self.log = executor.log
        self.context = context
        self.around = around
        self.sent = context.sent_stops.get(node_id, set())  # stopped after a failed node
        self.proved = context.proved_stops.setdefault(node_id, set())
        self.refused = context.refused_stops.setdefault(node_id, set())
        self._states: tuple[dict, dict, dict] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    def _entries(self) -> tuple[dict, dict, dict]:
        # ponytail: read once per stop node, so each stop behind a resting entry waits it out
        if self._states is None:
            self._states = _entry_states(self.client, self.context.entry_orders)
        return self._states

    def _guarding(self) -> bool:
        return bool(
            self.around
            or self.sent
            or self.context.unanswered_stops
            or self._entries()[0]
            or self._entries()[1]
        )

    def _noted(self, order: dict, result: dict) -> dict:
        """``result`` of a send that did not go through the proof, its lost stops kept."""
        _note_unanswered(self.context, order, result)
        return result

    def _send(self, method: str, order: dict, plain: Any = None) -> dict:
        plain = plain or (lambda: getattr(self.client, method)(**order))
        if not _is_stop_order(order):
            return self._unproven(plain())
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
        entry = (*key[:3], _OPPOSITE.get(key[3], ""))
        over, waiting, entered = self._entries()
        lost = _unanswered(self.context, key[0], key[3])
        cap = over.get(entry, float("inf"))
        if lost:  # only what the entries hold beyond the unanswered stop
            cap = min(cap, max(entered.get(entry, 0.0) - lost, 0.0))
            if not cap:
                note = (
                    f"{key[3]} stop on {key[0]} not sent: an earlier one had no clear answer and "
                    "may cover it, check the order book"
                )
                self.log(note, "error")
                self.refused.add(("unproven",))
                return {"status": "error", "error": note}
        if not (self.around or self.sent or lost or entry in over):
            if entry in waiting and (held := self._hold(entry, waiting[entry], order)):
                return held
            return self._unproven(self._noted(order, plain()))
        proof = _StopsOnly(self.client, {entry: cap}, self.context)
        result = getattr(proof, method)(**order)
        if result.get("status") == "success":
            self.proved.add(key)
        else:
            why = str(result.get("error"))
            found = _EXITING.search(why)
            held = entered.get(entry, 0.0)  # one node's exit need not cover two entries
            if key in self.proved and found and _size(found[2]) >= max(_size(found[1]), held):
                note = f"{key[3]} stop on {key[0]}: the position already has its exit resting"
                self.log(note)
                return {"status": "success", "message": note}
            self.log(why, "error")
            # only a leg the run had not yet entered may be cleared by a later visit
            self.refused.add(("unproven",) if entry in entered else key)
        return result

    def _hold(self, entry: tuple, ids: list, order: dict) -> dict | None:
        """Hold a stop behind an entry that is still resting (D832): it is placed when the entry
        fills, for what filled, and dropped when the entry dies unfilled. None when it cannot be
        held, and the stop is then sent with the entry as before."""
        asked = int(_size(order.get("quantity")))
        if not defer_stop(self.client, ids, entry, order, asked):
            return None
        note = (
            f"{order['action']} stop on {order['symbol']} held until its entry fills: it is "
            "placed for what fills, and dropped if the entry ends unfilled"
        )
        self.log(note, "warning")
        return {"status": "success", "message": note, "deferred": True}

    def _unproven(self, result: dict) -> dict:
        if result.get("status") != "success":  # a real failure: never dropped by a later visit
            self.refused.add(("unproven",))
        return result

    def place_order(self, **order: Any) -> dict:
        return self._send("place_order", order)

    def _sliced(self, order: dict, split_size: Any) -> dict:
        """A node's ``splitSize`` holds for its stops too: one order above the exchange's freeze
        quantity would be refused, leaving the position without a stop."""
        if split_size:
            return self._send("split_order", {**order, "split_size": split_size})
        return self._send("place_order", order)

    def split_order(self, **order: Any) -> dict:
        return self._send("split_order", order)

    def place_smart_order(self, **order: Any) -> dict:
        def plain() -> dict:
            return self.client.place_smart_order(**order)

        if not _is_stop_order(order) or not self._guarding():
            return self._noted(order, plain()) if _is_stop_order(order) else plain()
        return self._send("place_order", _smart_as_plain(order), plain)

    def options_order(self, **order: Any) -> dict:
        def plain() -> dict:
            return self.client.options_order(**order)

        if not _is_stop_order(order) or not self._guarding():
            return self._noted(order, plain()) if _is_stop_order(order) else plain()
        leg = _option_as_plain(self.client, order)
        if "error" in leg:
            return leg
        return self._sliced(leg, order.get("splitsize"))

    def options_multi_order(self, **order: Any) -> dict:
        stops = [leg for leg in order["legs"] if _is_stop_order(leg)]
        if not stops or not self._guarding():
            result = self.client.options_multi_order(**order)
            sides = {str(leg["action"]).upper() for leg in stops}
            rows = result.get("results")
            mine = [r for r in rows or [] if str(r.get("action", "")).upper() in sides]
            if mine:
                self._noted({}, {**result, "results": mine})
            elif not rows:  # no leg is named: each stop leg's side, contract unknown
                for leg in stops:
                    self._noted({"action": leg["action"]}, {**result, "results": []})
            return result
        rows = _leg_rows(self.client, order, stops)
        others = [leg for leg in order["legs"] if leg not in stops]
        first = [self.client.options_multi_order(**{**order, "legs": others})] if others else []
        return _send_rows(self._sliced, first, rows, order.get("strategy", "flow_workflow"))

    def basket_order(self, orders: list[dict], strategy: str = "flow_workflow") -> dict:
        stops = [o for o in orders if _is_stop_order(o)]
        if not stops or not self._guarding():
            result = self._unproven(self.client.basket_order(orders, strategy=strategy))
            rows = result.get("results")
            for o in {o["symbol"]: o for o in stops}.values() if rows else stops:
                mine = [r for r in rows or [] if r.get("symbol") == o["symbol"]]
                if mine or not rows:
                    self._noted(o, {**result, "results": mine})
            return result
        others = [o for o in orders if o not in stops]
        first = (
            [self._unproven(self.client.basket_order(others, strategy=strategy))] if others else []
        )
        return _send_rows(self._sliced, first, stops, strategy)


@contextmanager
def stop_guard(
    executor: Any, context: Any, node_id: str, nodes: list, edge_map: dict
) -> Iterator[None]:
    """Run one order node with its stops under the rule. A failure recorded on an earlier visit
    for legs a later one placed (a shared stop, reached before every entry had run) is dropped."""
    client = executor.client
    guard = _StopGuard(executor, context, node_id, _around_an_entry(node_id, nodes, edge_map))
    executor.client = guard
    try:
        yield
    finally:
        executor.client = client
    if guard.refused and guard.refused <= guard.proved | guard.sent:
        executor.errors[:] = [e for e in executor.errors if e["node"] != node_id]
        guard.refused.clear()


def tell_owner_unprotected(client: Any, workflow_id: int, name: str, errors: list[dict]) -> None:
    """One Needs you ping per day for a flow stop or close that did not go out. The execution
    log reaches only an open page. Never breaks the run."""
    said = "; ".join(e["message"] for e in errors if e.get("unprotected"))
    if not said:
        return
    try:
        tell_once(
            ("flow", workflow_id, said),
            verify_api_key(client.api_key),
            str(name or "Flow"),
            "A stop or close in a flow did not go through",
            said,
        )
    except Exception:
        logger.exception("Could not alert the trader about a blocked stop of flow %s", workflow_id)


def _run_node(later: dict, gate: _StopsOnly, executor: Any, context: Any) -> list[str]:
    """Run one later node as a stop or value node; what was not run, in words."""
    kind, data = str(later.get("type")), later.get("data", {})
    name = f"later {kind} node {later['id']}"
    can_stop = gate.fills is None or bool(gate.fills)
    method = _VALUE_NODES.get(kind) or (_STOP_NODES.get(kind) if can_stop else None)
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
    stop_failed = _is_stop(node, context)  # then its own orders rest unfilled
    entries = [i for i in context.entry_orders if i not in ids]
    unknown = not stop_failed and not ids and not lost and _may_be_sent(result)
    if not stop_failed and not ids and not lost and not entries:
        if not unknown:
            return ""
        return "No later stop was placed: whether this order filled is unknown; check the position."
    own, notes = _fills(executor.client, ids)
    fills, earlier = _fills(executor.client, entries)
    notes = earlier + notes
    for key, filled in own.items():
        fills[key] = fills.get(key, 0.0) + filled
    notes += [f"{leg}: no clear answer, fill UNKNOWN, no stop placed for it" for leg in lost]
    if unknown:
        notes.append("whether the failed order filled is unknown; check the position")
    no_entry = stop_failed and not context.entry_orders
    if no_entry and (lost or (not ids and "code" in result and _may_be_sent(result))):
        # nothing sizes the next stop, and the book may not list this one yet: two could fill
        return (
            "No later stop was placed: the failed stop may be at the broker; check the order book."
        )
    for key, filled in list(fills.items()):
        covered = _unanswered(context, key[0], _OPPOSITE.get(key[3], ""))
        if covered:
            fills[key] = max(filled - covered, 0.0)
            own.pop(key, None)  # not "NO stop": it may have one
            notes.append(
                f"a stop on {key[0]} had no clear answer: stops already sent may cover "
                f"{_qty(min(covered, filled))} of it, check the order book"
            )
    gate = _StopsOnly(executor.client, None if no_entry else fills, context)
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
            f"{_qty(left)} {key[0]} filled ({key[3]}) has NO stop"
            for key, left in gate.fills.items()
            if left > 0 and key in own  # an earlier entry's own stops run from its branch
        ]
    return "Protective stops only: " + "; ".join(notes) + "." if notes else ""
