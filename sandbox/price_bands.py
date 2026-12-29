"""
Price bands and locked circuits (fork, Trade D699).

The band is what the broker's quote says it is (``upper_circuit``, ``lower_circuit``). A quote
without them leaves the order as it was: a percentage is never guessed.
"""

from decimal import Decimal

from utils.thread_safe_cache import LockedTTLCache

# ponytail: an F&O operating range can move intraday, so a band read here may be a minute old
_cache = LockedTTLCache(maxsize=512, ttl=60)


def _band(quote, key: str) -> Decimal | None:
    try:
        value = Decimal(str(quote.get(key) or 0))
    except ArithmeticError:
        return None
    return value if value > 0 else None


def of(symbol: str, exchange: str) -> dict:
    """The broker's band for a contract, for an order with no quote of its own; {} when unknown."""
    bands = _cache.get((symbol, exchange))
    if bands is None:
        from sandbox.execution_engine import ExecutionEngine

        quote = ExecutionEngine()._fetch_quote(symbol, exchange) or {}
        bands = {k: quote[k] for k in ("upper_circuit", "lower_circuit") if _band(quote, k)}
        _cache[(symbol, exchange)] = bands
    return bands


def refusal(symbol: str, exchange: str, *prices) -> str | None:
    """Why the exchange would refuse these prices (a falsy one is none), else None."""
    prices = [Decimal(str(price)) for price in prices if price]
    if not prices:
        return None
    bands = of(symbol, exchange)
    upper, lower = _band(bands, "upper_circuit"), _band(bands, "lower_circuit")
    for price in prices:
        if (upper and price > upper) or (lower and price < lower):
            limits = (
                f"{float(lower or 0):g} - {float(upper):g}" if upper else f"from {float(lower):g}"
            )
            return f"Price {float(price):g} is outside today's price band {limits}"
    return None


def circuit_locked(action: str, quote) -> bool:
    """True at the circuit with no one shown on the other side: a BUY at the upper, a SELL at the lower."""
    ltp = _band(quote, "ltp")
    band = _band(quote, "upper_circuit" if action == "BUY" else "lower_circuit")
    if not ltp or not band or _band(quote, "ask" if action == "BUY" else "bid"):
        return False
    return ltp >= band if action == "BUY" else ltp <= band


def reset() -> None:
    """Forget every band (tests)."""
    _cache.clear()
