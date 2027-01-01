"""One-command live check that a broker's order book states a filled quantity (backlog 2026-12-30-order-book-filled-quantity-field-unverified).

Run against a logged-in broker that has at least one completed order today:
    OPENALGO_API_KEY=... python scripts/check_orderbook_fill.py [host]
PASS means every complete row carries filled_quantity equal to its quantity and every stated
filled_quantity is a number between 0 and the quantity (so the plugin's field name is right).
FAIL names each row to inspect; a plugin that FAILs has the wrong or no field name. Run once per broker.
"""

import os
import sys


def problems(reply):
    """Every reason this orderbook reply does not prove the fill field name (empty list = proven)."""
    if not isinstance(reply, dict) or reply.get("status") != "success":
        return [f"orderbook call did not succeed: {reply!r}"]
    rows = (reply.get("data") or {}).get("orders")
    if not isinstance(rows, list):
        return ["data.orders is not a list"]
    found, proven = [], False
    for i, row in enumerate(rows):
        try:
            qty = float(row.get("quantity"))
        except (TypeError, ValueError):
            found.append(f"row {i}: quantity {row.get('quantity')!r} is not numeric")
            continue
        filled = row.get("filled_quantity")
        if filled is None:
            if row.get("order_status") == "complete":
                found.append(f"row {i}: complete but no filled_quantity (field name unknown to the plugin)")
            continue
        try:
            ok = 0 <= float(filled) <= qty
        except (TypeError, ValueError):
            ok = False
        if not ok:
            found.append(f"row {i}: filled_quantity {filled!r} is not within 0..{qty:g}")
        elif row.get("order_status") == "complete":
            if float(filled) != qty:
                found.append(f"row {i}: complete but filled_quantity {filled!r} != quantity {qty:g}")
            else:
                proven = True
    if not found and not proven:
        found.append("no complete row in the book: place and fill a small order first")
    return found


def main():
    from openalgo import api

    client = api(api_key=os.environ["OPENALGO_API_KEY"], host=sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000")
    found = problems(client.orderbook())
    print("FAIL: " + "; ".join(found) if found else "PASS")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
