"""Alpaca market data — quotes, history, multiquotes."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import pandas as pd

from broker.alpaca.api._http import alpaca_request
from broker.alpaca.api.baseurl import data_base, data_feed
from broker.alpaca.mapping.order_data import normalize_us_symbol
from utils.logging import get_logger

logger = get_logger(__name__)

_TIMEFRAME_MAP = {
    "1m": "1Min",
    "5m": "5Min",
    "15m": "15Min",
    "30m": "30Min",
    "1h": "1Hour",
    "60m": "1Hour",
    "D": "1Day",
    "1d": "1Day",
    "1day": "1Day",
}


_MAX_BAR_PAGES = 50  # 500k bars: a bound on the page loop, not a limit callers should reach


def _f(value, default=0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _i(value, default=0) -> int:
    try:
        return int(float(value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def _price(value) -> float | None:
    """A finite price above zero, else None: Alpaca sends ``ap: 0`` for no ask, which is not a price."""
    number = _f(value, None)
    return number if number is not None and math.isfinite(number) and number > 0 else None


class BrokerData:
    def __init__(self, auth_token: str, feed_token: str | None = None) -> None:
        self.auth_token = auth_token

    def get_quotes(self, symbol: str, exchange: str) -> dict[str, Any]:
        clean = normalize_us_symbol(symbol)
        feed = data_feed()
        url = f"{data_base()}/v2/stocks/{clean}/snapshot"
        status, payload = alpaca_request(
            "GET", url, self.auth_token, params={"feed": feed}
        )
        if status >= 400 or not isinstance(payload, dict):
            raise Exception(f"Alpaca snapshot failed ({status}): {payload}")

        quote = payload.get("latestQuote") or {}
        trade = payload.get("latestTrade") or {}
        daily = payload.get("dailyBar") or payload.get("minuteBar") or {}

        bid = quote.get("bp")
        ask = quote.get("ap")
        ltp = _price(trade.get("p"))
        if ltp is None:
            sides = [side for side in (_price(bid), _price(ask)) if side is not None]
            ltp = sum(sides) / len(sides) if sides else None
        if ltp is None:
            # No trade and no quote: a 0.0 "price" would read as a real quote downstream.
            raise Exception(f"Alpaca snapshot for {clean} carries no trade or quote price")

        return {
            "ltp": ltp,
            "bid": _f(bid),
            "ask": _f(ask),
            "open": _f(daily.get("o")),
            "high": _f(daily.get("h")),
            "low": _f(daily.get("l")),
            "close": _f(daily.get("c")),
            "volume": _i(daily.get("v")),
            "exchange": exchange.upper(),
            "symbol": clean,
        }

    def get_multiquotes(self, symbols: list[dict[str, str]]) -> list[dict[str, Any]]:
        results = []
        for item in symbols:
            symbol = item.get("symbol", "")
            exchange = item.get("exchange", "NASDAQ")
            try:
                quote = self.get_quotes(symbol, exchange)
                results.append({"symbol": symbol, "exchange": exchange, "data": quote})
            except Exception as exc:
                logger.exception("Alpaca multiquote failed for %s", symbol)
                results.append({"symbol": symbol, "exchange": exchange, "error": str(exc)})
        return results

    def get_history(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        clean = normalize_us_symbol(symbol)
        if interval not in _TIMEFRAME_MAP:
            # An unknown interval used to be served as daily bars: the caller got a wrong series, not an error.
            raise ValueError(f"unsupported Alpaca interval {interval!r}; use one of {list(_TIMEFRAME_MAP)}")
        timeframe = _TIMEFRAME_MAP[interval]
        feed = data_feed()
        url = f"{data_base()}/v2/stocks/{clean}/bars"
        params = {
            "timeframe": timeframe,
            "start": f"{start_date[:10]}T00:00:00Z",
            "end": f"{end_date[:10]}T23:59:59Z",
            "limit": 10000,
            "feed": feed,
            "adjustment": "split",
        }
        # Follow next_page_token: one page is 10000 bars (~25 trading days of 1Min), and a longer range
        # was silently cut off at the page boundary.
        bars: list = []
        for _page in range(_MAX_BAR_PAGES):
            status, payload = alpaca_request("GET", url, self.auth_token, params=params)
            if status >= 400:
                raise Exception(f"Alpaca history failed ({status}): {payload}")
            if isinstance(payload, dict):
                bars.extend(payload.get("bars") or [])
            token = payload.get("next_page_token") if isinstance(payload, dict) else None
            if not token:
                break
            params = {**params, "page_token": token}
        else:
            raise Exception(f"Alpaca history for {clean} exceeds {_MAX_BAR_PAGES} pages; narrow the date range")
        rows = []
        for bar in bars:
            ts = bar.get("t")
            prices = [_price(bar.get(key)) for key in ("o", "h", "l", "c")]
            if None in prices:  # a zero bar would be read as a crash to nothing by every indicator
                raise Exception(f"Alpaca history for {clean}: bar {ts} has no usable price")
            rows.append(
                {
                    "timestamp": ts,
                    "open": prices[0],
                    "high": prices[1],
                    "low": prices[2],
                    "close": prices[3],
                    "volume": _i(bar.get("v")),
                }
            )
        if not rows:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
        frame = pd.DataFrame(rows)
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], errors="coerce", utc=True)
        return frame.dropna(subset=["timestamp"])

    def get_intervals(self) -> list[str]:
        return list(_TIMEFRAME_MAP.keys())
