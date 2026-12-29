"""
Part-fills against real market depth (fork, Trade D679).

Where the broker's depth carries sizes, a paper fill takes what each level holds, within the
order's limit, and the rest stays pending. With no depth the order fills whole. Depth is never
invented: the stock simulator's one-level book is marked ``synthetic_book`` and ignored.
"""

from decimal import Decimal

from utils.logging import get_logger
from utils.thread_safe_cache import LockedTTLCache

logger = get_logger(__name__)

# The websocket engine can look on every tick; one broker depth call a second per contract
_books = LockedTTLCache(maxsize=512, ttl=1)

# (symbol, exchange, action) -> (levels, quantity already taken from them)
# ponytail: any change in the side's levels frees all of it; an unchanged book is not taken twice.
# Lost on restart. Written only under the execution engine's position lock.
_taken: dict[tuple[str, str, str], tuple[tuple, int]] = {}


def _fetch_depth(symbol: str, exchange: str) -> dict | None:
    """The logged-in broker's depth, or None."""
    from database.auth_db import ApiKeys, decrypt_token
    from services.depth_service import get_depth

    api_key_obj = ApiKeys.query.first()
    if not api_key_obj:
        return None
    success, response, _status = get_depth(
        symbol=symbol, exchange=exchange, api_key=decrypt_token(api_key_obj.api_key_encrypted)
    )
    return response.get("data") if success else None


def _side(levels: list | None) -> tuple:
    """((price, quantity), ...) of the levels that show a size."""
    parsed = []
    for level in levels or []:
        try:
            price = Decimal(str(level.get("price") or 0))
            quantity = int(float(level.get("quantity") or 0))
        except (ArithmeticError, TypeError, ValueError, AttributeError):
            continue
        if price > 0 and quantity > 0:
            parsed.append((price, quantity))
    return tuple(parsed)


def opposite_side(symbol: str, exchange: str, action: str) -> tuple | None:
    """The levels an order of ``action`` would trade against, best first.

    None when there is no depth (the order then fills whole); an empty tuple when the book shows
    sizes only on the order's own side (nobody to trade with, as at a circuit).
    """
    key = (symbol, exchange)
    depth = _books.get(key)
    if depth is None:
        try:
            depth = _fetch_depth(symbol, exchange)
        except Exception:
            logger.exception(f"Could not read depth for {symbol}; filling without it")
            return None
        if not isinstance(depth, dict):
            return None
        _books[key] = depth
    if depth.get("synthetic_book"):
        return None
    bids, asks = _side(depth.get("bids")), _side(depth.get("asks"))
    if not bids and not asks:
        return None
    return tuple(sorted(asks) if action == "BUY" else sorted(bids, reverse=True))


def take(
    key: tuple[str, str, str], levels: tuple, action: str, limit: Decimal | None, wanted: int
) -> tuple[int, Decimal | None]:
    """(quantity, average price) ``wanted`` can get from ``levels`` within ``limit`` (None: market)."""
    seen, used = _taken.get(key, (None, 0))
    skip = used if seen == levels else 0
    got, value = 0, Decimal("0")
    for price, size in levels:
        if limit is not None and (price > limit if action == "BUY" else price < limit):
            break
        gone = min(skip, size)
        skip -= gone
        quantity = min(size - gone, wanted - got)
        got += quantity
        value += price * quantity
        if got == wanted:
            break
    return got, (value / got).quantize(Decimal("0.01")) if got else None


def mark_taken(key: tuple[str, str, str], levels: tuple, quantity: int) -> None:
    """Record a committed fill against the levels it took."""
    seen, used = _taken.get(key, (None, 0))
    _taken[key] = (levels, quantity + (used if seen == levels else 0))


def reset() -> None:
    """Forget every book (tests)."""
    _books.clear()
    _taken.clear()
