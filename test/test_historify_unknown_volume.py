"""A candle whose volume the source did not give is stored as unknown, never 0 (D410)."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from database import historify_db

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "upgrade"))
migration = importlib.import_module("migrate_historify_volume")

DAY = int(pd.Timestamp("2026-09-18 09:15", tz="Asia/Kolkata").timestamp())


@pytest.fixture
def db_path(monkeypatch, tmp_path):
    path = tmp_path / "historify.duckdb"
    monkeypatch.setattr(historify_db, "HISTORIFY_DB_PATH", str(path))
    monkeypatch.setattr(migration, "HISTORIFY_DB_PATH", str(path))
    return path


def _bars(volumes):
    return pd.DataFrame(
        [
            {
                "timestamp": DAY + 60 * i,
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": 1.5,
                "volume": v,
            }
            for i, v in enumerate(volumes)
        ]
    )


def _volumes(interval="1m"):
    df = historify_db.get_ohlcv("ABC", "NSE", interval)
    return [None if pd.isna(v) else int(v) for v in df["volume"]]


def test_unknown_volume_stays_unknown_and_a_sum_with_one_is_unknown(db_path):
    historify_db.init_database()
    historify_db.upsert_market_data(_bars([10, None, 0, 7.0, 3]), "ABC", "NSE", "1m")

    assert _volumes() == [10, None, 0, 7, 3]
    assert _volumes("5m") == [None]
    from services import historify_service  # its import reads the database

    ok, response, _ = historify_service.get_chart_data("ABC", "NSE", "1m")
    assert ok and [row["volume"] for row in response["data"]] == [10, None, 0, 7, 3]


def test_a_csv_import_without_a_volume_value_stores_unknown(db_path, tmp_path):
    historify_db.init_database()
    source = tmp_path / "in.csv"
    _bars([None, 4]).to_csv(source, index=False)

    ok, message, _ = historify_db.import_from_csv(str(source), "ABC", "NSE", "1m")

    assert ok, message
    assert _volumes() == [None, 4]


def _old_database(path):
    conn = duckdb.connect(str(path))
    conn.execute(
        "CREATE TABLE market_data (symbol VARCHAR NOT NULL, exchange VARCHAR NOT NULL, "
        "interval VARCHAR NOT NULL, timestamp BIGINT NOT NULL, open DOUBLE NOT NULL, high DOUBLE NOT NULL, "
        "low DOUBLE NOT NULL, close DOUBLE NOT NULL, volume BIGINT NOT NULL, oi BIGINT DEFAULT 0, "
        "created_at TIMESTAMP DEFAULT current_timestamp, PRIMARY KEY (symbol, exchange, interval, timestamp))"
    )
    conn.execute("CREATE INDEX idx_market_data_timestamp ON market_data (timestamp)")
    conn.execute(
        "INSERT INTO market_data (symbol, exchange, interval, timestamp, open, high, low, close, volume) "
        "VALUES ('ABC', 'NSE', '1m', ?, 1, 2, 0.5, 1.5, 9)",
        [DAY - 60],
    )
    conn.close()


@pytest.mark.parametrize("upgrade", ["startup", "script"])
def test_an_existing_database_takes_unknown_volume(db_path, upgrade):
    _old_database(db_path)
    if upgrade == "startup":
        historify_db.init_database()
    else:
        assert migration.status() is False
        assert migration.upgrade() is True
        assert migration.status() is True
        assert migration.upgrade() is True
        historify_db.init_database()  # the other tables; the script changes market_data only

    historify_db.upsert_market_data(_bars([None]), "ABC", "NSE", "1m")

    assert _volumes() == [9, None]
