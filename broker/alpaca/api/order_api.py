"""Alpaca order execution — place, cancel, books, positions."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from broker.alpaca.api._http import alpaca_request
from broker.alpaca.api.baseurl import trade_base
from broker.alpaca.mapping.order_data import normalize_us_symbol, transform_openalgo_order
from utils.logging import get_logger

logger = get_logger(__name__)


class _HttpResponse:
    def __init__(self, status_code: int, text: str):
        self.status = status_code
        self.status_code = status_code
        self.text = text


def _trade_url(path: str) -> str:
    base = trade_base().rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    return base + path


def get_order_book(auth):  # noqa: ANN001
    # Raise on failure, like funds: an empty list reads as "no orders", which an outage must not say.
    # limit=500 is Alpaca's maximum; the default is 50, which silently truncated a busy day's book.
    status, payload = alpaca_request(
        "GET", _trade_url("/v2/orders"), auth, params={"status": "all", "limit": 500}
    )
    if status >= 400 or not isinstance(payload, list):
        raise RuntimeError(f"Alpaca order book fetch failed ({status}): {payload}")
    return payload


def get_trade_book(auth):  # noqa: ANN001
    """Today's fills (New York date), every page: a trade book is the day's, and callers sum it."""
    today = datetime.now(ZoneInfo("America/New_York")).replace(hour=0, minute=0, second=0, microsecond=0)
    params = {"activity_types": "FILL", "after": today.isoformat(), "page_size": 100}
    fills: list = []
    while True:
        status, payload = alpaca_request("GET", _trade_url("/v2/account/activities"), auth, params=params)
        if status >= 400 or not isinstance(payload, list):
            raise RuntimeError(f"Alpaca trade book fetch failed ({status}): {payload}")
        fills += [row for row in payload if row.get("activity_type") == "FILL"]
        if len(payload) < 100:
            return fills
        params = {**params, "page_token": payload[-1]["id"]}


def get_positions(auth):  # noqa: ANN001
    status, payload = alpaca_request("GET", _trade_url("/v2/positions"), auth)
    if status >= 400:
        logger.error("Alpaca positions error: %s", payload)
        return {"status": "error", "message": str(payload)}
    if isinstance(payload, list):
        for row in payload:
            if isinstance(row, dict) and "exchange" not in row:
                row["exchange"] = "NASDAQ"
        return payload
    return {"status": "error", "message": "Alpaca positions response must be a list"}


def get_holdings(auth):  # noqa: ANN001
    return get_positions(auth)


def place_order_api(data, auth):  # noqa: ANN001
    body = transform_openalgo_order(data)
    url = _trade_url("/v2/orders")
    status, payload = alpaca_request("POST", url, auth, json_body=body)
    res = _HttpResponse(status, json.dumps(payload))
    orderid = payload.get("id") if isinstance(payload, dict) else None
    if status >= 400:
        logger.error("Alpaca place order failed: %s", payload)
    return res, payload, orderid


def cancel_order(orderid, auth):  # noqa: ANN001
    url = _trade_url(f"/v2/orders/{orderid}")
    status, payload = alpaca_request("DELETE", url, auth)
    # Alpaca acks a cancel with 204 and no content; a 200 carrying a body is something else.
    if status in (200, 204) and not payload:
        return {"status": "success", "orderid": orderid}, 200
    message = (payload.get("message") if isinstance(payload, dict) else None) or "Failed to cancel order"
    return {"status": "error", "message": message}, status if status >= 300 else 500


def close_position(symbol, auth):  # noqa: ANN001
    clean = normalize_us_symbol(symbol)
    url = _trade_url(f"/v2/positions/{clean}")
    status, payload = alpaca_request("DELETE", url, auth)
    return status, payload


def _bulk_delete(path: str, auth) -> list:  # noqa: ANN001
    """Alpaca's bulk DELETE answers 207 with one {status, ...} per item. Anything else is a failure."""
    status, payload = alpaca_request("DELETE", _trade_url(path), auth)
    if status >= 300 or not isinstance(payload, list):
        raise RuntimeError(f"Alpaca DELETE {path} failed ({status}): {payload}")
    return payload


def _accepted(item: dict) -> bool:
    return 200 <= int(item.get("status") or 0) < 300


def close_all_positions(current_api_key, auth):  # noqa: ANN001
    """Success only when Alpaca accepted the square-off of every open position."""
    try:
        results = _bulk_delete("/v2/positions", auth)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return {"status": "error", "message": str(exc)}, 502
    failed = [str(item.get("symbol")) for item in results if not _accepted(item)]
    if failed:
        message = f"Could not square off, still open: {', '.join(failed)}"
        logger.error("Alpaca close all: %s", message)
        return {"status": "error", "message": message}, 502
    message = "All Open Positions Squared Off" if results else "No Open Positions Found"
    return {"status": "success", "message": message}, 200


def cancel_all_orders_api(data, auth):  # noqa: ANN001
    """(cancelled ids, failed ids). Raises when the request itself failed, never an empty success."""
    results = _bulk_delete("/v2/orders", auth)
    cancelled = [item.get("id") for item in results if _accepted(item)]
    failed = [item.get("id") for item in results if not _accepted(item)]
    return cancelled, failed
