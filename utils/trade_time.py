"""The trade-book time formats the broker plugins emit, and a strict reading of one."""

import re
from datetime import date, datetime
from typing import Any

TRADE_TIME_FORMATS = (
    "%d-%b-%Y %H:%M:%S",  # AngelOne: "17-Dec-2025 10:54:03"
    "%H:%M:%S %d-%m-%Y",  # Noren (Flattrade, Firstock): "09:41:01 17-12-2025"
    "%d-%m-%Y %H:%M:%S",  # XTS, Pocketful: "17-12-2025 09:41:01"
    "%d/%m/%Y %H:%M:%S",  # Tradejini: "17/12/2025 09:41:01"
)
_ISO = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d")


def parse_exact_trade_time(value: Any) -> tuple[Any, datetime] | None:
    """(which format, when) for a time in a known format, else None; nothing is guessed. Only two
    times of the same format may be ordered. A time with no date is put on today."""
    text = str(value or "").strip()
    try:
        if _ISO.match(text):
            when = datetime.fromisoformat(text)
            return ("iso", when.tzinfo is None), when
        if len(text) <= 8:
            clock = datetime.strptime(text, "%H:%M:%S").time()
            return "%H:%M:%S", datetime.combine(date.today(), clock)
    except ValueError:
        return None
    for fmt in TRADE_TIME_FORMATS:
        try:
            return fmt, datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def noren_trade_time(row: dict[str, Any]) -> tuple[str, bool]:
    """A Noren trade row's time, as "HH:MM:SS dd-mm-YYYY", and whether it may only be the order's.
    ``fltm`` is the documented fill time (its placeholder year 1980 is none); ``norentm`` is not."""
    found = parse_exact_trade_time(row.get("fltm"))
    if found and found[0] not in ("%H:%M:%S",) and found[1].year > 1980:
        return found[1].strftime("%H:%M:%S %d-%m-%Y"), False
    return str(row.get("norentm") or ""), True


def noren_fill(row: dict[str, Any]) -> tuple[Any, Any]:
    """A Noren trade row's (quantity, price) as sent. Each row is one fill (``flqty``/``flprc``);
    ``qty``/``avgprc`` are the whole order's, read only when a row has no fill field (#2464)."""
    quantity, price = row.get("flqty"), row.get("flprc")
    return (
        row.get("qty", 0) if quantity is None else quantity,
        row.get("avgprc", 0) if price is None else price,
    )
