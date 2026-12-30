#!/usr/bin/env python3
"""
One-time scrub: mask credentials in rows stored before error records were redacted (Trade D768).

New rows are masked as they are written (database/redacted_columns.py and the order, analyzer and
Historify writers). This runs the rows already on disk through the same redactor, in the same
columns and no others.

It is NOT in migrate_all.py: that runs unattended on every Docker start and update, and this
overwrites stored records with no way back. No backup is taken, because a backup would keep the
credentials this removes.

Stop OpenAlgo first, then:

    uv run upgrade/scrub_stored_credentials.py            # dry run: counts only, writes nothing
    uv run upgrade/scrub_stored_credentials.py --apply    # rewrite those rows

Values are never printed. Safe to run again: a clean row is left alone. The SQLite files are
rewritten, so the old text is gone from them; the Historify DuckDB file can keep it in freed blocks
until they are reused, and old backups of db/ still hold it. Change any token or API key that was
exposed.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import _pragmas  # noqa: F401,E402
import duckdb  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv()
# database.apilog_db builds its engine at import and needs a URL; this is every module's default.
os.environ.setdefault("DATABASE_URL", "sqlite:///db/openalgo.db")

from migrate_drop_legacy_strategy import resolve_sqlite_path  # noqa: E402
from sqlalchemy import Connection, create_engine, inspect, text  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from database.apilog_db import _without_api_key  # noqa: E402
from utils.logging import redact_stored, redact_text  # noqa: E402

BATCH = 500

#: A stored value to its replacement, or None to leave the row. Values are whatever the database
#: driver hands back.
Rule = Callable[[Any], str | None]
Report = Callable[[str, str, int], None]


def _json_rule(change: Callable[[Any], Any]) -> Rule:
    """A rule for a column holding JSON: the new stored string, or None to leave the row."""

    def rule(raw: Any) -> str | None:  # noqa: ANN401
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            cleaned = redact_text(raw)
            return None if cleaned == raw else cleaned
        cleaned = change(value)
        return None if cleaned == value else json.dumps(cleaned)

    return rule


def text_rule(raw: Any) -> str | None:  # noqa: ANN401
    if not isinstance(raw, str):
        return None
    cleaned = redact_text(raw)
    return None if cleaned == raw else cleaned


error_fields = _json_rule(redact_stored)
every_string = _json_rule(lambda value: redact_stored(value, every_string=True))
# What the order and analyzer log writers do, API key included.
api_request = _json_rule(lambda value: redact_stored(_without_api_key(value)))

#: (URL variable, default) -> {table: {column: rule}}. test_scrub_stored_credentials.py fails when
#: a model gains or loses a redacted column and this list does not.
DATABASES: dict[tuple[str, str], dict[str, dict[str, Rule]]] = {
    ("DATABASE_URL", "sqlite:///db/openalgo.db"): {
        "order_logs": {"request_data": api_request, "response_data": error_fields},
        "analyzer_logs": {"request_data": api_request, "response_data": error_fields},
        "flow_workflow_executions": {"logs": every_string, "error": text_rule},
        "whatsapp_notification_queue": {"error_message": text_rule},
        "master_contract_status": {"message": text_rule},
        "sm_strategy_order": {"reject_reason": text_rule},
        "sm_webhook_event": {"payload": error_fields, "error": text_rule},
        "sm_strategy_event": {"message": text_rule, "payload": error_fields},
        "ag_provider_model": {"last_test_error": text_rule},
        "ag_check_back": {"outcome": text_rule},
        "ag_routine": {"delivery_error": text_rule},
        "ag_routine_run": {"output": text_rule, "errors": text_rule},
    },
    # telegram_db has its own default when DATABASE_URL is unset.
    ("DATABASE_URL", "sqlite:///db/telegram.db"): {
        "notification_queue": {"error_message": text_rule},
    },
    ("LATENCY_DATABASE_URL", "sqlite:///db/latency.db"): {
        "order_latency": {"error": text_rule},
    },
    ("LOGS_DATABASE_URL", "sqlite:///db/logs.db"): {
        "traffic_logs": {"error": text_rule},
    },
}

#: Historify is DuckDB, outside SQLAlchemy.
HISTORIFY_TABLES = ("download_jobs", "job_items", "historify_schedule_executions")


def _changes(rows: Sequence[Sequence[Any]], rule: Rule) -> list[dict[str, Any]]:
    return [
        {"v": new, "k": key}
        for key, raw in rows
        if raw is not None and (new := rule(raw)) is not None
    ]


def scrub_table(
    conn: Connection, table: str, column: str, key: str, rule: Rule, apply: bool
) -> int:
    """Rows of one column that differ after redaction; rewrites them when ``apply``."""
    count, last = 0, None
    while True:
        where = "" if last is None else f"WHERE {key} > :last "
        rows = conn.execute(
            text(f"SELECT {key}, {column} FROM {table} {where}ORDER BY {key} LIMIT {BATCH}"),
            {} if last is None else {"last": last},
        ).fetchall()
        if not rows:
            return count
        changes = _changes(rows, rule)
        if apply and changes:
            conn.execute(text(f"UPDATE {table} SET {column} = :v WHERE {key} = :k"), changes)
        count += len(changes)
        last = rows[-1][0]


def scrub_database(
    url: str, tables: dict[str, dict[str, Rule]], apply: bool, report: Report
) -> None:
    sqlite = url.startswith("sqlite:///")
    if sqlite:
        path = url[len("sqlite:///") :]
        if not os.path.exists(path):
            print(f"  {path}: no database file, skipped")
            return
        if not apply:
            url = f"sqlite:///file:{path}?mode=ro&uri=true"
    engine = create_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        with engine.begin() as conn:
            schema = inspect(conn)
            for table, columns in tables.items():
                if not schema.has_table(table):
                    continue
                present = {c["name"] for c in schema.get_columns(table)}
                key = schema.get_pk_constraint(table)["constrained_columns"][0]
                for column, rule in columns.items():
                    if column in present:
                        report(table, column, scrub_table(conn, table, column, key, rule, apply))
        if sqlite and apply:
            # The old text stays in free pages and the write-ahead log until both are rewritten.
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.exec_driver_sql("VACUUM")
                if conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").scalar():
                    raise RuntimeError("write-ahead log is in use: stop OpenAlgo and run again")
    finally:
        engine.dispose()


def scrub_historify(path: str, apply: bool, report: Report) -> None:
    if not os.path.exists(path):
        print(f"  {path}: no database file, skipped")
        return
    conn = duckdb.connect(path, read_only=not apply)
    try:
        present = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
        for table in HISTORIFY_TABLES:
            if table not in present:
                continue
            rows = conn.execute(
                f"SELECT id, error_message FROM {table} WHERE error_message IS NOT NULL"
            ).fetchall()
            changes = _changes(rows, text_rule)
            if apply and changes:
                conn.executemany(
                    f"UPDATE {table} SET error_message = ? WHERE id = ?",
                    [[c["v"], c["k"]] for c in changes],
                )
            report(table, "error_message", len(changes))
        if apply:
            conn.execute("CHECKPOINT")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mask credentials in stored error records. Dry run unless --apply is given."
    )
    parser.add_argument(
        "--apply", action="store_true", help="rewrite the rows (default: count only)"
    )
    apply = parser.parse_args(argv).apply
    os.chdir(PROJECT_ROOT)

    total = 0
    failed = False

    def report(table: str, column: str, count: int) -> None:
        nonlocal total
        total += count
        print(f"  {table}.{column}: {count} rows {'changed' if apply else 'would change'}")

    jobs: list[tuple[str, Callable[[Report], None]]] = [
        (name, partial(scrub_database, resolve_sqlite_path(os.getenv(name, url)), tables, apply))
        for (name, url), tables in DATABASES.items()
    ]
    historify = os.getenv("HISTORIFY_DATABASE_PATH", "db/historify.duckdb")
    path = os.path.join(PROJECT_ROOT, historify)
    jobs.append(("HISTORIFY_DATABASE_PATH", partial(scrub_historify, path, apply)))

    for name, scrub in jobs:
        print(f"{name}:")
        try:
            scrub(report)
        except (SQLAlchemyError, duckdb.Error, OSError, RuntimeError) as e:
            # The type only: a database error can quote the row it failed on, and a URL its password.
            print(f"  FAILED ({type(e).__name__}): stop OpenAlgo, check the database and run again")
            failed = True

    print(f"Total: {total} rows {'changed' if apply else 'would change'}")
    if not apply:
        print("Dry run: nothing was written. Run again with --apply.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
