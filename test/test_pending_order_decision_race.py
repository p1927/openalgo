"""An approval and a rejection racing for one pending order: exactly one of them wins."""

import threading

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool

from database import action_center_db as db


@pytest.fixture
def engine(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/pending.db", poolclass=NullPool,
                           connect_args={"check_same_thread": False})
    db.Base.metadata.create_all(engine)
    db.db_session.remove()
    old = db.db_session.session_factory.kw["bind"]
    db.db_session.configure(bind=engine)
    yield engine
    db.db_session.remove()
    db.db_session.configure(bind=old)


def test_a_rejection_landing_while_an_approval_writes_leaves_one_winner(engine):
    order = db.PendingOrder(user_id="u", api_type="placeorder", order_data="{}", status="pending")
    db.db_session.add(order)
    db.db_session.commit()
    order_id = order.id
    db.db_session.remove()
    rejected = []

    def reject_first():
        rejected.append(db.reject_pending_order(order_id, "no", "u", "u"))
        db.db_session.remove()

    @event.listens_for(engine, "before_cursor_execute")
    def race(conn, cursor, statement, *args):
        if statement.startswith("UPDATE pending_orders") and not rejected and threading.current_thread() is main:
            other = threading.Thread(target=reject_first)
            other.start()
            other.join(timeout=20)

    main = threading.current_thread()
    approved = db.approve_pending_order(order_id, "u", "u")

    assert [approved, *rejected].count(True) == 1
