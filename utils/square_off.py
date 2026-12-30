"""One order for every broker's close-all (Trade): derivative buy-backs go first, and once one is
not accepted the derivative longs are not sold, so selling a hedge never leaves a naked short."""

import re

_OPTION = re.compile(r"^(.+?)\d{2}[A-Z]{3}\d{2}[\d.]+(CE|PE)$")


def option_group(symbol: str, exchange: str) -> tuple[str, str, str] | None:
    """``(underlying, exchange, CE|PE)`` of an option symbol, or None: longs cover shorts within one group."""
    match = _OPTION.match(str(symbol or "").strip().upper())
    return (match[1], str(exchange or "").strip().upper(), match[2]) if match else None


def hedge_held_message(symbol: str) -> str:
    """For a close-all that kept a long (Trade D743)."""
    return f"{symbol}: not sold, a short it covers is not yet bought back. Buy the short back first"


# Everything else, an unknown exchange included, is treated as a derivative.
_CASH = frozenset(
    ("NSE", "BSE", "NSECM", "BSECM", "NSE_CM", "BSE_CM", "NSE_EQ", "BSE_EQ", "NSEEQ", "BSEEQ")
)


class SquareOff:
    """Iterate a position book in square-off order and report each order with sent().

    quantity(row) is the signed net quantity, exchange(row) the row's exchange or segment.
    """

    def __init__(self, rows, quantity, exchange=None):
        self._rows, self._quantity, self._exchange = list(rows), quantity, exchange
        self._row = None
        self._uncovered = False
        self.refused = 0
        self.held = []  # long rows not sold

    def _side(self, row) -> int:
        """-1 for a derivative short, 1 for a derivative long, 0 for cash, flat or unreadable."""
        try:
            net = float(self._quantity(row) or 0)
        except Exception:  # the broker's own loop handles a bad row
            return 0
        try:
            exchange = str(self._exchange(row)).upper() if self._exchange else ""
        except Exception:
            exchange = ""
        if not net or exchange in _CASH:
            return 0
        return 1 if net > 0 else -1

    def __iter__(self):
        for row in sorted(self._rows, key=lambda r: self._side(r) >= 0):  # stable
            if self._uncovered and self._side(row) > 0:
                self.held.append(row)
                continue
            self._row = row
            yield row

    def sent(self, accepted) -> None:
        """Report the current row's order; anything falsy means it was not accepted."""
        if not accepted:
            self.refused += 1
            self._uncovered = self._uncovered or self._side(self._row) < 0

    def held_message(self) -> str:
        return (
            f"{len(self.held)} long position(s) were not sold, "
            "a short they may cover was not bought back."
        )

    def problem(self) -> str:
        """The answer for a close-all with any order not accepted: never report that as success."""
        held = f"{self.held_message()} " if self.held else ""
        return (
            f"Not every position was squared off: {self.refused} order(s) were not accepted. "
            f"{held}Check your positions."
        )
