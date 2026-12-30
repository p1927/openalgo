"""HF replay-backed master contract builder for stock_simulator broker."""

from __future__ import annotations

import time

import pandas as pd

from database.symbol import SymToken, db_session, init_db
from utils.logging import get_logger
from utils.socketio_safe import safe_emit as _safe_socketio_emit

logger = get_logger(__name__)


def delete_matching_symtoken_rows(keys: list[tuple[str, str]]) -> None:
    """Delete the simulator's own rows, plus any row holding a ``(symbol, exchange)``
    key this rebuild is about to insert, never the whole table.

    ``symtoken`` has no ``broker`` column -- OpenAlgo's normal single-broker
    deployment model never needed one -- but this fork runs the real
    ``indmoney`` broker's master contract (e.g. per-stock NFO options)
    alongside ``stock_simulator``'s own scoped rebuild in the same table. An
    unconditional ``SymToken.query.delete()`` wiped indmoney's entire download
    on every rebuild (replay start/date-change, see ``replay.py``/
    ``_mc_rebuild.py``). The simulator's rows are told apart by their synthetic
    token: all of them go, so contracts of an earlier replay day (expired, or
    not yet listed on the new day) do not survive a date change.
    """
    if not keys:
        return
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.master_contract import SYNTHETIC_TOKEN_PREFIX

    own = SymToken.query.filter(SymToken.token.like(f"{SYNTHETIC_TOKEN_PREFIX}%")).delete(synchronize_session=False)
    exchanges = {exch for _, exch in keys}
    symbols = {sym for sym, _ in keys}
    # Coarse pre-filter on indexed columns (exchange, symbol), then exact
    # (symbol, exchange) match in Python -- avoids one DELETE per row while
    # still only touching rows this rebuild actually owns.
    # In slices: SQLite binds at most 32766 variables a statement, and a wide option chain has more symbols.
    symbol_list, step = sorted(symbols), 10_000
    candidates = [
        row
        for i in range(0, len(symbol_list), step)
        for row in SymToken.query.filter(
            SymToken.exchange.in_(exchanges), SymToken.symbol.in_(symbol_list[i : i + step])
        ).all()
    ]
    key_set = set(keys)
    to_delete_ids = [row.id for row in candidates if (row.symbol, row.exchange) in key_set]
    other_rows = len(candidates) - len(to_delete_ids)
    logger.info(
        f"Deleting {own} simulator and {len(to_delete_ids)} same-key symtoken rows before "
        f"rebuild (leaving {other_rows} other rows untouched)"
    )
    for i in range(0, len(to_delete_ids), step):
        SymToken.query.filter(SymToken.id.in_(to_delete_ids[i : i + step])).delete(synchronize_session=False)
    db_session.commit()


def copy_from_dataframe(df: pd.DataFrame, *, broker: str = "stock_simulator") -> None:
    from database.master_contract_status_db import update_status

    records = df.to_dict(orient="records")
    chunk_size = 500
    total = len(records)
    inserted = 0
    for i in range(0, total, chunk_size):
        chunk = records[i : i + chunk_size]
        db_session.bulk_insert_mappings(SymToken, chunk)
        db_session.commit()
        inserted += len(chunk)
        if inserted == total or (i // chunk_size + 1) % 5 == 0:
            pct = int((inserted / total) * 100) if total else 100
            update_status(broker, "downloading", f"Importing simulator symbols: {inserted:,}/{total:,}")
            _safe_socketio_emit(
                "master_contract_download",
                {"status": "downloading", "message": f"Importing {inserted:,}/{total:,}", "progress": 60 + int(pct * 0.4)},
            )


def master_contract_download():
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path
    from database.master_contract_status_db import update_download_stats, update_status

    ensure_trade_integrations_path()
    from trade_integrations.stock_simulator.config import load_sim_config
    from trade_integrations.stock_simulator.master_contract import (
        build_symtoken_rows,
        load_mc_underlyings,
        mc_cache_fingerprint,
    )

    from broker.stock_simulator.api.mc_freshness import listing_window

    data_root = load_sim_config().data_root
    broker = "stock_simulator"
    started = time.time()
    update_status(broker, "downloading", "Building simulator master contract from HF replay")

    try:
        init_db()
        replay_date, window_end, live = listing_window()
        live_failed: list[str] | None = [] if live else None
        rows = build_symtoken_rows(
            data_root=data_root, replay_date=replay_date, window_end=window_end, live_failed=live_failed
        )
        if not rows:
            msg = f"No symtoken rows for replay_date={replay_date}"
            update_status(broker, "error", msg)
            return _safe_socketio_emit("master_contract_download", {"status": "error", "message": msg})

        keys = [(str(r["symbol"]), str(r["exchange"])) for r in rows]
        delete_matching_symtoken_rows(keys)
        df = pd.DataFrame(rows)
        copy_from_dataframe(df, broker=broker)

        fingerprint = mc_cache_fingerprint(
            replay_date=replay_date, underlyings=load_mc_underlyings(), data_root=data_root,
            window_end=window_end, live=live and not live_failed,  # a partial live build is rebuilt next check
        )
        duration = int(time.time() - started)
        exchange_stats = {
            **fingerprint,
            "counts": df.groupby("exchange").size().to_dict(),
        }
        update_download_stats(broker, duration, exchange_stats=exchange_stats)

        msg = f"Built {len(rows)} simulator symbols for {replay_date}"
        update_status(broker, "success", msg, total_symbols=len(rows))
        return _safe_socketio_emit("master_contract_download", {"status": "success", "message": msg})
    except Exception as exc:
        logger.exception("stock_simulator master contract download failed")
        update_status(broker, "error", str(exc))
        return _safe_socketio_emit("master_contract_download", {"status": "error", "message": str(exc)})


def search_symbols(symbol: str, exchange: str):
    return SymToken.query.filter(
        SymToken.symbol.like(f"%{symbol}%"), SymToken.exchange == exchange
    ).all()
