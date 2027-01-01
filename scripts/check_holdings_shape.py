"""One-command live check for CNC support (backlog 2026-12-30-strategy-kit-cnc-forgotten).

Run against a logged-in broker:  OPENALGO_API_KEY=... python scripts/check_holdings_shape.py [host]
PASS means holdings() rows carry symbol, exchange and a numeric quantity, the
figures CNC support needs to count delivery shares. Run once per broker.
"""

import os
import sys

REQUIRED = ("symbol", "exchange", "quantity")


def problems(reply):
    """Every reason this holdings reply cannot back CNC tracking (empty list = usable)."""
    if not isinstance(reply, dict) or reply.get("status") != "success":
        return [f"holdings call did not succeed: {reply!r}"]
    rows = (reply.get("data") or {}).get("holdings")
    if not isinstance(rows, list):
        return ["data.holdings is not a list"]
    found = []
    for i, row in enumerate(rows):
        for field in REQUIRED:
            if row.get(field) in (None, ""):
                found.append(f"row {i}: missing {field}")
        try:
            float(row.get("quantity"))
        except (TypeError, ValueError):
            found.append(f"row {i}: quantity {row.get('quantity')!r} is not numeric")
    return found


def main():
    from openalgo import api

    client = api(api_key=os.environ["OPENALGO_API_KEY"], host=sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000")
    found = problems(client.holdings())
    print("FAIL: " + "; ".join(found) if found else "PASS")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
