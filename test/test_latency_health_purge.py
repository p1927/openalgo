"""A long-running process purges old latency and health rows daily, not only at startup."""

from datetime import UTC, datetime, timedelta

import pytest

import database.health_db as health_db
import database.latency_db as latency_db
import utils.health_monitor as health_monitor
import utils.latency_monitor as latency_monitor
from database.engine_factory import create_db_engine


@pytest.fixture
def stores(tmp_path):
    """Both stores in files of their own; health.db has no test default in conftest."""
    bound = []
    for base, session, home in (
        (latency_db.LatencyBase, latency_db.latency_session, latency_db.latency_engine),
        (health_db.HealthBase, health_db.health_session, health_db.health_engine),
    ):
        engine = create_db_engine(f"sqlite:///{tmp_path / base.__name__}.db")
        base.metadata.create_all(engine)
        session.remove()
        session.configure(bind=engine)
        bound.append((session, engine, home))
    yield
    for session, engine, home in bound:
        session.remove()
        session.configure(bind=home)
        engine.dispose()


def test_latency_writer_purges_old_data_rows_and_keeps_orders(stores, monkeypatch) -> None:
    session, row = latency_db.latency_session, latency_db.OrderLatency
    old = datetime.utcnow() - timedelta(days=400)
    for tag in ("HISTORY", "PLACE"):
        session.add(
            row(
                timestamp=old,
                order_id="old",
                order_type=tag,
                rtt_ms=1,
                validation_latency_ms=0,
                response_latency_ms=0,
                overhead_ms=0,
                total_latency_ms=1,
                status="SUCCESS",
            )
        )
    session.commit()

    def write():
        latencies = {"rtt": 1, "validation": 0, "broker_response": 0, "overhead": 0, "total": 1}
        latency_monitor._log_latency_async(
            None, "new", None, "SBIN", "HISTORY", latencies, "SUCCESS", None
        )

    def old_tags():
        return sorted(r.order_type for r in session.query(row).filter(row.order_id == "old"))

    write()
    assert old_tags() == ["HISTORY", "PLACE"]  # not due yet

    monkeypatch.setattr(latency_monitor._daily_purge, "due_at", 0.0)
    write()
    assert old_tags() == ["PLACE"]


def test_health_collector_purges_old_metrics_and_keeps_alerts(stores, monkeypatch) -> None:
    session = health_db.health_session
    old = datetime.now(UTC) - timedelta(days=400)
    session.add(health_db.HealthMetric(timestamp=old))
    session.add(health_db.HealthAlert(timestamp=old, alert_type="memory_warn"))
    session.commit()

    def one_round():
        monkeypatch.setattr(health_monitor, "_collector_running", True)
        monkeypatch.setattr(health_monitor, "collect_metrics", session.remove)
        monkeypatch.setattr(
            health_monitor,
            "_sleep",
            lambda _: setattr(health_monitor, "_collector_running", False),
        )
        health_monitor._collector_loop()

    one_round()
    assert session.query(health_db.HealthMetric).count() == 1  # not due yet

    monkeypatch.setattr(health_monitor._daily_purge, "due_at", 0.0)
    one_round()
    assert session.query(health_db.HealthMetric).count() == 0
    assert session.query(health_db.HealthAlert).count() == 1
