"""Trade-owned sidecar for the sandbox margin rule (the ONE margin rule; D306).

`FundManager.calculate_margin_required` is the single place a margin is computed. The sandbox reserves
it, and the simulator's `/margincalculator` estimate (`broker/stock_simulator/api/margin_api.py`, which
the risk gate and the nautilus preflight read) calls the same function, so the two cannot disagree.

Paper-trading approximation, NOT SPAN. Per product class:
- equity / long option / non-equity-derivative futures (MCX, CDS, ...): traded value / leverage
  (`equity_*_leverage`, `futures_leverage`, `option_buy_leverage`). A long option therefore costs its
  premium at the default leverage of 1.
- NFO/BFO futures: the larger of value / `futures_leverage` and the exchange floor x value.
- short option: the larger of max(premium, strike x quantity / `option_sell_notional_leverage`) and, on
  NFO/BFO, premium + exchange floor x (strike notional + premium).
- short index option sold on its expiry day: plus 2% of the strike notional (`expiry_day_elm`).
The sandbox Leverage page can only raise an NSE/BSE/NFO/BFO margin above the floor, never lower it.
So an NFO/BFO option buy blocks the whole premium (SEBI/HO/MRD/TPD-1/P/CIR/2024/132), an intraday cash
trade at least a fifth of its value (SEBI peak margin: VaR+ELM, minimum 20%) and delivery all of it.

Exchange floor = NSE Clearing's published minimum SPAN price scan range plus the extreme loss margin
(D840 has the sources): index 9.3% + 2%, index option over 9 months to expiry 17.7% + 5%, stock
14.2% + 3.5%.
ponytail: these are the minimums. Real SPAN widens with volatility and adds a volatility scan, and no
hedge between legs is offset (a spread blocks as two naked shorts); MCX/CDS have no floor here.

Open mark-to-market losses are not spendable either: `FundManager.open_loss`.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from utils.constants import INDEX_DERIVATIVE_UNDERLYINGS

#: Least of its value an NSE/BSE cash trade blocks: intraday (MIS), and anything carried.
INTRADAY_CASH_FLOOR = Decimal("0.2")
DELIVERY_CASH_FLOOR = Decimal("1")

#: (price scan range floor, extreme loss margin) as shares of the underlying, D840.
INDEX_FLOOR = Decimal("0.093") + Decimal("0.02")
LONG_DATED_INDEX_OPTION_FLOOR = Decimal("0.177") + Decimal("0.05")
STOCK_FLOOR = Decimal("0.142") + Decimal("0.035")
LONG_DATED_DAYS = 270  # "more than 9 months to expiry", taken short so it errs high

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


def _is_index(symbol: str) -> bool:
    underlying = re.match(r"(.+?)\d{2}[A-Z]{3}\d{2}", symbol)
    return bool(underlying) and underlying.group(1) in INDEX_DERIVATIVE_UNDERLYINGS


def exchange_floor(symbol: str, exchange: str, option: bool) -> Decimal:
    """The published minimum margin rate of an NFO/BFO future or short option, else zero.

    Anything not known to be an index is charged the higher stock rate, and an index option whose
    expiry cannot be read the long-dated one: unknown never lowers a margin.
    """
    from broker.stock_simulator.api.expiry_reference import expiry_reference_date
    from sandbox.position_manager import parse_expiry_from_symbol

    if exchange not in ("NFO", "BFO"):
        return Decimal("0")
    if not _is_index(symbol):
        return STOCK_FLOOR
    if not option:
        return INDEX_FLOOR
    expiry = parse_expiry_from_symbol(symbol, exchange)
    if expiry is None or (expiry - expiry_reference_date(None)).days > LONG_DATED_DAYS:
        return LONG_DATED_INDEX_OPTION_FLOOR
    return INDEX_FLOOR


def short_option_margin(
    strike, quantity: int, premium_value: Decimal, notional_leverage, floor: Decimal
) -> Decimal:
    """The larger of the leverage rule (never below the premium) and premium + the exchange floor.

    The floor is charged on strike notional plus premium: an in-the-money call's underlying is
    above its strike by no more than its premium.
    """
    strike_d = _finite_decimal(strike, "strike")
    lev = _finite_decimal(notional_leverage, "option_sell_notional_leverage")
    if strike_d <= 0:
        raise MarginRuleError(f"short option has no usable strike ({strike!r})")
    if lev <= 0:
        raise MarginRuleError(
            f"option_sell_notional_leverage {notional_leverage!r} must be above zero"
        )
    notional = strike_d * quantity
    return max(premium_value, notional / lev, premium_value + floor * (notional + premium_value))


def expiry_day_elm(symbol: str, exchange: str, strike, quantity: int) -> Decimal:
    """The extra margin a short index option carries on its expiry day, else zero.

    Blocked when the order is placed; for a short carried into its expiry day it is held back
    from available margin instead (`FundManager._unpaid_expiry_elm`).
    """
    from broker.stock_simulator.api.expiry_reference import expiry_reference_date
    from sandbox.position_manager import parse_expiry_from_symbol

    if exchange not in ("NFO", "BFO") or not _is_index(symbol):
        return Decimal("0")
    today = expiry_reference_date(None)
    if today < EXPIRY_DAY_ELM_FROM or parse_expiry_from_symbol(symbol, exchange) != today:
        return Decimal("0")
    return _finite_decimal(strike, "strike") * quantity * EXPIRY_DAY_ELM_RATE
