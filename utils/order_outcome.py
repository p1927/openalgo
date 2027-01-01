"""What became of an order: accepted, refused, or not known.

Only a refusal proves that nothing is at the broker, so only a refused order may
be sent again. Plugins report an answer they could not read as an ordinary
error, so this reads the broker's own answer to the order request instead.

When in doubt an order is UNKNOWN. Taking a refusal for unknown costs the trader
a look at the order book. Taking an unknown order for refused sells it twice.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from utils.broker_backpressure import BrokerBusyError, BusyResponse
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE, BrokerAnswer, watch_for_answers
from utils.position_read import EMPTY_BOOK_MESSAGE_FIELDS, says_no_positions


class Outcome(StrEnum):
    """What is known about an order after the attempt to place it."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    UNKNOWN = "unknown"
    #: Held back by OpenAlgo itself, so no broker has seen it.
    NOT_SENT = "not_sent"


@dataclass(frozen=True)
class OrderOutcome:
    """One order sent to a broker.

    Attributes:
        quantity: Its quantity.
        outcome: What became of it.
        reason: The broker's words for a refusal, or empty.
    """

    quantity: int
    outcome: Outcome
    reason: str = ""


class _Reading(StrEnum):
    OK = "ok"
    REFUSAL = "refusal"
    #: An error that is not proof of a refusal.
    ERROR = "error"
    #: No answer, or one that says nothing.
    NOTHING = "nothing"


_REASON_LIMIT = 200

#: Said after the broker's words when they leave the order open.
MAY_BE_PLACED = "It may have been placed. Check the order book before placing it again."

#: 408 is a timeout, and 499 a gateway's word for one.
_TIMEOUT_STATUSES = frozenset({408, 499})

_STATUS_KEYS = ("status", "stat", "s", "type", "success")
_FAILED = frozenset({"error", "failure", "failed", "fail", "not_ok", "notok", "rejected", "false"})
_WORKED = frozenset({"success", "ok", "true"})
_ERROR_CODE = re.compile(r"ec\d{3}")
#: Where a broker puts the outcome of the order inside its envelope.
_INNER_KEYS = ("result", "data", "body", "payload", "head")
_REASON_KEYS = (
    "message",
    "emsg",
    "errmsg",
    "errormessage",
    "error_message",
    "msg",
    "description",
    "statusmessage",
    "statusdescription",
    "remark",
    "remarks",
    "reason",
    "error",
    "errors",
    "validationerrors",
    *_INNER_KEYS,
    "code",
)

#: Error texts that say the order may be at the broker, or that nobody knows.
#: Brokers have sent these for orders that were placed: IIFL Capital and Alice
#: Blue EC003, Angel AB1004, IndMoney "no order number in RS response". Kotak
#: says "Client OrderID already exists" when it has one.
_MAY_EXIST = re.compile(
    r"already exists|duplicate|no order number|(?<!un)successful|being processed"
    r"|status (is )?(not known|unknown)"
    r"|(check|verify|see|refer to) (in )?(the |your )?(order|trade|position)s?[ -]?"
    r"(book|status|history|list|report)"
    r"|\bEC003\b|\bAB1004\b|\bAB200[01]\b|\bGA003\b|\bDH-9(08|09|10)\b",
    re.IGNORECASE,
)
#: Error texts that say only that something broke, like Upstox UDAPI100500
#: "Something went wrong", which it has sent for an order that was placed.
_BROKE = re.compile(
    r"time[d -]*out|internal[ _]?(server[ _]?)?error|network ?(error|exception)|data ?exception"
    r"|went wrong|unable to (serve|communicate|process)|try (again )?(later|after some ?time)"
    r"|no response|bad gateway|server error|unknown error|not specified|not reachable"
    r"|connection (reset|refused|closed|lost|error)",
    re.IGNORECASE,
)
_RATE_LIMITED = re.compile(
    r"rate ?limit|too many request|exceeds limit|exceeding (the )?access rate", re.IGNORECASE
)
_RATE_LIMIT_REASON = "Too many requests"

#: Where the position book is read. Some plugins add what the account's wallet holds.
_POSITION_REQUEST = re.compile(r"position|balances", re.IGNORECASE)
#: Brokers beyond EMPTY_BOOK_MESSAGE_FIELDS that answer an empty book with an error.
_EMPTY_BOOK_FIELDS = {
    **EMPTY_BOOK_MESSAGE_FIELDS,
    "aliceblue": ("message",),
    "nuvama": ("error.errMsg",),
    "tradejini": ("s",),
}
#: Alice Blue's bare code for "No positions found for this user".
_EMPTY_BOOK_CODE = "EC920"

