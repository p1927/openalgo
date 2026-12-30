"""Fork (Trade): a restart between Approve and the send must not lose the order.

``approve_pending_order`` commits first and ``claim_pending_order_for_execution`` marks the
row ``submitting`` before anything reaches the broker, so an approved row with no broker
status was never sent. Left there it can never be approved again and never goes out: a
queued exit would leave its position open while the page reads "Approved".
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import NullPool

import database.action_center_db as db


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'ac.db'}", poolclass=NullPool)
    session = scoped_session(sessionmaker(autocommit=False, autoflush=False, bind=engine))
    query = db.Base.__dict__["query"]
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "db_session", session)
    db.Base.query = session.query_property()
    db.Base.metadata.create_all(bind=engine)
    yield
    session.remove()
    db.Base.query = query


def _approved(claim: bool = False, sent: str | None = None, age_days: int = 0) -> int:
    order_id = db.create_pending_order("u", "placeorder", {"symbol": "X", "action": "SELL"})
    assert db.approve_pending_order(order_id, "u", "u")
    if claim or sent:
        assert db.claim_pending_order_for_execution(order_id)
    if sent:
        db.update_broker_status(order_id, "1", sent)
    if age_days:
        row = db.get_pending_order_by_id(order_id)
        row.approved_at = datetime.utcnow() - timedelta(days=age_days)
        db.db_session.commit()
    return order_id


def _state(order_id: int):
    db.db_session.remove()
    row = db.get_pending_order_by_id(order_id)
    return row.status, row.broker_status


@pytest.mark.parametrize("age_days, listed", [(0, True), (3, False)])
def test_todays_send_with_no_clear_answer_still_counts(age_days, listed):
    order_id = _approved(claim=True, age_days=age_days)
    db.update_broker_status(order_id, None, "rejected", not_placed=f"{db.UNCONFIRMED}: lost")
    refused = _approved(claim=True)
    db.update_broker_status(refused, None, "rejected")

    expected = [{"symbol": "X", "action": "SELL", "unconfirmed": True}] if listed else []
    assert db.get_unsent_orders("u") == expected


def test_an_approval_that_never_reached_the_send_is_pending_again():
    order_id = _approved()

    assert db.return_unsent_approvals_to_pending() == 1

    assert _state(order_id) == ("pending", None)
    assert db.approve_pending_order(order_id, "u", "u")  # it can be approved again


def test_nothing_that_may_have_reached_the_broker_is_reopened():
    sending = _approved(claim=True)
    placed = _approved(sent="open")
    old = _approved(age_days=30)  # rows from before the claim existed say nothing

    assert db.return_unsent_approvals_to_pending() == 0

    assert _state(sending) == ("approved", "submitting")
    assert _state(placed) == ("approved", "open")
    assert _state(old) == ("approved", None)


def test_the_app_returns_them_at_startup():
    from pathlib import Path

    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    assert "return_unsent_approvals_to_pending()" in app_source
