"""Error text stored in a database row carries no credential (D733 reaches stored records). Fake secrets only."""

import pytest
from sqlalchemy import create_engine, select

SECRET = "FAKESENTINELaccesstoken0123"
ERROR = f"401 Client Error for url: https://api.example.invalid/quote?access_token={SECRET}&i=1"
FAILED = {"status": "error", "message": ERROR, "results": [{"status": "error", "message": ERROR}]}


@pytest.mark.parametrize(
    "module, column",
    [
        ("flow_db.FlowWorkflowExecution", "error"),
        ("flow_db.FlowWorkflowExecution", "logs"),
        ("latency_db.OrderLatency", "error"),
        ("traffic_db.TrafficLog", "error"),
        ("telegram_db.NotificationQueue", "error_message"),
        ("whatsapp_db.WhatsAppNotificationQueue", "error_message"),
        ("strategy_module_db.SmWebhookEvent", "error"),
        ("strategy_module_db.SmStrategyEvent", "message"),
        ("strategy_module_db.SmStrategyEvent", "payload"),
        ("master_contract_status_db.MasterContractStatus", "message"),
        ("agent_db.AgProviderModel", "last_test_error"),
    ],
)
def test_an_error_column_stores_no_credential(module, column):
    name, cls = module.split(".")
    col = getattr(__import__(f"database.{name}", fromlist=[cls]), cls).__table__.c[column]
    value = ERROR
    if column == "logs":
        value = [{"level": "info", "message": ERROR}]
    elif column == "payload":
        value = {"error": ERROR, "qty": 1}
    engine = create_engine("sqlite://")
    bound = col.type.dialect_impl(engine.dialect).bind_processor(engine.dialect)
    stored = str(bound(value) if bound else value)
    assert SECRET not in stored and "REDACTED" in stored


@pytest.mark.parametrize("name, cls, log", [
    ("apilog_db", "OrderLog", "async_log_order"),
    ("analyzer_db", "AnalyzerLog", "async_log_analyzer"),
])
def test_an_order_log_stores_no_credential(monkeypatch, tmp_path, name, cls, log):
    from sqlalchemy.orm import scoped_session, sessionmaker

    db = __import__(f"database.{name}", fromlist=[cls])
    engine = create_engine(f"sqlite:///{(tmp_path / 'logs.db').as_posix()}")
    session = scoped_session(sessionmaker(bind=engine))
    db.Base.metadata.create_all(engine)
    monkeypatch.setattr(db, "db_session", session)
    args = ("placeorder", {"apikey": SECRET, "symbol": "SBIN"}, FAILED)
    getattr(db, log)(*(args if log == "async_log_order" else (args[1], args[2], args[0])))
    row = session.execute(select(getattr(db, cls))).scalar_one()
    assert SECRET not in row.request_data + row.response_data
    assert "SBIN" in row.request_data and "REDACTED" in row.response_data


def test_historify_job_errors_store_no_credential(monkeypatch, tmp_path):
    from database import historify_db as h

    monkeypatch.setattr(h, "HISTORIFY_DB_PATH", str(tmp_path / "h.duckdb"))
    h.init_database()
    h.create_download_job("j1", "custom", [{"symbol": "SBIN", "exchange": "NSE"}], "D", "2026-01-01", "2026-01-02")
    item = h.get_job_items("j1")[0]
    h.update_job_item_status(item["id"], "error", 0, ERROR)
    h.update_job_status("j1", "failed", ERROR)
    stored = f"{h.get_download_job('j1')} {h.get_job_items('j1')}"
    assert SECRET not in stored and "REDACTED" in stored