_watch = threading.local()


@contextmanager
def watch_order_outcomes() -> Iterator[list[OrderOutcome]]:
    """Collect what became of the orders this thread sends through :func:`send_order`.

    Yields:
        list[OrderOutcome]: One entry per order, in the order they were sent.
    """
    previous = getattr(_watch, "sent", None)
    sent: list[OrderOutcome] = []
    _watch.sent = sent
    try:
        yield sent
    finally:
        _watch.sent = previous


#: Pauses between the looks for a hedge's fill: a market order fills well inside this.
FILL_WAITS_S = (0.0, 0.5, 1.0, 2.0)


def all_filled(order_ids: Sequence[Any], read_status: Callable[[str], Any]) -> bool:
    """Fork (Trade D714): whether every order is shown filled, after a short wait.

    Acceptance is not a fill: a hedge that rests, is part filled, is rejected or
    cannot be read covers nothing yet.
    """
    pending = [str(order_id) for order_id in order_ids]
    for pause in FILL_WAITS_S:
        if not pending:
            break
        if pause:
            time.sleep(pause)
        still = []
        for order_id in pending:
            try:
                status = str(read_status(order_id) or "").strip().lower()
            except Exception:  # a broker read: unread is not filled
                status = ""
            if status in ("rejected", "cancelled"):
                return False
            if status != "complete":
                still.append(order_id)
        pending = still
    return not pending


def may_be_sent(detail: Any) -> bool:
    """Fork (Trade D949): whether a failed order's message says it may have reached the broker."""
    text = str(detail)
    return any(
        said in text
        for said in (UNANSWERED_ORDER_MESSAGE, "only partly sent", "only partly placed")
    )


def leg_accepted(row: dict[str, Any]) -> bool:
    """A result row the broker confirmed: success, with an order id."""
    return bool(
        row.get("status") == "success" and row.get("orderid") and not row.get("outcome_unknown")
    )


def shortfall(row: dict[str, Any]) -> str:
    """What of a batch result row (a leg, or the slices under ``split_results``) is not
    confirmed placed, in words for the trader; "" when all of it is."""
    parts = row.get("split_results") or [row]
    missed = [part for part in parts if not leg_accepted(part)]
    if not missed:
        return ""
    state = "not sent" if all(part.get("not_sent") for part in missed) else "not placed"
    if any(part.get("outcome_unknown") for part in missed):
        state = "not confirmed, it may be at the broker"
    if len(parts) > 1:
        placed = sum(int(p.get("quantity") or 0) for p in parts if leg_accepted(p))
        total = sum(int(p.get("quantity") or 0) for p in parts)
        state = f"{placed} of {total} placed, the rest {state}"
    reason = next((str(p["message"]) for p in missed if p.get("message")), "")
    return f"{state} ({reason.rstrip('.')})" if reason else state


def missed_legs(rows: Sequence[Any]) -> str:
    """Every leg of a batch's result rows that is not confirmed placed, one clause each."""
    lines = []
    for row in rows:
        missed = shortfall(row) if isinstance(row, dict) else ""
        if not missed:
            continue
        leg = row.get("symbol") or " ".join(
            str(row[key]) for key in ("offset", "option_type") if row.get(key)
        )
        name = " ".join(str(word) for word in (row.get("action"), leg) if word)
        lines.append(f"{name or 'Order'}: {missed}")
    if len(lines) > 5:
        lines[5:] = [f"{len(lines) - 5} more"]
    return "; ".join(lines)


def refusal_reason(response_data: Any) -> str:
    """The broker's words in a failed reply, "" when it gave none."""
    if not isinstance(response_data, dict):
        return ""
    error = response_data.get("error")
    said = response_data.get("message") or (error.get("msg") if isinstance(error, dict) else error)
    # Noren puts it in "emsg", XTS in "description": read the reply as judge() does.
    return str(said or _reason(response_data))


def refused_reply(response_data: Any, order_id: Any) -> bool:
    """Fork (Trade D676): a broker can answer HTTP 200 and still refuse the order.

    Each broker says so in its own envelope (``stat: Not_Ok``, ``s: error``,
    ``type: error``), so this reads it the way :func:`judge` does.
    """
    return (
        not order_id
        and isinstance(response_data, dict)
        and _failed_node(response_data) is not None
    )


