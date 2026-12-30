"""Trade: what a client of OpenAlgo's REST API knows about an order from the reply it got.

Stdlib only: the OpenScript runner, the MCP server and the bots load it. What became of an
order at the broker is read server-side by ``utils/order_outcome.py``.
"""

from typing import Any

#: SDK transport errors after the request may have left. ``connection_error`` never connected.
_LOST = frozenset({"timeout_error", "json_error", "unknown_error"})

UNCLEAR_MESSAGE = (
    "No clear answer: the order may have been sent. Check the order book and positions before "
    "sending it again."
)


def queued_id(reply: Any) -> str | None:
    """The Action Center number of an order Semi-Auto held instead of sending, or None.

    It answers "success" with no order id, and nothing is placed (Trade D842).
    """
    if not isinstance(reply, dict):
        return None
    if reply.get("mode") != "semi_auto" and not reply.get("pending_order_id"):
        return None
    return str(reply.get("pending_order_id") or "?")


def _says_unknown(node: Any) -> bool:
    if isinstance(node, dict):
        return bool(node.get("outcome_unknown")) or any(map(_says_unknown, node.values()))
    return isinstance(node, list) and any(map(_says_unknown, node))


def may_be_placed(reply: Any, status: int | None = None) -> bool:
    """Whether an order may be at the broker although this reply does not confirm it.

    Only an answer proves a refusal. A lost, unreadable or server-error reply proves nothing, so
    the order must not be sent again. ``status`` is the HTTP status, where the reply has no ``code``.
    """
    if not isinstance(reply, dict) or _says_unknown(reply):
        return True
    if reply.get("status") == "success":
        return False
    error_type = reply.get("error_type")
    if error_type in _LOST:
        return True
    code = status or reply.get("code")
    if isinstance(code, int):
        return code >= 500 or code in (408, 499)
    return error_type == "http_error"
