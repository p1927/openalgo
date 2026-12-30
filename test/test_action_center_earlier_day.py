"""A queued order from an earlier day says so on its row before it is approved."""

from __future__ import annotations

import json
from types import SimpleNamespace

from services.action_center_service import parse_pending_order


def _row(created_at_ist: str, status: str = "pending"):
    data = {
        "symbol": "NIFTY30DEC30FUT",
        "exchange": "NFO",
        "action": "BUY",
        "quantity": 65,
        "price": 100,
    }
    return SimpleNamespace(
        id=1,
        user_id="u",
        api_type="placeorder",
        order_data=json.dumps(data),
        status=status,
        created_at_ist=created_at_ist,
        approved_at_ist=None,
        approved_at=None,
        approved_by=None,
        rejected_at_ist=None,
        rejected_by=None,
        rejected_reason=None,
        broker_order_id=None,
        broker_status=None,
    )


def test_only_a_pending_order_from_an_earlier_day_warns():
    old = parse_pending_order(_row("2020-01-02 10:00:00 IST"))
    assert "Queued on 2020-01-02" in old["raw_order_data"]["warning"]
    assert "warning" not in parse_pending_order(_row("2099-01-02 10:00:00 IST"))["raw_order_data"]
    assert (
        "warning"
        not in parse_pending_order(_row("2020-01-02 10:00:00 IST", "approved"))["raw_order_data"]
    )