def unclear_reply(response_data: Any) -> bool:
    """A failed reply that does not prove nothing is at the broker.

    Its words leave the order open ("timed out", "already exists"), or it has no
    status of the broker's at all: the plugin's own "could not read the reply".
    Such an order must not be called refused, or it is sent twice.
    """
    failed = _failed_node(response_data) if isinstance(response_data, dict) else None
    if failed is None:
        return False
    stated = any(key in _lowered(failed) for key in _STATUS_KEYS)
    return not stated or _leaves_open(response_data)


def send_order(broker_module: Any, order_data: dict[str, Any], auth_token: str) -> tuple:
    """Call the plugin's ``place_order_api``, noting the outcome for a watch.

    Outside :func:`watch_order_outcomes` this is the plugin call and nothing
    else. Inside one it returns and raises exactly what the plugin does.
    """
    sent = getattr(_watch, "sent", None)
    if sent is None:
        return broker_module.place_order_api(order_data, auth_token)

    quantity = int(order_data["quantity"])
    with watch_for_answers() as answers:
        try:
            answer = broker_module.place_order_api(order_data, auth_token)
        except Exception as error:
            busy = isinstance(error, BrokerBusyError)
            outcome, reason = judge(answers, busy=busy)
            sent.append(OrderOutcome(quantity, outcome, reason or (str(error) if busy else "")))
            raise
    response, data, order_id = answer
    outcome, reason = judge(
        answers,
        busy=isinstance(response, BusyResponse),
        accepted=getattr(response, "status", None) == 200,
        has_order_id=_is_order_id(order_id),
    )
    if outcome is Outcome.REFUSED and not reason:
        reason = _reason(data)
    sent.append(OrderOutcome(quantity, outcome, reason))
    return answer


def note_sandbox_order(
    quantity: str | int | None, is_placed: bool, response: dict[str, Any]
) -> None:
    """Note for a watch what the sandbox, which asks no broker, answered to an order.

    ``quantity`` is as the caller sent it: outside a watch it is not even read.
    """
    sent = getattr(_watch, "sent", None)
    if sent is None:
        return
    outcome, reason = Outcome.REFUSED, str(response.get("message") or "")
    if is_placed:
        has_id = _is_order_id(response.get("orderid"))
        outcome, reason = Outcome.ACCEPTED if has_id else Outcome.UNKNOWN, ""
    sent.append(OrderOutcome(int(quantity or 0), outcome, reason))


def last_order_is_unclear() -> bool:
    """Whether the last order this thread sent under a watch may be at the broker or not."""
    sent: list[OrderOutcome] = getattr(_watch, "sent", None) or []
    return bool(sent) and sent[-1].outcome is Outcome.UNKNOWN


def judge(
    answers: Sequence[BrokerAnswer],
    busy: bool = False,
    accepted: bool = False,
    has_order_id: bool = False,
) -> tuple[Outcome, str]:
    """What became of one order, from everything the broker answered while it was placed.

    Args:
        answers: The answers, in order. A price read says nothing about the order.
        busy: OpenAlgo refused to send it, to stay inside a rate limit.
        accepted: The plugin reports it as placed.
        has_order_id: The plugin found its order number.

    Returns:
        The outcome, and the broker's words when it is a refusal.
    """
    readings = [_read(answer) for answer in answers if _may_be_the_order(answer)]
    last, reason = readings[-1] if readings else (None, "")
    if last is _Reading.REFUSAL and not any(
        reading in (_Reading.NOTHING, _Reading.ERROR) for reading, _reason in readings
    ):
        return Outcome.REFUSED, reason
    if accepted and has_order_id and last not in (_Reading.REFUSAL, _Reading.ERROR):
        return Outcome.ACCEPTED, ""
    if busy and all(reading is _Reading.OK for reading, _reason in readings):
        return Outcome.REFUSED, ""
    if last is None and not accepted:
        return Outcome.REFUSED, ""
    return Outcome.UNKNOWN, ""


def _may_be_the_order(answer: BrokerAnswer) -> bool:
    return answer.is_write and answer.was_sent and not answer.is_price_read


def failed_position_read(answers: Sequence[BrokerAnswer], broker: str) -> bool:
    """Whether a read of the position book failed, whatever the plugin made of it.

    Several plugins show a failed read as an empty book. The last answer of each
    request counts, because a plugin may repeat a read.
    """
    latest = {a.target: a for a in answers if _POSITION_REQUEST.search(a.target)}
    return any(
        _read(answer, is_book=True)[0] is not _Reading.OK and not _is_empty_book(answer, broker)
        for answer in latest.values()
    )


