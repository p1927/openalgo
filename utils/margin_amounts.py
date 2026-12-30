"""Money a broker's margin answer states: read in full, or unknown (None). Never a 0 for a gap (D836)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any


def known_amount(value: Any) -> float | None:
    """`value` as a finite number ("1,234.50" included), else None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value.replace(",", "") if isinstance(value, str) else value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def known_sum(values: Iterable[Any]) -> float | None:
    """The sum of every value, or None when any is unknown or there are none."""
    amounts = [known_amount(value) for value in values]
    if not amounts or None in amounts:
        return None
    return sum(amounts)
