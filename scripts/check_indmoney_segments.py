"""One-command live check for backlog 2026-12-29-indmoney-absent-segment-fails-book.

Run:  INDMONEY_TOKEN=<access token> python scripts/check_indmoney_segments.py
Calls GET /portfolio/positions and /trade-book for every segment and prints the
raw reply. Verdict per query: OK (a book), EMPTY (the book code already reads it
as empty) or FAILS (the whole book would fail). Exit 0 only when no query FAILS.
A FAILS body for a segment the account lacks is the answer to send back: add its
phrase to the empty-book markers in utils/position_read.py.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

POSITION_QUERIES = [
    {"segment": s, "product": p}
    for s, prods in (
        ("derivative", ("margin", "intraday")),
        ("equity", ("cnc", "intraday")),
        ("commodity", ("margin", "intraday")),
    )
    for p in prods
]
TRADE_SEGMENTS = ("EQUITY", "DERIVATIVE", "COMMODITY")


def verdict(endpoint, result):
    """OK, EMPTY or FAILS for one reply, judged exactly as the book readers do."""
    from broker.indmoney.api.order_api import _book_rows, _position_query_failed

    if endpoint == "/portfolio/positions":
        if _position_query_failed(result):
            return "FAILS"
        return "OK" if isinstance(result, (list, dict)) and any(
            result if isinstance(result, list) else result.get("net_positions") or result.get("day_positions") or []
        ) else "EMPTY"
    rows = _book_rows(result)
    if rows is None:
        return "FAILS"
    return "OK" if rows else "EMPTY"


def main():
    from broker.indmoney.api.order_api import get_api_response

    token = os.environ["INDMONEY_TOKEN"]
    queries = [("/portfolio/positions", q) for q in POSITION_QUERIES] + [
        ("/trade-book", {"segment": s}) for s in TRADE_SEGMENTS
    ]
    failed = 0
    for endpoint, params in queries:
        result = get_api_response(endpoint, token, params=params)
        v = verdict(endpoint, result)
        failed += v == "FAILS"
        print(f"{v:6} {endpoint} {params} -> {str(result)[:300]}")
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