def _is_empty_book(answer: BrokerAnswer, broker: str) -> bool:
    try:
        payload = json.loads(answer.body)
    except ValueError:
        return False
    return says_no_positions(payload, _EMPTY_BOOK_FIELDS.get(broker, ())) or (
        broker == "aliceblue" and _reason(payload) == _EMPTY_BOOK_CODE
    )


def _read(answer: BrokerAnswer, is_book: bool = False) -> tuple[_Reading, str]:
    status = answer.status
    if status is None or status >= 500 or 300 <= status < 400 or status in _TIMEOUT_STATUSES:
        return _Reading.NOTHING, ""
    if _is_rate_limit(answer):
        return _Reading.REFUSAL, _rate_limit_reason(answer)
    try:
        payload = json.loads(answer.body)
    except ValueError:
        return _Reading.NOTHING, ""
    if is_book and isinstance(payload, list) and status < 400:
        row = _first(payload)
        if not isinstance(row, dict) or not says_failed(row):
            return _Reading.OK, ""
    payload = _first(payload)
    if not isinstance(payload, dict):
        return _Reading.NOTHING, ""
    failed = _failed_node(payload)
    if failed is None and status < 400:
        return _Reading.OK, ""
    reason = _reason(failed) or _reason(payload)
    if not reason or _leaves_open(payload):
        return _Reading.ERROR, reason
    return _Reading.REFUSAL, reason


def _is_rate_limit(answer: BrokerAnswer) -> bool:
    """Whether the broker took nothing because too much was asked, in whatever form it says so."""
    said = answer.body.decode("utf-8", "replace")
    if answer.status != 429 and not (answer.status == 403 and _RATE_LIMITED.search(said)):
        return False
    return not _MAY_EXIST.search(said)


def _rate_limit_reason(answer: BrokerAnswer) -> str:
    try:
        return _reason(json.loads(answer.body)) or _RATE_LIMIT_REASON
    except ValueError:
        return _RATE_LIMIT_REASON


def _leaves_open(payload: dict) -> bool:
    said = " ".join(_texts(payload))
    if _MAY_EXIST.search(said):
        return True
    return bool(_BROKE.search(said)) and not _RATE_LIMITED.search(said)


def _texts(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, (dict, list)):
        for value in node.values() if isinstance(node, dict) else node:
            yield from _texts(value)


def _failed_node(payload: dict) -> dict | None:
    """The part of an answer that says the request failed, or None."""
    if says_failed(payload):
        return payload
    for key in _INNER_KEYS:
        inner = _first(_lowered(payload).get(key))
        if isinstance(inner, dict) and says_failed(inner):
            return inner
    return None


def says_failed(node: dict) -> bool:
    """Whether a broker's JSON envelope says the request failed."""
    values = _lowered(node)
    statuses = [values[key] for key in _STATUS_KEYS if key in values]
    words = {str(status).lower() for status in statuses}
    if words & _FAILED or str(values.get("order_status", "")).lower() in _FAILED:
        return True
    # IIFL Capital and Alice Blue put the error code where others say "error".
    if any(_ERROR_CODE.fullmatch(word) for word in words):
        return True
    if "statusdescription" in values:
        # 5paisa's envelope: "0" is a request it read.
        return str(values.get("status")) != "0"
    if "brokerorderid" in values and not values["brokerorderid"]:
        # 5paisa: Status 0 is accepted, any other number is an RMS rejection.
        return any(type(status) is int and status != 0 for status in statuses)
    names_an_error = any(values.get(key) for key in ("error", "errorcode", "errortype"))
    return names_an_error and not words & _WORKED


def _is_order_id(value: Any) -> bool:
    text = str(value).strip() if isinstance(value, (str, int)) else ""
    return text not in ("", "0") and not text.lower().endswith(("none", "null"))


def _reason(node: Any) -> str:
    node = _first(node)
    if isinstance(node, str):
        return node.strip()[:_REASON_LIMIT]
    if not isinstance(node, dict):
        return ""
    values = _lowered(node)
    for key in _REASON_KEYS:
        reason = _reason(values.get(key))
        if reason:
            return reason
    return ""


def _first(node: Any) -> Any:
    return node[0] if isinstance(node, list) and node else node


def _lowered(node: dict) -> dict[str, Any]:
    return {str(key).lower(): value for key, value in node.items()}
