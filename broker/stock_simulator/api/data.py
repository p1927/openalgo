"""Replay-backed market data for stock_simulator broker."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pandas as pd

from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path
from utils.logging import get_logger

logger = get_logger(__name__)

_INTRADAY_MINUTES: dict[str, int] = {
    "1m": 1,
    "1minute": 1,
    "5m": 5,
    "5minute": 5,
    "15m": 15,
    "15minute": 15,
    "30m": 30,
    "30minute": 30,
    "1h": 60,
    "60m": 60,
    "60minute": 60,
}


def _epoch_seconds(value: Any) -> Any:
    """A history timestamp as OpenAlgo's epoch seconds; a naive time or bare date is IST."""
    if not isinstance(value, str):
        return value
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("Asia/Kolkata")
    return int(stamp.timestamp())


class BrokerData:
    timeframe_map = {
        "1m": "1minute",
        "5m": "5minute",
        "15m": "15minute",
        "30m": "30minute",
        "1h": "60minute",
        "D": "1day",
    }

    def __init__(self, auth_token: str, feed_token: str | None = None) -> None:
        self.auth_token = auth_token
        ensure_trade_integrations_path()
        from trade_integrations.stock_simulator.client import StockSimulatorClient

        self._client = StockSimulatorClient()

    def get_quotes(self, symbol: str, exchange: str) -> dict[str, Any]:
        result = self._client.get_quote(symbol, exchange)
        quote = result["data"]
        quote["mode"] = result["mode"]
        quote.setdefault("replay_date", None)
        return quote

    def get_multiquotes(self, symbols: list[dict[str, str]]) -> list[dict[str, Any]]:
        result = self._client.get_multiquotes(symbols)
        mode = result["mode"]
        results = result["data"]
        for item in results:
            if "data" in item:
                item["data"]["mode"] = mode
                item["data"].setdefault("replay_date", None)
        return results

    def get_option_chain(
        self,
        symbol: str,
        exchange: str,
        expiry_date: str | None = None,
        strike_count: int = 10,
        *,
        underlying_exchange: str | None = None,
    ) -> dict[str, Any]:
        spot_exchange = underlying_exchange or exchange
        if exchange in {"NFO", "BFO"} and spot_exchange == exchange:
            spot_exchange = "NSE_INDEX" if exchange == "NFO" else "BSE_INDEX"

        result = self._client.get_option_chain(
            symbol, spot_exchange, expiry_date=expiry_date, strike_count=strike_count
        )
        chain = result["data"]
        # The book of every priced leg, from the one rule the quote uses (`quotes.tick_bid_ask`).
        from trade_integrations.stock_simulator.quotes import tick_bid_ask

        for leg in chain.get("chain", []):
            for side in ("ce", "pe"):
                leg[f"{side}_bid"], leg[f"{side}_ask"] = tick_bid_ask(float(leg.get(f"{side}_ltp") or 0))
        return chain

    def get_depth(self, symbol: str, exchange: str) -> dict[str, Any]:
        """The book recorded when the quote's price was known; where none was, a one-level book marked synthetic."""
        quote = self.get_quotes(symbol, exchange)
        ltp = float(quote.get("ltp") or 0)
        depth = {
            "symbol": symbol.upper(),
            "exchange": exchange.upper(),
            "ltp": ltp,
            "ltq": 0,
            # OpenAlgo's depth contract repeats the quote's day fields; an unknown one reads 0, as from a broker.
            **{k: quote.get(k) or 0 for k in ("open", "high", "low", "prev_close", "volume")},
            "oi": quote.get("oi"),  # unknown stays unknown
            "simulated": quote.get("mode") != "live",
            "source": quote.get("source", "stock_simulator"),
            "mode": quote.get("mode"),
            "replay_date": quote.get("replay_date"),
        }
        if quote.get("stale"):  # an earlier session's close: nobody to trade with (D671)
            return {**depth, "stale": True, "totalbuyqty": 0, "totalsellqty": 0, "bids": [], "asks": []}
        # A replayed bar holds its open (`price_ts`), so a later book of that minute would show where it went (D798).
        rows = self._recorded_book(symbol, exchange, quote.get("price_ts") or quote.get("sim_ts"))
        sides = {
            side: [
                {"price": row["price"], "quantity": int(row["quantity"])}
                for row in sorted(rows, key=lambda r: r["level"])
                if row["side"] == side and (row.get("price") or 0) > 0 and (row.get("quantity") or 0) > 0
            ]
            for side in ("buy", "sell")
        }
        if sides["buy"] or sides["sell"]:
            totals = {
                name: int(rows[0].get(column) or sum(level["quantity"] for level in sides[side]))
                for name, column, side in (("totalbuyqty", "total_buy", "buy"), ("totalsellqty", "total_sell", "sell"))
            }
            return {**depth, **totals, "bids": sides["buy"], "asks": sides["sell"]}

        from trade_integrations.stock_simulator.quotes import tick_bid_ask

        bid, ask = tick_bid_ask(ltp)
        return {
            **depth,
            "totalbuyqty": 100,  # the sum of the one-level book below
            "totalsellqty": 100,
            "synthetic_book": True,  # sizes are made up: paper never part-fills against them (D679)
            "bids": [{"price": bid, "quantity": 100}],
            "asks": [{"price": ask, "quantity": 100}],
        }

    def _recorded_book(self, symbol: str, exchange: str, at: str | None) -> list[dict[str, Any]]:
        if not at:
            return []
        try:
            return self._client.get_market_depth(symbol, exchange, at=at)["data"]
        except Exception:  # noqa: BLE001 - without a book the order fills whole, as before (D698)
            logger.warning("recorded depth read failed for %s/%s", symbol, exchange, exc_info=True)
            return []

    def get_intervals(self) -> list[str]:
        return list(self.timeframe_map.keys())

    def _mode(self) -> dict[str, Any]:
        return self._client.mode()

    def get_history(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        ensure_trade_integrations_path()
        from trade_integrations.stock_simulator.master_contract import parse_openalgo_option_symbol

        # Live history only covers the underlying's own cash/index series —
        # option-chain candles aren't exposed by INDmoney's historical
        # endpoint, so options always fall through to the replay catalog
        # even when the broker is otherwise in live mode.
        # NFO/BFO hold options and futures; a future has its own bar tape, like an index or equity
        is_option = parse_openalgo_option_symbol(symbol) or (
            exchange.upper() in {"NFO", "BFO"} and not symbol.upper().endswith("FUT")
        )
        live_fetch_failed = False
        if not is_option and self._mode()["mode"] == "live":
            try:
                result = self._client.get_history(symbol, exchange, interval, start_date, end_date)
                rows = result["data"]
                if rows:
                    df = pd.DataFrame(rows)
                    df["timestamp"] = df["timestamp"].map(_epoch_seconds)
                    if "oi" not in df.columns:
                        df["oi"] = None
                    return df
            except Exception:
                live_fetch_failed = True
                logger.warning(
                    "live history fetch failed for %s/%s; falling back to replay",
                    symbol, exchange, exc_info=True,
                )

        frame = self._replay_history(symbol, exchange, interval, start_date, end_date, is_option=is_option)
        # The caller can tell recorded/replay bars served in place of a failed live fetch from a normal
        # replay answer: `frame.attrs["history_source"]`.
        frame.attrs["history_source"] = "replay_after_live_failure" if live_fetch_failed else "replay"
        return frame

    def _replay_history(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: str,
        end_date: str,
        *,
        is_option: bool,
    ) -> pd.DataFrame:
        from trade_integrations.stock_simulator.catalog import ReplayCatalog
        from trade_integrations.stock_simulator.config import load_sim_config

        interval = (interval or "D").strip()
        catalog = ReplayCatalog(load_sim_config().data_root)
        start = str(start_date)[:10]
        end = str(end_date)[:10]

        # A chart only knows the real wall-clock date, so its "last 30 days" ends after the day being
        # replayed (and the catalog is also where the live recorder writes real today's candles). Such a
        # window keeps its length and ends on the simulator's day; a window already in the simulator's
        # past is served as asked, never swapped for the replay day.
        # Only a replay has a clock to stop at: live (also after a failed live fetch) and a stopped simulator
        # serve the recorded bars as they are.
        until = None
        if self._mode()["mode"] == "replay":
            until = datetime.fromisoformat(self._client.status()["clock"]["sim_now"])
            sim_day = until.date()
            if date.fromisoformat(end) > sim_day:
                span = date.fromisoformat(end) - date.fromisoformat(start)
                start, end = (sim_day - span).isoformat(), sim_day.isoformat()

        if is_option:
            # Option candles come from the recorded bars in every mode.
            rows = self._history_options(symbol, exchange, start, end, interval, until=until)
        elif interval in _INTRADAY_MINUTES:
            rows = self._history_intraday(
                catalog, symbol, exchange, start, end, until=until, bar_minutes=_INTRADAY_MINUTES[interval]
            )
        elif interval in {"D", "1d", "1day"}:
            rows = self._history_daily(catalog, symbol, exchange, start, end, until=until)
        else:
            rows = []

        if not rows:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume", "oi"])
        partial = [
            {"timestamp": _epoch_seconds(row["timestamp"]), "missing_minutes": row.pop("missing_minutes")}
            for row in rows
            if "missing_minutes" in row
        ]
        df = pd.DataFrame(rows)
        df["timestamp"] = df["timestamp"].map(_epoch_seconds)
        if "oi" not in df.columns:
            df["oi"] = None
        if partial:
            # A candle over unrecorded minutes says so: its high, low, volume are of the minutes recorded.
            df.attrs["partial_candles"] = partial
            last = pd.Timestamp(partial[-1]["timestamp"], unit="s", tz="Asia/Kolkata")
            df.attrs["warnings"] = [
                f"{len(partial)} candle(s) are missing minutes that were never recorded, so their high, low and "
                f"volume are of the recorded minutes only (latest: {last:%Y-%m-%d %H:%M}, "
                f"{partial[-1]['missing_minutes']} minute(s))"
            ]
        return df

    def _history_options(
        self,
        symbol: str,
        exchange: str,
        start: str,
        end: str,
        interval: str,
        *,
        until: datetime | None,
    ) -> list[dict[str, Any]]:
        from trade_integrations.stock_simulator.config import load_sim_config
        from trade_integrations.stock_simulator.options.replay_store import OptionsReplayStore

        if interval in _INTRADAY_MINUTES:
            store = OptionsReplayStore(load_sim_config().data_root)
            return store.history_bars(
                symbol, exchange, start, end, until=until, bar_minutes=_INTRADAY_MINUTES[interval]
            )

        if interval not in {"D", "1d", "1day"}:
            return []

        store = OptionsReplayStore(load_sim_config().data_root)
        return store.history_bars(symbol, exchange, start, end, until=until, bar_minutes=1440)

    def _history_daily(
        self,
        catalog: Any,
        symbol: str,
        exchange: str,
        start: str,
        end: str,
        *,
        until: datetime | None,
    ) -> list[dict[str, Any]]:
        # A day's candle is the aggregate of that day's minute bars, clipped to the sim clock like the
        # intraday path. It used to be the single 15:25 minute bar (open ~ close, one minute of volume)
        # and ignored the clock, so a replay at 10:00 drew the finished close of its own day.
        from trade_integrations.stock_simulator.quotes import clip_forming_bars, unrecorded_minutes

        frame = catalog.frame(symbol, exchange, through=end)
        if frame.empty:
            return []
        day_frame = frame[(frame["day"] >= start) & (frame["day"] <= end)]
        if until is not None:
            day_frame = clip_forming_bars(day_frame, ts_column="ts_ist", until=until)
        if day_frame.empty:
            return []
        day_frame = day_frame.sort_values("ts_ist")
        # Recorder bars also carry the vendor's running day total: the day's last one is the day's volume, even
        # when a bar is unknown (a recording that started late, D506). Without it, only a whole sum is a total.
        totals = (
            day_frame.groupby("day")["volume_cum"].agg(lambda c: c.iloc[-1]) if "volume_cum" in day_frame else {}
        )
        daily = (
            day_frame.assign(volume=lambda f: pd.to_numeric(f["volume"], errors="coerce"))
            .groupby("day", sort=True)
            .agg(
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                volume=("volume", lambda v: v.sum(min_count=len(v))),  # any unknown: unknown (D410)
            )
        )
        for day, total in totals.items():
            if pd.notna(total):
                daily.loc[day, "volume"] = total
        missing = unrecorded_minutes(day_frame, exchange, ts_column="ts_ist", bar_minutes=1440, until=until)
        return [
            {
                "timestamp": day,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": int(row["volume"]) if pd.notna(row["volume"]) else None,
                "oi": None,  # these tapes record no open interest
                **({"missing_minutes": missing[day]} if day in missing else {}),
            }
            for day, row in daily.iterrows()
        ]

    def _history_intraday(
        self,
        catalog: Any,
        symbol: str,
        exchange: str,
        start: str,
        end: str,
        *,
        until: datetime | None,
        bar_minutes: int,
    ) -> list[dict[str, Any]]:
        frame = catalog.frame(symbol, exchange, through=end)
        if frame.empty:
            return []
        day_frame = frame[(frame["day"] >= start) & (frame["day"] <= end)].copy()
        if day_frame.empty:
            return []
        # Clip to the sim clock so a replay day's already-recorded but
        # not-yet-reached minutes (the catalog may hold a full day even
        # though sim_now is only partway through it) never render as
        # "future" candles ahead of where the simulator actually is.
        from trade_integrations.stock_simulator.quotes import clip_forming_bars, unrecorded_minutes

        if until is not None:
            day_frame = clip_forming_bars(day_frame, ts_column="ts_ist", until=until)
        if day_frame.empty:
            return []

        missing = unrecorded_minutes(day_frame, exchange, ts_column="ts_ist", bar_minutes=bar_minutes, until=until)
        if bar_minutes > 1:
            from trade_integrations.stock_simulator.options.replay_store import session_bucket

            bucket = session_bucket(day_frame["ts_ist"], bar_minutes)
            day_frame = (
                day_frame.assign(bucket=bucket)
                .groupby(["day", "bucket"], as_index=False)
                .agg(
                    open=("open", "first"),
                    high=("high", "max"),
                    low=("low", "min"),
                    close=("close", "last"),
                    volume=("volume", lambda v: v.sum(min_count=len(v))),
                    ts_ist=("bucket", "first"),  # a candle is stamped with its start
                )
            )

        rows: list[dict[str, Any]] = []
        for _, hit in day_frame.sort_values("ts_ist").iterrows():
            vol = hit.get("volume")
            rows.append(
                {
                    "timestamp": hit["ts_ist"].isoformat(),
                    "open": float(hit["open"]),
                    "high": float(hit["high"]),
                    "low": float(hit["low"]),
                    "close": float(hit["close"]),
                    "volume": int(vol) if vol is not None and pd.notna(vol) else None,
                    "oi": None,  # these tapes record no open interest
                }
            )
            if missing.get(hit["ts_ist"]):
                rows[-1]["missing_minutes"] = missing[hit["ts_ist"]]
        return rows
