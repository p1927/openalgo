"""The startup replay_run_id migration runs on PostgreSQL too, which has no SQLite PRAGMA."""

from sqlalchemy import event

from database import sandbox_db


def test_the_missing_column_check_asks_no_sqlite_pragma():
    sandbox_db.Base.metadata.create_all(sandbox_db.engine)

    def refuse(conn, clause, *args):
        assert "PRAGMA" not in str(clause).upper(), "PostgreSQL has no PRAGMA"

    event.listen(sandbox_db.engine, "before_execute", refuse)
    try:
        assert sandbox_db.tables_missing_replay_run_id() == []
    finally:
        event.remove(sandbox_db.engine, "before_execute", refuse)
