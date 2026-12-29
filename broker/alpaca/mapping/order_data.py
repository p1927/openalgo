"""OpenAlgo ↔ Alpaca order and position mapping."""

from __future__ import annotations

from utils.logging import get_logger

logger = get_logger(__name__)

_ALPACA_STATUS = {
    "new": "open",
    "accepted": "open",
    "pending_new": "open",
    "partially_filled": "open",
    "filled": "complete",
    "done_for_day": "complete",
    "canceled": "cancelled",
    "expired": "cancelled",
    "replaced": "open",
    "pending_cancel": "open",
    "pending_replace": "open",
    "rejected": "rejected",
}


def normalize_us_symbol(symbol: str) -> str:
    clean = (symbol or "").strip().upper()
    return clean.replace(".", "-") if "." in clean else clean


def _price(data: dict, field: str, pricetype: str) -> str:
    """A positive price for a priced order type. Alpaca rejects a 0.0 limit/stop; fail here with the cause."""
    value = float(data.get(field) or 0)
    if value <= 0:
        raise ValueError(f"{pricetype} order needs a positive {field}, got {data.get(field)!r}")
    return str(value)


def transform_openalgo_order(data: dict) -> dict:
    """Map OpenAlgo place-order payload to Alpaca POST /v2/orders body.

    An unknown ``pricetype`` raises: it used to fall through to a MARKET order, an order that fills
    at any price because the caller mistyped a price type.
    """
    pricetype = (data.get("pricetype") or "MARKET").upper()
    body: dict = {
        "symbol": normalize_us_symbol(data["symbol"]),
        "qty": str(int(data["quantity"])),
        "side": data["action"].lower(),
        "time_in_force": "day",
    }

    if pricetype == "MARKET":
        body["type"] = "market"
    elif pricetype == "LIMIT":
        body["type"] = "limit"
        body["limit_price"] = _price(data, "price", pricetype)
    elif pricetype == "SL":
        body["type"] = "stop_limit"
        body["limit_price"] = _price(data, "price", pricetype)
        body["stop_price"] = _price(data, "trigger_price", pricetype)
    elif pricetype == "SL-M":
        body["type"] = "stop"
        body["stop_price"] = _price(data, "trigger_price", pricetype)
    else:
        raise ValueError(f"unsupported pricetype {pricetype!r} for Alpaca (MARKET, LIMIT, SL, SL-M)")

    return body


def _map_product(exchange: str) -> str:
    return "CNC"


_PRICETYPE = {"market": "MARKET", "limit": "LIMIT", "stop": "SL-M", "stop_limit": "SL"}


def _rows(data) -> list[dict]:  # noqa: ANN001
    return [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []


def map_order_data(order_data):  # noqa: ANN001
    """Alpaca orders as OpenAlgo order-book rows."""
    mapped = []
    for order in _rows(order_data):
        exchange = (order.get("exchange") or "NASDAQ").upper()
        status_raw = (order.get("status") or "").lower()
        mapped.append(
            {
                "symbol": order.get("symbol") or "",
                "exchange": exchange,
                "action": (order.get("side") or "").upper(),
                "quantity": int(float(order.get("qty") or 0)),
                "filled_quantity": int(float(order.get("filled_qty") or 0)),
                "price": float(order.get("limit_price") or order.get("filled_avg_price") or 0),
                "trigger_price": float(order.get("stop_price") or 0),
                "pricetype": _PRICETYPE.get(order.get("type") or "market", order.get("type")),
                "product": _map_product(exchange),
                "orderid": order.get("id") or "",
                "order_status": _ALPACA_STATUS.get(status_raw, status_raw),
                "timestamp": order.get("submitted_at") or order.get("created_at") or "",
            }
        )
    return mapped


def calculate_order_statistics(orders):  # noqa: ANN001
    def count(key: str, value: str) -> int:
        return sum(1 for order in orders if order[key] == value)

    return {
        "total_buy_orders": count("action", "BUY"),
        "total_sell_orders": count("action", "SELL"),
        "total_completed_orders": count("order_status", "complete"),
        "total_open_orders": count("order_status", "open"),
        "total_rejected_orders": count("order_status", "rejected"),
    }


def transform_order_data(orders):  # noqa: ANN001
    return orders


def map_trade_data(trade_data):  # noqa: ANN001
    return _rows(trade_data)


def transform_tradebook_data(trades):  # noqa: ANN001
    """Alpaca FILL activities (one row per fill) as OpenAlgo trade-book rows."""
    rows = []
    for trade in trades:
        quantity = float(trade.get("qty") or 0)
        price = float(trade.get("price") or 0)
        rows.append(
            {
                "symbol": trade.get("symbol") or "",
                "exchange": "NASDAQ",
                "product": _map_product("NASDAQ"),
                # "sell_short" is a sell.
                "action": "BUY" if (trade.get("side") or "").lower() == "buy" else "SELL",
                "quantity": int(quantity),
                "average_price": price,
                "trade_value": quantity * price,
                "orderid": trade.get("order_id") or "",
                "tradeid": trade.get("id") or "",
                "timestamp": trade.get("transaction_time") or "",
            }
        )
    return rows


def map_position_data(position_data):  # noqa: ANN001
    # Raw rows: transform_positions_data reads Alpaca's own fields. Mapping them as orders
    # first read every position as quantity 0 at price 0.
    return _rows(position_data)


def map_portfolio_data(holdings_data):  # noqa: ANN001
    return transform_positions_data(holdings_data)


def calculate_portfolio_statistics(holdings):  # noqa: ANN001
    value = sum(row["ltp"] * row["quantity"] for row in holdings)
    cost = sum(row["average_price"] * row["quantity"] for row in holdings)
    pnl = sum(row["pnl"] for row in holdings)
    return {
        "totalholdingvalue": value,
        "totalinvvalue": cost,
        "totalprofitandloss": pnl,
        "totalpnlpercentage": pnl / abs(cost) * 100 if abs(cost) else 0,
    }


def transform_holdings_data(holdings):  # noqa: ANN001
    rows = []
    for row in holdings:
        cost = abs(row["average_price"] * row["quantity"])
        rows.append({**row, "pnlpercent": row["pnl"] / cost * 100 if cost else 0.0})
    return rows


def transform_positions_data(positions_data):  # noqa: ANN001
    if positions_data is None:
        return []
    if not isinstance(positions_data, list):
        return []

    rows = []
    for pos in positions_data:
        if not isinstance(pos, dict):
            continue
        # Alpaca reports a short position's qty already negative, so negating it again read every
        # short as a long: take the magnitude and let `side` decide the sign.
        qty_raw = abs(float(pos.get("qty") or 0))
        side = (pos.get("side") or "").lower()
        signed_qty = int(qty_raw) if side != "short" else -int(qty_raw)
        exchange = (pos.get("exchange") or "NASDAQ").upper()
        rows.append(
            {
                "symbol": pos.get("symbol") or pos.get("tradingSymbol") or "",
                "exchange": exchange,
                "product": _map_product(exchange),
                "quantity": signed_qty,
                "average_price": float(pos.get("avg_entry_price") or pos.get("average_price") or 0),
                "ltp": float(pos.get("current_price") or pos.get("ltp") or 0),
                "pnl": float(pos.get("unrealized_pl") or pos.get("pnl") or 0),
            }
        )
    return rows
