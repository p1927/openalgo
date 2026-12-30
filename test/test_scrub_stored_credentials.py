"""upgrade/scrub_stored_credentials.py on temporary databases seeded with fake secrets."""

import importlib
import os
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "upgrade" / "scrub_stored_credentials.py"
SECRET = "FAKESENTINEL0123456789abcdef"
URL = f"https://broker.example/q?access_token={SECRET}"
CLEAN = "symbol NIFTY not found"

MODELS = (
    "flow_db latency_db whatsapp_db telegram_db traffic_db master_contract_status_db "
    "strategy_module_db agent_db"
).split()


def _load_script():
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        return importlib.import_module("scrub_stored_credentials")
    finally:
        sys.path.remove(str(SCRIPT.parent))


def test_script_covers_exactly_the_redacted_columns():
    from database.redacted_columns import RedactedJSON, RedactedText

    script = _load_script()
    declared = {}
    for name in MODELS:
        module = importlib.import_module(f"database.{name}")
        base = (
            getattr(module, "Base", None) or getattr(module, "LogBase", None) or module.LatencyBase
        )
        for table in base.metadata.tables.values():
            for column in table.columns:
                kind = column.type
                if isinstance(kind, RedactedText):
                    declared[table.name, column.name] = script.text_rule
                elif isinstance(kind, RedactedJSON):
                    rule = script.every_string if kind.every_string else script.error_fields
                    declared[table.name, column.name] = rule
    listed = {
        (table, column): rule
        for tables in script.DATABASES.values()
        for table, columns in tables.items()
        for column, rule in columns.items()
        if table not in ("order_logs", "analyzer_logs")  # plain Text, masked by their writers
    }
    assert listed == declared


def test_script_is_not_run_automatically():
    assert (
        SCRIPT.name
        not in (ROOT / "upgrade" / "migrate_all.py").read_text().split("MIGRATIONS = [")[1]
    )


@pytest.fixture
def dbs(tmp_path):
    main, latency, logs = (tmp_path / n for n in ("openalgo.db", "latency.db", "logs.db"))
    seeds = {
        main: [
            "CREATE TABLE order_logs (id INTEGER PRIMARY KEY, request_data TEXT, response_data TEXT)",
            f"""INSERT INTO order_logs VALUES (1, '{{"apikey": "{SECRET}", "symbol": "NIFTY"}}',
                '{{"status": "error", "message": "failed {URL}"}}')""",
            """INSERT INTO order_logs VALUES (2, '{"symbol": "NIFTY"}', '{"status": "success"}')""",
            "CREATE TABLE flow_workflow_executions (id INTEGER PRIMARY KEY, logs JSON, error TEXT)",
            f"""INSERT INTO flow_workflow_executions VALUES (1, '[{{"message": "GET {URL}"}}]', 'x {URL}')""",
            "INSERT INTO flow_workflow_executions VALUES (2, 'null', NULL)",
            "CREATE TABLE master_contract_status (broker TEXT PRIMARY KEY, message TEXT)",
            f"INSERT INTO master_contract_status VALUES ('a', '{CLEAN}'), ('b', 'x {URL}')",
            "CREATE TABLE notification_queue (id INTEGER PRIMARY KEY, error_message TEXT)",
            f"INSERT INTO notification_queue VALUES (1, 'x {URL}')",
        ],
        latency: [
            "CREATE TABLE order_latency (id INTEGER PRIMARY KEY, error TEXT)",
            # More than one batch.
            "INSERT INTO order_latency (error) WITH RECURSIVE n(i) AS "
            f"(SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 1201) SELECT 'x {URL}' FROM n",
        ],
        logs: [
            "CREATE TABLE traffic_logs (id INTEGER PRIMARY KEY, error TEXT)",
            f"INSERT INTO traffic_logs VALUES (1, 'x {URL}'), (2, '{CLEAN}')",
        ],
    }
    for path, statements in seeds.items():
        engine = create_engine(f"sqlite:///{path}")
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
        engine.dispose()
    historify = tmp_path / "historify.duckdb"
    duck = duckdb.connect(str(historify))
    duck.execute("CREATE TABLE job_items (id INTEGER PRIMARY KEY, error_message VARCHAR)")
    duck.execute(f"INSERT INTO job_items VALUES (1, 'x {URL}'), (2, NULL)")
    duck.close()
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{main}",
        "LATENCY_DATABASE_URL": f"sqlite:///{latency}",
        "LOGS_DATABASE_URL": f"sqlite:///{logs}",
        "HISTORIFY_DATABASE_PATH": str(historify),
    }
    return {"env": env, "sqlite": (main, latency, logs), "historify": historify}


def _run(env, *args):
    done = subprocess.run(
        [sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert SECRET not in done.stdout + done.stderr
    return done.stdout


def _bytes(dbs):
    paths = [*dbs["sqlite"], dbs["historify"]]
    return {p: p.read_bytes() for p in paths}


def test_dry_run_counts_and_writes_nothing(dbs):
    before = _bytes(dbs)

    out = _run(dbs["env"])

    assert "order_logs.request_data: 1 rows would change" in out
    assert "order_logs.response_data: 1 rows would change" in out
    assert "order_latency.error: 1201 rows would change" in out
    assert "job_items.error_message: 1 rows would change" in out
    assert "Total: 1209 rows would change" in out
    assert _bytes(dbs) == before


def test_apply_removes_the_secret_and_is_idempotent(dbs):
    assert "Total: 1209 rows changed" in _run(dbs["env"], "--apply")

    assert "Total: 0 rows would change" in _run(dbs["env"])
    assert "Total: 0 rows changed" in _run(dbs["env"], "--apply")
    for path in dbs["sqlite"]:
        for file in path.parent.glob(path.name + "*"):
            assert SECRET.encode() not in file.read_bytes(), file.name
    conn = duckdb.connect(str(dbs["historify"]), read_only=True)
    assert SECRET not in str(conn.execute("SELECT error_message FROM job_items").fetchall())
    conn.close()
    engine = create_engine(f"sqlite:///{dbs['sqlite'][0]}")
    with engine.connect() as c:
        assert (
            c.execute(text("SELECT message FROM master_contract_status WHERE broker='a'")).scalar()
            == CLEAN
        )
        kept = c.execute(text("SELECT request_data FROM order_logs WHERE id=1")).scalar_one()
        assert '"symbol": "NIFTY"' in kept
    engine.dispose()


def test_missing_databases_are_skipped_not_created(tmp_path):
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{tmp_path}/a.db",
        "LATENCY_DATABASE_URL": f"sqlite:///{tmp_path}/b.db",
        "LOGS_DATABASE_URL": f"sqlite:///{tmp_path}/c.db",
        "HISTORIFY_DATABASE_PATH": f"{tmp_path}/d.duckdb",
    }

    assert "Total: 0 rows changed" in _run(env, "--apply")
    assert list(tmp_path.iterdir()) == []
