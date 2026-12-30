"""A long-running process purges old traffic rows daily, not only at startup."""

from datetime import datetime, timedelta

import database.traffic_db as traffic_db
import utils.traffic_logger as traffic_logger
from database.traffic_db import TrafficLog, logs_session


def test_writer_purges_old_rows_once_the_day_is_up(monkeypatch) -> None:
    traffic_db.init_logs_db()
    old = datetime.utcnow() - timedelta(days=400)
    logs_session.add(
        TrafficLog(
            timestamp=old,
            client_ip="1",
            method="GET",
            path="/purge-me",
            status_code=200,
            duration_ms=1.0,
        )
    )
    logs_session.commit()

    def rows(path: str) -> int:
        return TrafficLog.query.filter(TrafficLog.path == path).count()

    payload = {
        "client_ip": "1",
        "method": "GET",
        "path": "/fresh",
        "status_code": 200,
        "duration_ms": 1.0,
    }
    traffic_logger._write_traffic_log(payload)
    assert rows("/purge-me") == 1  # not due yet

    monkeypatch.setattr(traffic_logger, "_next_purge", 0.0, raising=False)
    traffic_logger._write_traffic_log(payload)
    assert rows("/purge-me") == 0
    assert rows("/fresh") >= 2
