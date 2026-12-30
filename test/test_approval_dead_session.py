"""An approval while the broker session is dead sends nothing and keeps the order pending, so a queued
exit still runs after the next login (Trade, holds-live-recon-session)."""

import json
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest

import database.auth_db as auth_db
import services.pending_order_execution_service as execution
import services.place_order_service as place_order_service
import services.reduce_only_service as reduce_only
from utils.httpx_client import _note_refused_token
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
    seen = SimpleNamespace(
        row=row, statuses=[], returned=[], token="token", funds=(200, {"availablecash": "1"})
    )
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(seen.funds[0], json=seen.funds[1])),
        event_hooks={"response": [_note_refused_token]},
    )

    def get_margin_data(_token):
        reply = client.get("https://broker.test/funds")
        return reply.json() if reply.status_code == 200 else {}

    funds = ModuleType("broker.zerodha.api.funds")
    funds.get_margin_data = get_margin_data
    monkeypatch.setitem(sys.modules, "broker.zerodha.api.funds", funds)
    monkeypatch.setattr(execution, "get_analyze_mode", lambda: False)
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


REFUSED_TOKEN = (403, {"status": "error", "error_type": "TokenException"})

#: Every order type an approval can send without reading the position book first.
UNREAD_SENDS = {
    "placeorder": ("services.place_order_service", "place_order"),
    "basketorder": ("services.basket_order_service", "place_basket_order"),
    "smartorder": ("services.place_smart_order_service", "place_smart_order"),
    "splitorder": ("services.split_order_service", "split_order"),
    "optionsorder": ("services.place_options_order_service", "place_options_order"),
    "optionsmultiorder": ("services.options_multiorder_service", "place_options_multiorder"),
    "placegttorder": ("services.place_gtt_order_service", "place_gtt_order"),
}


def _sends(monkeypatch, api_type, reply):
    sent = []
    module, name = UNREAD_SENDS[api_type]
    monkeypatch.setattr(f"{module}.{name}", lambda **_kw: sent.append(1) or reply)
    return sent


def _entry(seen, api_type):
    seen.row.api_type = api_type
    seen.row.order_data = json.dumps({**EXIT, "reduce_only": False, "orders": []})


@pytest.mark.parametrize("api_type", UNREAD_SENDS)
def test_a_refused_stored_token_keeps_every_order_type_pending(approval, monkeypatch, api_type):
    _entry(approval, api_type)
    approval.funds = REFUSED_TOKEN
    sent = _sends(monkeypatch, api_type, (False, {"message": "refused"}, 403))

    _returned(approval, execution.execute_approved_order(7))

    assert sent == []


@pytest.mark.parametrize("funds", [(200, {"availablecash": "1"}), (503, {"message": "down"})])
def test_a_send_with_an_unknown_outcome_is_never_pending_again(approval, monkeypatch, funds):
    _entry(approval, "smartorder")
    approval.funds = funds  # the token works, or the check could not tell
    sent = _sends(monkeypatch, "smartorder", (False, {"message": "no answer"}, 502))

    success, response, _status = execution.execute_approved_order(7)

    assert success is False and execution.RETURNED_TO_PENDING not in response
    assert sent == [1] and approval.returned == [] and approval.statuses == ["rejected"]


def test_a_sandbox_approval_does_not_ask_the_broker(approval, monkeypatch):
    _entry(approval, "smartorder")
    approval.funds = REFUSED_TOKEN
    monkeypatch.setattr(execution, "get_analyze_mode", lambda: True)
    sent = _sends(monkeypatch, "smartorder", (True, {"status": "success"}, 200))

    assert execution.execute_approved_order(7)[0] is True
    assert sent == [1]
