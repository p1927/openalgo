"""Trade-owned sidecar for the sandbox margin rule (the ONE margin rule; D306).

`FundManager.calculate_margin_required` is the single place a margin is computed. The sandbox reserves
it, and the simulator's `/margincalculator` estimate (`broker/stock_simulator/api/margin_api.py`, which
the risk gate and the nautilus preflight read) calls the same function, so the two cannot disagree.

Paper-trading approximation, NOT SPAN. Per product class:
- equity / futures / long option: traded value / leverage (`equity_*_leverage`, `futures_leverage`,
  `option_buy_leverage`). A long option therefore costs its premium at the default leverage of 1.
- short option: max(premium, strike x quantity / `option_sell_notional_leverage`). Default 16 = 6.25% of
  the strike notional (about 1.1 lakh for one NIFTY lot at 24000 x 75). Tune it in the sandbox
  Leverage page (or `sandbox_config.option_sell_notional_leverage`); higher blocks less.
  ponytail: no SPAN scan risk, no hedge offsets between legs; a spread blocks as two naked shorts.
- short index option sold on its expiry day: plus 2% of the strike notional (`expiry_day_elm`).

Open mark-to-market losses are not spendable either: `FundManager.open_loss`.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from utils.constants import INDEX_DERIVATIVE_UNDERLYINGS

#: SEBI/HO/MRD/TPD-1/P/CIR/2024/132: additional ELM on short index options on their expiry day.
EXPIRY_DAY_ELM_FROM = date(2024, 11, 20)
EXPIRY_DAY_ELM_RATE = Decimal("0.02")


class MarginRuleError(ValueError):
    """The margin cannot be priced (D410: fail loud, never a zero or a floor)."""


def _finite_decimal(value, what: str) -> Decimal:
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise MarginRuleError(f"{what} {value!r} is not a number") from None
    if not out.is_finite():
        raise MarginRuleError(f"{what} {value!r} is not finite")
    return out


def positive_price(price) -> Decimal:
    """`price` as a finite Decimal > 0, else MarginRuleError (NaN, inf, zero, negative, junk)."""
    out = _finite_decimal(price, "price")
    if out <= 0:
        raise MarginRuleError(f"price {price!r} must be above zero")
    return out


def short_option_margin(strike, quantity: int, premium_value: Decimal, notional_leverage) -> Decimal:
    """Strike notional / leverage, never below the premium value."""
    strike_d = _finite_decimal(strike, "strike")
    lev = _finite_decimal(notional_leverage, "option_sell_notional_leverage")
    if strike_d <= 0:
        raise MarginRuleError(f"short option has no usable strike ({strike!r})")
    if lev <= 0:
        raise MarginRuleError(f"option_sell_notional_leverage {notional_leverage!r} must be above zero")
    return max(premium_value, strike_d * quantity / lev)


def expiry_day_elm(symbol: str, exchange: str, strike, quantity: int) -> Decimal:
    """The extra margin a short index option carries on its expiry day, else zero.

    Blocked when the order is placed; for a short carried into its expiry day it is held back
    from available margin instead (`FundManager._unpaid_expiry_elm`).
    """
    from broker.stock_simulator.api.expiry_reference import expiry_reference_date
    from sandbox.position_manager import parse_expiry_from_symbol

    underlying = re.match(r"([A-Z]+?(?:50)?)\d{2}[A-Z]{3}\d{2}", symbol)
    if exchange not in ("NFO", "BFO") or not underlying:
        return Decimal("0")
    if underlying.group(1) not in INDEX_DERIVATIVE_UNDERLYINGS:
        return Decimal("0")
    today = expiry_reference_date(None)
    if today < EXPIRY_DAY_ELM_FROM or parse_expiry_from_symbol(symbol, exchange) != today:
        return Decimal("0")
    return _finite_decimal(strike, "strike") * quantity * EXPIRY_DAY_ELM_RATE
