"""One vocabulary and one filled quantity for every broker's order book.

Each plugin maps what it knows of its broker's status words; this is applied to
its rows afterwards, so a word a plugin passes through still reaches consumers as
complete, open, trigger pending, cancelled or rejected. A word nobody knows is
left as it is: it is never read as filled, cancelled or rejected.
"""

import math
from typing import Any

_WORDS = {
    "complete": ("complete", "completed", "filled", "executed", "traded", "fully executed"),
    "open": (
        "open", "pending", "new", "replaced", "modified", "transit", "open pending",
        "modify pending", "validation pending", "cancel pending", "put order req received",
        "after market order req received", "modify after market order req received",
        "partially filled", "partiallyfilled", "partially executed", "part traded", "partial",
        "pendingnew", "pendingcancel", "pendingreplace",
    ),
    "trigger pending": ("trigger pending", "untriggered"),
    "cancelled": ("cancelled", "canceled", "expired", "lapsed"),
    "rejected": ("rejected", "failed"),
}  # fmt: skip
_STATUS = {word: status for status, words in _WORDS.items() for word in words}

# Words a strategy's stored row or a placement reply may carry. Recovery reads them on top of
# the book's words; they are never applied to a broker's order book.
_RECOVERY_WORDS = {
    "complete": ("fill", "trade", "success", "successful"),
    "open": ("submitted", "trigger pending amo", "modify", "queued", "placed", "received",
             "amo req received"),
    "cancelled": ("cancel",),
    "rejected": ("reject", "failure", "error", "invalid"),
}  # fmt: skip
_RECOVERY_STATUS = {word: status for status, words in _RECOVERY_WORDS.items() for word in words}
_NOT_YET_AT_EXCHANGE = frozenset({"pending", "queued", "validation pending", "transit"})


def _word(raw: Any) -> str:
    return " ".join(str(raw or "").strip().lower().replace("_", " ").split())


def lifecycle_status(raw: Any) -> str | None:
    """``pending``, ``open``, ``complete``, ``cancelled`` or ``rejected``; None for an unknown word."""
    word = _word(str(raw or "").replace("-", " "))
    if word in _NOT_YET_AT_EXCHANGE:
        return "pending"
    status = _STATUS.get(word) or _RECOVERY_STATUS.get(word)
    return "open" if status == "trigger pending" else status


def book_status(raw: Any) -> str:
    """``raw`` in OpenAlgo's words, or itself lowercased when the word is not known."""
    text = str(raw or "").strip().lower()
    return _STATUS.get(_word(text), text)


def stated_quantity(value: Any) -> int | float | None:
    """A quantity the broker stated, or None for blank, unreadable or negative."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return int(number) if number.is_integer() else number


def push_fill(filled: Any, quantity: Any, pending: Any = None) -> dict[str, int | float | None]:
    """``filled_quantity`` and ``pending_quantity`` of one order push, None where unknown.

    Pending is the broker's figure, else what the order's quantity leaves once a
    stated fill is taken off. It is never derived from a fill nobody stated.
    """
    filled, pending = stated_quantity(filled), stated_quantity(pending)
    if pending is None and filled is not None:
        pending = max((stated_quantity(quantity) or 0) - filled, 0)
    return {"filled_quantity": filled, "pending_quantity": pending}


def normalise_book_rows(rows: list) -> list:
    """Order-book rows in place: the status word, and ``filled_quantity`` only when stated.

    A missing filled quantity is not zero and not the ordered quantity, so a
    blank one, or one above the order's quantity, is left out.
    """
    for row in rows:
        if not isinstance(row, dict):
            continue
        if "order_status" in row:
            row["order_status"] = book_status(row["order_status"])
        if "filled_quantity" in row:
            filled = stated_quantity(row["filled_quantity"])
            ordered = stated_quantity(row.get("quantity"))
            if filled is None or (ordered and filled > ordered):
                del row["filled_quantity"]
            else:
                row["filled_quantity"] = filled
    return rows
