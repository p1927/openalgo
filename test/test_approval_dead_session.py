"""An approval while the broker session is dead sends nothing and keeps the order pending, so a queued
exit still runs after the next login (Trade, holds-live-recon-session)."""

import json
from types import SimpleNamespace

import pytest

import database.auth_db as auth_db
import services.pending_order_execution_service as execution
import services.place_order_service as place_order_service
import services.reduce_only_service as reduce_only
from utils.position_read import session_ended_message

EXIT = {
    "strategy": "agent",
    "symbol": "NIFTY28MAY2624000CE",
    "exchange": "NFO",
    "action": "BUY",
    "quantity": "75",
    "pricetype": "MARKET",
    "product": "NRML",
    "reduce_only": True,
}


@pytest.fixture
def approval(monkeypatch):
    """One approved order in a fake queue, at a fake broker whose session is ``token``."""
    row = SimpleNamespace(
        status="approved", api_type="placeorder", user_id="u", order_data=json.dumps(EXIT)
    )
    seen = SimpleNamespace(statuses=[], returned=[], token="token")
    monkeypatch.setattr(execution, "get_pending_order_by_id", lambda _id: row)
    monkeypatch.setattr(execution, "claim_pending_order_for_execution", lambda _id: True)
    monkeypatch.setattr(execution, "find_sent_twin", lambda _row: None)
    monkeypatch.setattr(execution, "get_api_key_for_tradingview", lambda _u: "key")
    monkeypatch.setattr(execution, "get_auth_token", lambda _u: seen.token)
    monkeypatch.setattr(
        execution,
        "update_broker_status",
        lambda _id, _order, status, not_placed=None: seen.statuses.append(status),
    )
    monkeypatch.setattr(
        execution,
        "return_approved_order_to_pending",
        lambda _id, status=None: seen.returned.append(status) or True,
    )
    broker = SimpleNamespace(first=lambda: SimpleNamespace(broker="zerodha"))
    monkeypatch.setattr(
        auth_db, "Auth", SimpleNamespace(query=SimpleNamespace(filter_by=lambda **_kw: broker))
    )
    monkeypatch.setattr(
        place_order_service,
        "place_order",
        lambda **_kw: pytest.fail("nothing may reach a dead session"),
    )
    return seen


def _returned(seen, result):
    success, response, _status = result
    assert success is False
    assert response[execution.RETURNED_TO_PENDING] is True
    assert "log in" in response["message"].lower()
    assert seen.returned == [execution.SUBMITTING]
    assert seen.statuses == []


def test_a_logged_out_approval_keeps_the_exit_pending(approval):
    approval.token = None
    _returned(approval, execution.execute_approved_order(7))


def test_an_expired_token_approval_keeps_the_exit_pending(approval, monkeypatch):
    monkeypatch.setattr(
        reduce_only,
        "send_reduce_only",
        lambda *a, **kw: (
            f"the position book could not be read. {session_ended_message('zerodha')}",
            None,
        ),
    )
    _returned(approval, execution.execute_approved_order(7))


def test_an_exit_refused_for_another_reason_stays_blocked(approval, monkeypatch):
    monkeypatch.setattr(
        reduce_only, "send_reduce_only", lambda *a, **kw: ("BUY does not reduce the position", None)
    )
    success, response, _status = execution.execute_approved_order(7)
    assert success is False and execution.RETURNED_TO_PENDING not in response
    assert approval.statuses == ["blocked"] and approval.returned == []
